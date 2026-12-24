from __future__ import annotations

import math
from datetime import date
from pathlib import Path

import pytest

from fund_shadow.candidate_tools import (
    build_candidate_tool_result,
    constraint_violations,
)
from fund_shadow.demo import DemoFixtureDataProvider, build_demo_engine
from fund_shadow.mock_llm import MockLLM
from fund_shadow.quant import DeterministicQuantEngine
from fund_shadow.sandbox import SubprocessSandbox
from fund_shadow.schemas import (
    DataQuality,
    DateWindow,
    DisclosedHolding,
    FundNav,
    PortfolioCandidate,
    PortfolioResearcherOutput,
    PriceBar,
    Snapshot,
    TargetFund,
    TaskBrief,
    TaskRequest,
)
from fund_shadow.storage import SQLiteStore


DAYS = [date(2024, 1, day) for day in range(1, 8)]
SYMBOLS = ("600000", "600001", "600002")
HOLDING_WEIGHTS = {"600000": 0.2, "600001": 0.1, "600002": 0.1}


def small_snapshot() -> Snapshot:
    prices = [
        PriceBar(
            symbol=symbol,
            trade_date=day,
            close=10.0 + symbol_index * 2 + day_index * 0.01,
            adjusted=True,
            source="test.fixture",
        )
        for symbol_index, symbol in enumerate(SYMBOLS)
        for day_index, day in enumerate(DAYS)
    ]
    nav = [
        FundNav(
            nav_date=day,
            unit_nav=1.0 + day_index * 0.002,
            source="test.fixture",
        )
        for day_index, day in enumerate(DAYS)
    ]
    holdings = [
        DisclosedHolding(
            symbol=symbol,
            weight=HOLDING_WEIGHTS[symbol],
            report_date=date(2023, 12, 31),
            availability_date=date(2024, 1, 1),
            report_id="REPORT-TEST",
        )
        for symbol in SYMBOLS
    ]
    return Snapshot(
        task_mode="fund_shadow",
        target_fund_code="000001",
        target_fund_name="测试基金",
        as_of=DAYS[-1],
        fit_window=DateWindow(start=DAYS[0], end=DAYS[4]),
        validation_window=DateWindow(start=DAYS[5], end=DAYS[6]),
        holdings=holdings,
        stock_prices=prices,
        fund_nav=nav,
        quality=DataQuality(eligible=True, coverage=1.0),
    )


def small_brief(snapshot: Snapshot) -> TaskBrief:
    return TaskBrief(
        task_mode="fund_shadow",
        target_fund=TargetFund(code="000001", name="测试基金"),
        universe=list(SYMBOLS),
        anchor_report_id="REPORT-TEST",
        data_snapshot_id=snapshot.snapshot_id,
        as_of=DAYS[-1],
        fit_window=DateWindow(start=DAYS[0], end=DAYS[4]),
        validation_window=DateWindow(start=DAYS[5], end=DAYS[6]),
        monitor_start=DAYS[-1],
        constraints={"max_stock_weight": 0.2, "cash_range": [0.6, 0.6]},
        proxy_policy="未披露部分保留现金。",
        candidate_count_per_agent=2,
        required_outputs=[],
    )


def test_candidate_tool_builds_and_evaluates_two_candidates_per_role(tmp_path: Path):
    snapshot = small_snapshot()
    brief = small_brief(snapshot)
    engine = DeterministicQuantEngine(SubprocessSandbox(tmp_path / "sandbox"))

    for agent in (
        "portfolio_researcher_1",
        "portfolio_researcher_2",
        "portfolio_researcher_3",
    ):
        result = build_candidate_tool_result(
            agent, brief, snapshot, engine, run_id="RUN-TOOL"
        )

        assert result["ok"] is True
        assert result["allowed_candidate_count"] == 2
        assert result["evaluated_candidate_count"] == 2
        candidates = result["candidate_pool"]
        assert len(candidates) == 2
        assert len({item["candidate_id"] for item in candidates}) == 2
        for candidate in candidates:
            assert candidate["owner"] == agent
            assert candidate["run_id"] == "RUN-TOOL"
            assert candidate["task_mode"] == "fund_shadow"
            assert candidate["constraints_check"] == {
                "passed": True,
                "violations": [],
            }
            assert candidate["metrics"]["fit_rmse"] is not None
            assert candidate["metrics"]["validation_rmse"] is not None
            assert candidate["metrics"]["max_drawdown"] is not None
            assert candidate["metrics"]["coverage"] == 1.0
            assert candidate["cash_weight"] == pytest.approx(0.6)
            assert max(candidate["stock_weights"].values()) <= 0.2000001
            total = (
                sum(candidate["stock_weights"].values())
                + sum(candidate["proxy_weights"].values())
                + candidate["cash_weight"]
            )
            assert total == pytest.approx(1.0)

    role1 = build_candidate_tool_result(
        "portfolio_researcher_1", brief, snapshot, engine, run_id="RUN-TOOL"
    )["candidate_pool"]
    assert role1[0]["stock_weights"] == pytest.approx(HOLDING_WEIGHTS)
    assert role1[1]["stock_weights"] != pytest.approx(role1[0]["stock_weights"])


def test_candidate_tool_reports_failure_when_constraints_are_infeasible(tmp_path: Path):
    snapshot = small_snapshot()
    brief = small_brief(snapshot).model_copy(
        update={"constraints": {"max_stock_weight": 0.05, "cash_range": [0.0, 0.0]}}
    )
    engine = DeterministicQuantEngine(SubprocessSandbox(tmp_path / "sandbox"))

    result = build_candidate_tool_result(
        "portfolio_researcher_1", brief, snapshot, engine
    )

    assert result["ok"] is False
    assert result["candidate_pool"] == []
    assert "上限" in result["error"] or "容纳" in result["error"]


def test_constraint_violations_reject_duplicate_stock_and_proxy_symbols():
    snapshot = small_snapshot()
    brief = small_brief(snapshot)
    candidate = PortfolioCandidate(
        candidate_id="P1-X",
        task_mode="fund_shadow",
        stock_weights={"600000": 0.2, "600001": 0.1},
        proxy_weights={"600000": 0.1},
        cash_weight=0.6,
        rationale="测试重复代码",
    )

    violations = constraint_violations(brief, candidate)

    assert any("股票与代理代码重复" in item for item in violations)


class MismatchDemoProvider(DemoFixtureDataProvider):
    def build_snapshot(self, request: TaskRequest):
        snapshot = super().build_snapshot(request)
        factor = 1.0
        adjusted = []
        for index, nav in enumerate(snapshot.fund_nav):
            if index > 0:
                factor *= 1.0 + 0.01 * math.sin(index / 3.0)
            adjusted.append(
                nav.model_copy(update={"unit_nav": nav.unit_nav * factor})
            )
        return snapshot.model_copy(update={"fund_nav": adjusted})


class ToolAwareMockLLM(MockLLM):
    def __init__(self) -> None:
        super().__init__()
        self.stages_seen: list[tuple[str, str]] = []

    def call_json(self, **kwargs: object):
        agent = str(kwargs["agent"])
        stage = str(kwargs["stage"])
        if agent.startswith("portfolio_researcher_") and stage in {
            "anchor_check",
            "simulation_2",
            "simulation_3",
            "discussion",
        }:
            prompt = str(kwargs["user_prompt"])
            assert len(prompt) < 30000
            snapshot_summary = self._section(prompt, "DATA_SNAPSHOT")
            assert "data_note" in snapshot_summary
            assert len(snapshot_summary["stock_prices"]) <= 12
            if stage == "discussion":
                candidates = self._section(prompt, "CANDIDATES")
                assert candidates
                assert all(
                    item["metrics"] is not None for item in candidates
                )
            else:
                tool_results = self._section(prompt, "TOOL_RESULTS")
                assert tool_results["ok"] is True
                if stage == "anchor_check":
                    assert tool_results["anchor_candidate"]
                    assert tool_results["anchor_metrics"]
                    assert "daily_mse" in tool_results["anchor_metrics"]
                else:
                    assert tool_results["candidate_pool"]
                    for candidate in tool_results["candidate_pool"]:
                        assert candidate["metrics"] is not None
                        assert candidate["constraints_check"]["passed"] is True
            self.stages_seen.append((agent, stage))
        return super().call_json(**kwargs)  # type: ignore[arg-type]


def test_simulation_prompts_receive_runtime_tool_results_and_compact_snapshot(
    tmp_path: Path,
):
    store = SQLiteStore(tmp_path / "tool-aware.db")
    try:
        engine = build_demo_engine(store, tmp_path / "work")
        engine.data_provider = MismatchDemoProvider()
        llm = ToolAwareMockLLM()
        engine.llm = llm
        request = TaskRequest(
            target_fund_code="DEMO001",
            target_fund_name="离线演示基金",
            as_of=date(2026, 12, 18),
            fit_window=DateWindow(start=date(2026, 6, 1), end=date(2026, 11, 30)),
            validation_window=DateWindow(start=date(2026, 12, 1), end=date(2026, 12, 18)),
            monitor_start=date(2026, 12, 21),
            max_stock_weight=0.2,
            cash_range=(0.0, 0.0),
        )

        run = engine.run_research(request, run_id="RUN-TOOL-AWARE")

        assert run.status == "completed", run.error
        stages = set(llm.stages_seen)
        assert ("portfolio_researcher_1", "anchor_check") in stages
        assert ("portfolio_researcher_2", "simulation_2") in stages
        assert ("portfolio_researcher_3", "simulation_3") in stages
        assert {
            ("portfolio_researcher_1", "discussion"),
            ("portfolio_researcher_2", "discussion"),
            ("portfolio_researcher_3", "discussion"),
        } <= stages
    finally:
        store.close()


def test_cached_proposal_with_duplicate_proxy_symbol_is_discarded_on_resume(
    tmp_path: Path,
):
    store = SQLiteStore(tmp_path / "resume-validation.db")
    try:
        engine = build_demo_engine(store, tmp_path / "work")
        snapshot = small_snapshot()
        brief = small_brief(snapshot)
        invalid = PortfolioCandidate(
            candidate_id="P1-A",
            task_mode="fund_shadow",
            stock_weights={"600000": 0.2, "600001": 0.1, "600002": 0.1},
            proxy_weights={"600000": 0.1},
            cash_weight=0.5,
            rationale="旧运行生成的重复代码候选",
        )
        invalid_output = PortfolioResearcherOutput(
            agent="portfolio_researcher_1",
            stage="independent",
            status="ok",
            summary="旧输出",
            proposals=[invalid],
        )
        valid = invalid.model_copy(
            update={"proxy_weights": {}, "cash_weight": 0.6}
        )
        valid_output = invalid_output.model_copy(update={"proposals": [valid]})

        assert engine._usable_proposal_output(brief, invalid_output) is False
        assert engine._usable_proposal_output(brief, valid_output) is True
    finally:
        store.close()
