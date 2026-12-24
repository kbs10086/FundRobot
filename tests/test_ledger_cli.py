from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fund_shadow import cli
from fund_shadow.ledger import VirtualPortfolioLedger
from fund_shadow.schemas import (
    DailyMonitorMetrics,
    DataQuality,
    DateWindow,
    PortfolioCandidate,
    PortfolioMetrics,
    ResearchRun,
    Snapshot,
    TaskRequest,
)
from fund_shadow.storage import SQLiteStore


AS_OF = date(2026, 12, 18)


def make_request() -> TaskRequest:
    return TaskRequest(
        target_fund_code="000001",
        as_of=AS_OF,
        fit_window=DateWindow(start=date(2026, 6, 1), end=date(2026, 11, 30)),
        validation_window=DateWindow(start=date(2026, 12, 1), end=AS_OF),
        monitor_start=date(2026, 12, 21),
        initial_capital=1_000_000,
    )


def make_snapshot() -> Snapshot:
    return Snapshot(
        task_mode="fund_shadow",
        target_fund_code="000001",
        as_of=AS_OF,
        fit_window=DateWindow(start=date(2026, 6, 1), end=date(2026, 11, 30)),
        validation_window=DateWindow(start=date(2026, 12, 1), end=AS_OF),
        quality=DataQuality(eligible=True, coverage=1.0),
    )


def make_candidate() -> PortfolioCandidate:
    return PortfolioCandidate(
        candidate_id="CAND-TEST",
        run_id="RUN-TEST",
        owner="portfolio_researcher_1",
        task_mode="fund_shadow",
        stock_weights={"600000": 0.6},
        proxy_weights={"000300": 0.3},
        cash_weight=0.1,
        metrics=PortfolioMetrics(
            fit_rmse=0.01,
            validation_rmse=0.02,
            tracking_error=0.03,
            observation_count=20,
        ),
        rationale="确定性测试候选",
    )


def test_freeze_persists_version_and_capital_entries(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "ledger.db")
    try:
        run = ResearchRun(run_id="RUN-TEST", request=make_request())
        store.create_run(run)
        snapshot = make_snapshot()
        candidate = make_candidate()
        store.save_snapshot(run.run_id, snapshot)
        store.save_candidate(run.run_id, candidate)

        version = VirtualPortfolioLedger(store).freeze(
            run.run_id,
            snapshot,
            candidate,
            run.request.initial_capital,
        )

        assert store.get_version(version.version_id) == version
        assert version.stock_weights == candidate.stock_weights
        assert version.proxy_weights == candidate.proxy_weights
        assert version.cash_weight == candidate.cash_weight
        assert version.metrics == candidate.metrics
        assert version.monitor_start == date(2026, 12, 21)
        entries = store.list_ledger(version.version_id)
        assert {entry.entry_type for entry in entries} == {"freeze", "initial_capital"}
        freeze_entry = next(entry for entry in entries if entry.entry_type == "freeze")
        capital_entry = next(entry for entry in entries if entry.entry_type == "initial_capital")
        assert freeze_entry.payload["candidate_id"] == candidate.candidate_id
        assert freeze_entry.payload["stock_weights"] == candidate.stock_weights
        assert capital_entry.amount == 1_000_000
    finally:
        store.close()


def test_freeze_rejects_candidate_without_deterministic_metrics(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "ledger.db")
    try:
        candidate = make_candidate().model_copy(update={"metrics": None})
        with pytest.raises(ValueError, match="确定性工具计算的指标"):
            VirtualPortfolioLedger(store).freeze(
                "RUN-TEST",
                make_snapshot(),
                candidate,
                1_000_000,
            )
        assert store.list_versions() == []
    finally:
        store.close()


class FakeDemoEngine:
    def __init__(self, store: SQLiteStore, work_dir: Path):
        self.store = store
        self.work_dir = work_dir
        self.ledger = VirtualPortfolioLedger(store)

    def run_research(self, request: TaskRequest, run_id: str | None = None) -> ResearchRun:
        run = ResearchRun(request=request, status="running")
        if run_id:
            run.run_id = run_id
        self.store.create_run(run)
        snapshot = make_snapshot().model_copy(
            update={
                "as_of": request.as_of,
                "fit_window": request.fit_window,
                "validation_window": request.validation_window,
            }
        )
        candidate = make_candidate().model_copy(update={"run_id": run.run_id})
        self.store.save_snapshot(run.run_id, snapshot)
        self.store.save_candidate(run.run_id, candidate)
        version = self.ledger.freeze(
            run.run_id,
            snapshot,
            candidate,
            request.initial_capital,
        )
        run.snapshot_id = snapshot.snapshot_id
        run.selected_candidate_id = candidate.candidate_id
        run.version_id = version.version_id
        run.status = "completed"
        run.current_stage = "completed"
        self.store.save_run(run)
        cli.MarkdownReportWriter(self.store).write(
            run.run_id,
            "full_report",
            "演示完整报告",
            "# 演示完整报告\n\n研究已完成。",
            self.work_dir / "reports",
        )
        return run

    def run_daily_monitor(self, version_id: str, monitor_date: date) -> DailyMonitorMetrics:
        metrics = DailyMonitorMetrics(
            version_id=version_id,
            monitor_date=monitor_date,
            previous_date=monitor_date.fromordinal(monitor_date.toordinal() - 1),
            fund_return=0.01,
            shadow_return=0.009,
            residual=0.001,
            cumulative_residual=0.001,
            contributions={"600000": 0.0006},
            fund_nav=1.01,
            previous_fund_nav=1.0,
            shadow_nav=1.009,
            previous_shadow_nav=1.0,
            data_quality_ok=True,
            alert_level="normal",
        )
        self.store.save_monitor(metrics)
        version = self.store.get_version(version_id)
        cli.MarkdownReportWriter(self.store).write(
            version.run_id,
            "daily_brief",
            "演示日频简报",
            "# 演示日频简报\n\n监测已完成。",
            self.work_dir / "reports",
        )
        return metrics


def test_cli_smoke_runs_research_and_next_weekday_monitor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cli,
        "build_demo_engine",
        lambda store, work_dir: FakeDemoEngine(store, work_dir),
    )
    result = CliRunner().invoke(
        cli.app,
        [
            "smoke",
            "--as-of",
            AS_OF.isoformat(),
            "--data-dir",
            str(tmp_path / "data"),
            "--work-dir",
            str(tmp_path / "work"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "演示完成" in result.output
    assert "2026-12-21" in result.output
    assert "生成路径" in result.output
    assert "API Key" not in result.output

    store = SQLiteStore(tmp_path / "data" / "fund_shadow.db")
    try:
        runs = store.list_runs()
        assert len(runs) == 1
        assert runs[0].status == "completed"
        versions = store.list_versions(runs[0].run_id)
        assert len(versions) == 1
        monitors = store.list_monitor_runs(versions[0].version_id)
        assert len(monitors) == 1
        assert monitors[0].monitor_date == date(2026, 12, 21)
        reports = store.list_reports(runs[0].run_id)
        assert {report.report_type for report in reports} == {"full_report", "daily_brief"}
        for report in reports:
            assert Path(report.path).read_text(encoding="utf-8") == report.markdown
    finally:
        store.close()
