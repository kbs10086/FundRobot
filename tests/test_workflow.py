from __future__ import annotations

import math
import threading
import time
from datetime import date
from pathlib import Path

from pydantic import BaseModel

from fund_shadow.demo import DemoFixtureDataProvider, build_demo_engine
from fund_shadow.mock_llm import MockLLM
from fund_shadow.schemas import (
    DateWindow,
    PortfolioResearcherOutput,
    RiskResearcherOutput,
    TaskRequest,
)
from fund_shadow.storage import SQLiteStore


AS_OF = date(2026, 12, 18)
MONITOR_DATE = date(2026, 12, 21)


def make_request() -> TaskRequest:
    return TaskRequest(
        target_fund_code="DEMO001",
        target_fund_name="离线演示基金",
        as_of=AS_OF,
        fit_window=DateWindow(start=date(2026, 6, 1), end=date(2026, 11, 30)),
        validation_window=DateWindow(start=date(2026, 12, 1), end=AS_OF),
        monitor_start=MONITOR_DATE,
        max_stock_weight=0.2,
        cash_range=(0.0, 0.0),
    )


class MismatchDemoProvider(DemoFixtureDataProvider):
    """演示 fixture 的基金净值加入确定性扰动，用于触发详细模拟分支。"""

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


def build_mismatch_engine(store: SQLiteStore, work_dir: Path):
    engine = build_demo_engine(store, work_dir)
    engine.data_provider = MismatchDemoProvider()
    return engine


def test_demo_workflow_short_report_daily_brief_and_resume(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "workflow.db")
    try:
        engine = build_demo_engine(store, tmp_path / "work")
        run = engine.run_research(make_request(), run_id="RUN-OFFLINE")

        assert run.status == "completed", run.error
        assert run.current_stage == "short_report"
        assert run.version_id is not None
        assert run.selected_candidate_id == "P1-A"
        snapshot = store.get_snapshot(run.snapshot_id or "")
        assert snapshot.source == "DETERMINISTIC_TEST_FIXTURE_NOT_AKSHARE"
        assert snapshot.lookback_window is not None
        assert snapshot.complete_report_kind == "interim"
        candidates = store.list_candidates(run.run_id)
        assert {item.owner for item in candidates} == {"portfolio_researcher_1"}
        assert candidates[0].metrics is not None
        assert candidates[0].metrics.daily_mse == 0.0
        versions = store.list_versions(run.run_id)
        assert len(versions) == 1
        assert len(store.list_ledger(versions[0].version_id)) == 2
        research_reports = store.list_reports(run.run_id)
        assert {item.report_type for item in research_reports} == {"short_report"}
        short_report = research_reports[0]
        assert "没有重大调仓" in short_report.markdown
        assert Path(short_report.path).read_text(encoding="utf-8") == short_report.markdown
        assert store.list_risk_reviews(run.run_id) == []

        first_running: list[str] = []
        for event in store.list_events(run.run_id):
            if event.status == "running" and event.stage not in first_running:
                first_running.append(event.stage)
        expected_research_stages = [
            "intake",
            "data_snapshot",
            "anchor_check",
            "ledger_freeze",
            "short_report",
        ]
        assert [stage for stage in first_running if stage in expected_research_stages] == expected_research_stages

        metrics = engine.run_daily_monitor(run.version_id or "", MONITOR_DATE)
        assert metrics.monitor_date == MONITOR_DATE
        assert metrics.version_id == run.version_id
        reports = store.list_reports(run.run_id)
        assert {item.report_type for item in reports} == {"short_report", "daily_brief"}
        assert all(Path(item.path).exists() for item in reports)
        assert len(store.list_risk_reviews(run.run_id)) == 1

        llm = engine.llm
        assert isinstance(llm, MockLLM)
        call_count = len(llm.calls)
        run.status = "running"
        run.current_stage = "anchor_check"
        store.save_run(run)
        resumed = engine.resume_research(run.run_id)
        assert resumed.status == "completed", resumed.error
        assert resumed.current_stage == "short_report"
        assert len(store.list_versions(run.run_id)) == 1
        assert len(llm.calls) == call_count

        engine.run_daily_monitor(run.version_id or "", MONITOR_DATE)
        assert len(store.list_monitor_runs(run.version_id or "")) == 1
        assert len([item for item in store.list_reports(run.run_id) if item.report_type == "daily_brief"]) == 1
        assert len(llm.calls) == call_count

        stages = {(item.agent, item.stage) for item in store.list_audits(run.run_id)}
        assert ("portfolio_researcher_1", "anchor_check") in stages
        assert ("report_editor", "short_report") in stages
        assert ("risk_researcher", "pre_selection") not in stages
        assert ("portfolio_researcher_2", "simulation_2") not in stages
    finally:
        store.close()


def test_mismatch_workflow_enters_detailed_simulation_and_full_report(
    tmp_path: Path,
):
    store = SQLiteStore(tmp_path / "detailed.db")
    try:
        engine = build_mismatch_engine(store, tmp_path / "work")
        run = engine.run_research(make_request(), run_id="RUN-DETAILED")

        assert run.status == "completed", run.error
        assert run.current_stage == "full_report"
        assert run.version_id is not None
        candidates = store.list_candidates(run.run_id)
        assert {item.owner for item in candidates} == {
            "portfolio_researcher_1",
            "portfolio_researcher_2",
            "portfolio_researcher_3",
        }
        assert all(item.metrics is not None for item in candidates)
        assert any(
            item.metrics and item.metrics.daily_mse is not None and item.metrics.daily_mse > 0
            for item in candidates
        )
        versions = store.list_versions(run.run_id)
        assert len(versions) == 1
        assert len(store.list_ledger(versions[0].version_id)) == 2
        reports = store.list_reports(run.run_id)
        assert {item.report_type for item in reports} == {"full_report"}
        assert "模拟" in reports[0].markdown
        assert reports[0].attachments
        assert all(Path(path).exists() for path in reports[0].attachments)
        assert any(path.endswith(".svg") for path in reports[0].attachments)
        assert len(store.list_risk_reviews(run.run_id)) == 1
        stages = {(item.agent, item.stage) for item in store.list_audits(run.run_id)}
        for expected in [
            ("portfolio_researcher_1", "anchor_check"),
            ("portfolio_researcher_2", "simulation_2"),
            ("portfolio_researcher_3", "simulation_3"),
            ("portfolio_researcher_1", "discussion"),
            ("portfolio_researcher_2", "discussion"),
            ("portfolio_researcher_3", "discussion"),
            ("risk_researcher", "pre_selection"),
            ("report_editor", "full_report"),
        ]:
            assert expected in stages
        assert ("report_editor", "short_report") not in stages

        first_running: list[str] = []
        for event in store.list_events(run.run_id):
            if event.status == "running" and event.stage not in first_running:
                first_running.append(event.stage)
        expected_order = [
            "intake",
            "data_snapshot",
            "anchor_check",
            "simulation_2",
            "simulation_3",
            "discussion",
            "pre_selection",
            "ledger_freeze",
            "full_report",
        ]
        assert [stage for stage in first_running if stage in expected_order] == expected_order
    finally:
        store.close()


class ParallelCheckingMockLLM(MockLLM):
    def __init__(self) -> None:
        super().__init__()
        self.active_discussion = 0
        self.max_active_discussion = 0
        self._parallel_lock = threading.Lock()

    def call_json(self, **kwargs: object) -> BaseModel:
        if kwargs.get("stage") == "discussion":
            with self._parallel_lock:
                self.active_discussion += 1
                self.max_active_discussion = max(
                    self.max_active_discussion, self.active_discussion
                )
            time.sleep(0.08)
            try:
                return super().call_json(**kwargs)  # type: ignore[arg-type]
            finally:
                with self._parallel_lock:
                    self.active_discussion -= 1
        return super().call_json(**kwargs)  # type: ignore[arg-type]


def test_discussion_researchers_actually_run_in_parallel(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "parallel.db")
    try:
        engine = build_mismatch_engine(store, tmp_path / "work")
        checking_llm = ParallelCheckingMockLLM()
        engine.llm = checking_llm
        run = engine.run_research(make_request())
        assert run.status == "completed", run.error
        assert checking_llm.max_active_discussion == 3
    finally:
        store.close()


class RejectingRiskMockLLM(MockLLM):
    def call_json(self, **kwargs: object) -> BaseModel:
        if kwargs.get("stage") == "pre_selection":
            return RiskResearcherOutput(
                agent="risk_researcher",
                stage="pre_selection",
                status="blocked",
                summary="测试风控阻断",
                blockers=["测试高风险问题"],
                overall_verdict="reject",
            )
        return super().call_json(**kwargs)  # type: ignore[arg-type]


def test_non_ok_risk_status_blocks_without_freeze(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "blocked.db")
    try:
        engine = build_mismatch_engine(store, tmp_path / "work")
        engine.llm = RejectingRiskMockLLM()
        run = engine.run_research(make_request())
        assert run.status == "blocked"
        assert "测试高风险问题" in (run.error or "")
        assert store.list_versions(run.run_id) == []
        assert not any(item.report_type == "full_report" for item in store.list_reports(run.run_id))
    finally:
        store.close()


class IntakeRecoveryMockLLM(MockLLM):
    def __init__(self) -> None:
        super().__init__()
        self.intake_calls = 0

    def call_json(self, **kwargs: object) -> BaseModel:
        output = super().call_json(**kwargs)  # type: ignore[arg-type]
        if kwargs.get("stage") != "intake":
            return output
        self.intake_calls += 1
        if self.intake_calls == 1:
            return output.model_copy(
                update={
                    "status": "needs_more_data",
                    "summary": "模拟旧提示词把后续字段误判为阻断",
                    "blockers": ["快照为空，基金名称和股票池未知"],
                }
            )
        prompt = str(kwargs["user_prompt"])
        assert "正常初始状态" in prompt
        assert "data_researcher snapshot" in prompt
        assert '"fund_code_is_sufficient": true' in prompt
        return output


def test_intake_defers_snapshot_fields_and_resume_retries_non_ok_output(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "intake-recovery.db")
    try:
        engine = build_demo_engine(store, tmp_path / "work")
        llm = IntakeRecoveryMockLLM()
        engine.llm = llm
        request = make_request().model_copy(
            update={
                "target_fund_code": "000039",
                "target_fund_name": None,
                "universe": [],
            }
        )
        blocked = engine.run_research(request, run_id="RUN-INTAKE-000039")
        assert blocked.status == "blocked"
        assert llm.intake_calls == 1

        resumed = engine.resume_research(blocked.run_id)

        assert resumed.status == "completed", resumed.error
        assert resumed.current_stage == "short_report"
        assert llm.intake_calls == 2
        assert resumed.snapshot_id is not None
        assert resumed.version_id is not None
        assert any(item.report_type == "short_report" for item in store.list_reports(resumed.run_id))
    finally:
        store.close()
