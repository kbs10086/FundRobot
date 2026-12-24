from __future__ import annotations

import math
from datetime import date, timedelta
from pathlib import Path

import pytest

from fund_shadow.demo import build_demo_engine
from fund_shadow.quant import DeterministicQuantEngine
from fund_shadow.sandbox import SubprocessSandbox
from fund_shadow.schemas import (
    DataQuality,
    DataResearcherOutput,
    DateWindow,
    DisclosedHolding,
    FundNav,
    IndustryAllocation,
    PortfolioCandidate,
    PortfolioMetrics,
    PriceBar,
    QualityCheck,
    Snapshot,
    TaskRequest,
)
from fund_shadow.simulation_tools import (
    _intent_holding_counts,
    anchor_candidate,
    build_anchor_tool_result,
    build_intent_tool_result,
    build_r2_tool_result,
    build_r3_tool_result,
    constraint_violations,
)
from fund_shadow.storage import SQLiteStore


DAYS = [date(2024, 1, 1) + timedelta(days=index) for index in range(12)]
SYMBOLS = ("600000", "600001", "600002")
RETURNS = {
    "600000": [0.01 * math.sin(index * 0.7) for index in range(11)],
    "600001": [0.012 * math.cos(index * 0.5) for index in range(11)],
    "600002": [0.008 * math.sin(index * 0.9 + 1.0) for index in range(11)],
}


def synthetic_snapshot() -> Snapshot:
    prices = []
    for symbol in SYMBOLS:
        level = 10.0
        prices.append(
            PriceBar(
                symbol=symbol,
                trade_date=DAYS[0],
                close=level,
                adjusted=True,
                source="test.fixture",
            )
        )
        for index, daily_return in enumerate(RETURNS[symbol], start=1):
            level *= 1.0 + daily_return
            prices.append(
                PriceBar(
                    symbol=symbol,
                    trade_date=DAYS[index],
                    close=level,
                    adjusted=True,
                    source="test.fixture",
                )
            )
    nav_level = 1.0
    navs = [FundNav(nav_date=DAYS[0], unit_nav=nav_level, source="test.fixture")]
    for index in range(11):
        daily_return = (
            0.2 * RETURNS["600000"][index]
            + 0.5 * RETURNS["600001"][index]
            + 0.2 * RETURNS["600002"][index]
        )
        nav_level *= 1.0 + daily_return
        navs.append(
            FundNav(nav_date=DAYS[index + 1], unit_nav=nav_level, source="test.fixture")
        )
    holdings = [
        DisclosedHolding(
            symbol="600000",
            weight=0.4,
            report_date=date(2023, 12, 31),
            availability_date=date(2024, 1, 1),
            report_id="R1",
        ),
        DisclosedHolding(
            symbol="600001",
            weight=0.3,
            report_date=date(2023, 12, 31),
            availability_date=date(2024, 1, 1),
            report_id="R1",
        ),
        DisclosedHolding(
            symbol="600002",
            weight=0.1,
            report_date=date(2023, 12, 31),
            availability_date=date(2024, 1, 1),
            report_id="R1",
        ),
    ]
    return Snapshot(
        task_mode="fund_shadow",
        target_fund_code="000039",
        target_fund_name="测试基金",
        as_of=DAYS[-1],
        fit_window=DateWindow(start=DAYS[0], end=DAYS[5]),
        validation_window=DateWindow(start=DAYS[6], end=DAYS[-1]),
        holdings=holdings,
        latest_quarterly_holdings=holdings,
        stock_prices=prices,
        fund_nav=navs,
        fund_type="混合型",
        fund_benchmark="测试基准",
        investment_strategy="测试策略",
        industry_allocation=[
            IndustryAllocation(
                industry="制造业",
                weight=0.5,
                report_date=date(2023, 12, 31),
                availability_date=date(2024, 1, 1),
                source="test.fixture",
            ),
            IndustryAllocation(
                industry="金融业",
                weight=0.3,
                report_date=date(2023, 12, 31),
                availability_date=date(2024, 1, 1),
                source="test.fixture",
            ),
        ],
        stock_industries={
            "600000": "制造业",
            "600001": "制造业",
            "600002": "金融业",
        },
        lookback_window=DateWindow(start=DAYS[0], end=DAYS[-1]),
        complete_report_kind="interim",
        complete_report_id="R1",
        complete_report_availability_date=date(2024, 1, 1),
        quality=DataQuality(eligible=True, coverage=1.0),
    )


def test_anchor_r2_and_r3_simulation_tools_use_lookback_mse(tmp_path: Path):
    snapshot = synthetic_snapshot()
    engine = DeterministicQuantEngine(SubprocessSandbox(tmp_path / "sandbox"))
    anchor = anchor_candidate(snapshot)
    assert anchor.candidate_id == "P1-A"
    assert anchor.stock_weights == pytest.approx(
        {"600000": 0.4, "600001": 0.3, "600002": 0.1}
    )
    assert anchor.cash_weight == pytest.approx(0.2)

    anchor_tool = build_anchor_tool_result(
        snapshot,
        engine,
        daily_mse_threshold=1e-12,
        total_return_gap_threshold=1e-12,
    )
    assert anchor_tool["ok"] is True
    assert anchor_tool["within_threshold"] is False
    anchor_metrics = anchor_tool["anchor_metrics"]
    assert anchor_metrics["daily_mse"] is not None
    assert anchor_metrics["daily_mse"] > 0
    assert anchor_metrics["total_return_gap"] is not None
    assert anchor_metrics["lookback_days"] == 11

    evaluated_anchor = anchor_tool["anchor_candidate"]
    r2_tool = build_r2_tool_result(
        snapshot,
        PortfolioCandidate.model_validate(evaluated_anchor),
        engine,
        max_stock_weight=0.6,
        daily_mse_threshold=1.0,
    )
    assert r2_tool["ok"] is True
    assert len(r2_tool["candidate_pool"]) == 2
    r2_candidates = r2_tool["candidate_pool"]
    assert all(item["constraints_check"]["passed"] for item in r2_candidates)
    assert all(
        item["metrics"]["daily_mse"] is not None for item in r2_candidates
    )
    assert min(item["metrics"]["daily_mse"] for item in r2_candidates) < anchor_metrics["daily_mse"]
    assert r2_tool["recommended_candidate_id"] in {
        item["candidate_id"] for item in r2_candidates
    }

    r3_tool = build_r3_tool_result(
        snapshot,
        PortfolioCandidate.model_validate(evaluated_anchor),
        engine,
        max_stock_weight=0.6,
        daily_mse_threshold=1.0,
    )
    assert r3_tool["ok"] is True
    assert len(r3_tool["candidate_pool"]) == 3
    assert all(
        item["constraints_check"]["passed"] for item in r3_tool["candidate_pool"]
    )
    assert all(
        item["metrics"]["daily_mse"] is not None
        for item in r3_tool["candidate_pool"]
    )
    assert all(
        max(item["stock_weights"].values()) <= 0.6000001
        for item in r3_tool["candidate_pool"]
    )
    assert all(
        abs(
            sum(item["stock_weights"].values())
            + sum(item["proxy_weights"].values())
            + item["cash_weight"]
            - 1.0
        )
        < 1e-6
        for item in r3_tool["candidate_pool"]
    )


def test_simulation_constraint_violations_cover_cap_and_universe():
    snapshot = synthetic_snapshot()
    candidate = anchor_candidate(snapshot)
    assert constraint_violations(candidate, allowed_universe=set(SYMBOLS), max_stock_weight=0.5) == []
    violations = constraint_violations(
        candidate,
        allowed_universe={"600000", "600001"},
        max_stock_weight=0.3,
    )
    assert any("股票池外代码" in item for item in violations)
    assert any("单票权重上限" in item for item in violations)


def test_data_researcher_can_override_simulation_thresholds_within_bounds(
    tmp_path: Path,
):
    store = SQLiteStore(tmp_path / "thresholds.db")
    try:
        engine = build_demo_engine(store, tmp_path / "work")
        output = DataResearcherOutput(
            agent="data_researcher",
            stage="snapshot",
            status="ok",
            summary="约束覆盖测试",
            simulation_constraints={
                "anchor_daily_mse_threshold": 0.001,
                "anchor_total_return_gap_threshold": 0.05,
                "simulation_daily_mse_threshold": 0.002,
            },
        )
        thresholds = engine._effective_thresholds(output)
        assert thresholds == {
            "anchor_daily_mse_threshold": 0.001,
            "anchor_total_return_gap_threshold": 0.05,
            "simulation_daily_mse_threshold": 0.002,
        }
        invalid = output.model_copy(
            update={
                "simulation_constraints": {
                    "anchor_daily_mse_threshold": -1,
                    "simulation_daily_mse_threshold": 99,
                }
            }
        )
        defaults = engine._effective_thresholds(invalid)
        assert defaults["anchor_daily_mse_threshold"] == 2e-5
        assert defaults["simulation_daily_mse_threshold"] == 8e-5
    finally:
        store.close()


INTENT_SYMBOLS = tuple(f"6000{index:02d}" for index in range(10, 20))


def intent_snapshot() -> Snapshot:
    prices = []
    for symbol_index, symbol in enumerate(INTENT_SYMBOLS):
        level = 10.0 + symbol_index
        for day_index, day in enumerate(DAYS):
            if day_index:
                daily_return = (
                    0.006 * math.sin(day_index * 0.4 + symbol_index * 0.7)
                    + 0.0008 * symbol_index
                )
                level *= 1.0 + daily_return
            prices.append(
                PriceBar(
                    symbol=symbol,
                    trade_date=day,
                    close=level,
                    adjusted=True,
                    source="test.fixture",
                )
            )
    return Snapshot(
        task_mode="portfolio_build",
        as_of=DAYS[-1],
        fit_window=DateWindow(start=DAYS[0], end=DAYS[5]),
        validation_window=DateWindow(start=DAYS[6], end=DAYS[-1]),
        stock_prices=prices,
        user_universe=list(INTENT_SYMBOLS),
        stock_industries={
            symbol: ("制造业" if index % 2 == 0 else "金融业")
            for index, symbol in enumerate(INTENT_SYMBOLS)
        },
        lookback_window=DateWindow(start=DAYS[0], end=DAYS[-1]),
        quality=DataQuality(
            eligible=True,
            checks=[
                QualityCheck(
                    name="intent_fixture",
                    status="pass",
                    detail="测试投资意向候选构建",
                )
            ],
            coverage=1.0,
        ),
    )


def intent_request(
    *,
    available_capital: float | None = None,
    strategy: str = "低波动",
) -> TaskRequest:
    return TaskRequest(
        task_mode="portfolio_build",
        universe=list(INTENT_SYMBOLS),
        strategy_template=strategy,
        available_capital=available_capital,
        volatility_tolerance="低",
        as_of=DAYS[-1],
        fit_window=DateWindow(start=DAYS[0], end=DAYS[5]),
        validation_window=DateWindow(start=DAYS[6], end=DAYS[-1]),
        lookback_trading_days=90,
    )


class StubQuantEngine:
    def evaluate_candidate(self, snapshot, candidate):
        return PortfolioMetrics(
            shadow_total_return=0.05,
            max_drawdown=-0.08,
            annualized_volatility=0.16,
            coverage=1.0,
            observation_count=11,
        )


def test_intent_builder_enforces_default_8_capital_counts_and_max_30():
    snapshot = intent_snapshot()
    stub = StubQuantEngine()
    default = build_intent_tool_result(
        snapshot, intent_request(available_capital=None), stub, max_stock_weight=0.2
    )
    assert default["ok"] is True
    assert default["holding_count_policy"]["mode"] == "default_holding_count"
    assert default["holding_count_policy"]["candidate_holding_counts"] == [8]
    assert len(default["candidate_pool"]) == 3
    assert {
        item["construction_parameters"]["holding_count"]
        for item in default["candidate_pool"]
    } == {8}
    assert default["recommended_candidate_id"] == "P3-LV-8"
    assert all(
        item["metrics"]["annualized_volatility"] is not None
        for item in default["candidate_pool"]
    )

    guided = build_intent_tool_result(
        snapshot,
        intent_request(available_capital=300_000, strategy="均衡分散"),
        stub,
        max_stock_weight=0.2,
    )
    assert guided["ok"] is True
    assert guided["holding_count_policy"]["mode"] == "capital_guided"
    assert guided["holding_count_policy"]["candidate_holding_counts"] == [5, 8, 10]
    assert {
        item["construction_parameters"]["holding_count"]
        for item in guided["candidate_pool"]
    } == {5, 8, 10}
    assert guided["recommended_candidate_id"] == "P3-EQ-8"

    momentum = build_intent_tool_result(
        snapshot,
        intent_request(available_capital=2_000_000, strategy="动量"),
        stub,
        max_stock_weight=0.2,
    )
    assert momentum["ok"] is True
    assert momentum["holding_count_policy"]["candidate_holding_counts"] == [10]
    assert momentum["recommended_candidate_id"] == "P3-MO-10"

    assert _intent_holding_counts(35, None) == [8]
    assert _intent_holding_counts(35, 99_000) == [5, 8]
    assert _intent_holding_counts(35, 2_000_000) == [10, 15, 20, 30]
    assert max(_intent_holding_counts(35, 2_000_000)) <= 30
