from __future__ import annotations

import json
import math
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel
from typer.testing import CliRunner

from fund_shadow import cli
from fund_shadow.config import LLMConfig
from fund_shadow.data import AKShareDataProvider
from fund_shadow.demo import build_demo_engine
from fund_shadow.llm import BranchBlockedError, OpenAICompatibleClient
from fund_shadow.orchestrator import WorkflowEngine
from fund_shadow.quant import DeterministicQuantEngine, _DAILY_SCRIPT, _EVALUATE_SCRIPT
from fund_shadow.sandbox import SubprocessSandbox
from fund_shadow.schemas import DateWindow, TaskRequest
from fund_shadow.storage import SQLiteStore


AS_OF = date(2026, 12, 18)
MONITOR_DATE = date(2026, 12, 21)


def make_request() -> TaskRequest:
    return TaskRequest(
        target_fund_code="DEMO001",
        target_fund_name="独立验收演示基金",
        as_of=AS_OF,
        fit_window=DateWindow(start=date(2026, 6, 1), end=date(2026, 11, 30)),
        validation_window=DateWindow(start=date(2026, 12, 1), end=AS_OF),
        monitor_start=MONITOR_DATE,
        max_stock_weight=0.2,
        cash_range=(0.0, 0.0),
        initial_capital=123_456.0,
    )


def chat_response(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": content}}]},
    )


@pytest.mark.parametrize("merge_system", [False, True], ids=["system-user", "merged-user"])
def test_every_initial_and_repair_message_uses_only_system_or_user_and_audits_are_redacted(
    tmp_path: Path,
    merge_system: bool,
) -> None:
    secret = "sk-acceptance-secret-9f27"
    bodies: list[dict[str, Any]] = []
    outputs = iter(
        [
            json.dumps({"value": secret}),
            json.dumps({"value": secret}),
            '{"value": 17}',
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return chat_response(next(outputs))

    class Answer(BaseModel):
        value: int

    store = SQLiteStore(tmp_path / f"audit-{merge_system}.db")
    config = LLMConfig(
        base_url="https://llm.example.test/v1",
        model="acceptance-model",
        api_key=secret,
        network_retries=0,
        merge_system=merge_system,
    )
    try:
        with OpenAICompatibleClient(
            config,
            store,
            transport=httpx.MockTransport(handler),
        ) as client:
            answer = client.call_json(
                run_id="RUN-MESSAGE-QA",
                agent="research_director",
                stage="intake",
                system_prompt=f"系统提示不得泄露 {secret}",
                user_prompt=f"用户输入也不得泄露 {secret}",
                output_model=Answer,
            )

        assert answer.value == 17
        assert len(bodies) == 3
        assert all(set(body) == {"model", "messages"} for body in bodies)
        assert all(
            message["role"] in {"system", "user"}
            for body in bodies
            for message in body["messages"]
        )
        expected_lengths = [1, 2, 3] if merge_system else [2, 3, 4]
        assert [len(body["messages"]) for body in bodies] == expected_lengths
        assert secret not in json.dumps(bodies, ensure_ascii=False)
        audits = store.list_audits("RUN-MESSAGE-QA")
        assert [item.status for item in audits] == ["retrying", "retrying", "ok"]
        assert [item.repair_count for item in audits] == [0, 1, 2]
        assert secret not in json.dumps(
            [item.model_dump(mode="json") for item in audits],
            ensure_ascii=False,
        )
        assert secret not in _database_text(store.database_path)
    finally:
        store.close()


def test_branch_blocked_error_becomes_persisted_blocked_run(tmp_path: Path) -> None:
    class BlockedLLM:
        def call_json(self, **kwargs: object) -> object:
            raise BranchBlockedError(
                run_id="RUN-BRANCH-BLOCKED",
                agent="research_director",
                stage="intake",
                validation_errors=["独立验收：JSON 契约仍未满足"],
            )

    store = SQLiteStore(tmp_path / "blocked.db")
    try:
        engine = build_demo_engine(store, tmp_path / "work")
        engine.llm = BlockedLLM()
        run = engine.run_research(make_request(), run_id="RUN-BRANCH-BLOCKED")

        assert run.status == "blocked"
        assert run.current_stage == "intake"
        assert "独立验收：JSON 契约仍未满足" in (run.error or "")
        assert store.get_run(run.run_id).status == "blocked"
        assert store.list_versions(run.run_id) == []
        blocked_events = [item for item in store.list_events(run.run_id) if item.status == "blocked"]
        assert len(blocked_events) == 1
        assert blocked_events[0].stage == "intake"
    finally:
        store.close()


def test_default_real_research_window_is_rolling_90_calendar_days() -> None:
    request = cli._build_request(as_of=AS_OF.isoformat())

    assert request.fit_window.start.isoformat() == "2026-09-20"
    assert request.validation_window is not None
    assert request.validation_window.end == AS_OF
    assert (AS_OF - request.fit_window.start).days == 89


def test_real_engine_assembles_without_network_on_unicode_windows_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("LLM_MODEL", "assembly-only")
    monkeypatch.setenv("LLM_API_KEY", "sk-assembly-not-for-network")
    monkeypatch.setenv("LLM_EXTRA_PARAMS", "{}")
    monkeypatch.setenv("AKSHARE_CACHE_HOURS", "12")
    monkeypatch.setenv("AKSHARE_REQUEST_INTERVAL_SECONDS", "2.25")
    monkeypatch.setenv("SANDBOX_TIMEOUT_SECONDS", "7")

    def no_network(*args: object, **kwargs: object) -> object:
        raise AssertionError("装配阶段不得发起网络请求")

    monkeypatch.setattr(httpx.Client, "post", no_network)
    store = SQLiteStore(tmp_path / "中文 数据" / "assembly.db")
    engine: WorkflowEngine | None = None
    try:
        engine = cli._build_real_engine(store, tmp_path / "工作 目录")
        assert isinstance(engine, WorkflowEngine)
        assert isinstance(engine.llm, OpenAICompatibleClient)
        assert isinstance(engine.data_provider, AKShareDataProvider)
        assert isinstance(engine.quant_engine, DeterministicQuantEngine)
        assert isinstance(engine.quant_engine.sandbox, SubprocessSandbox)
        assert engine.data_provider.cache_hours == 12
        assert engine.data_provider.request_interval_seconds == 2.25
        assert engine.quant_engine.sandbox.timeout_seconds == 7
        assert engine.quant_engine.sandbox.work_dir.is_dir()
        assert engine.data_provider.cache_dir.is_dir()
    finally:
        if engine is not None and isinstance(engine.llm, OpenAICompatibleClient):
            engine.llm.close()
        store.close()


def test_real_cli_smoke_uses_subprocess_for_all_candidate_and_daily_quant_and_persists_complete_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "sk-smoke-must-not-be-persisted"
    monkeypatch.setenv("LLM_API_KEY", secret)
    sandbox_calls: list[tuple[str, dict[str, Any]]] = []
    original_execute = SubprocessSandbox.execute

    def recording_execute(
        sandbox: SubprocessSandbox,
        script: str,
        input_data: dict[str, Any],
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        sandbox_calls.append((script, input_data))
        return original_execute(sandbox, script, input_data, timeout_seconds)

    monkeypatch.setattr(SubprocessSandbox, "execute", recording_execute)
    data_dir = tmp_path / "独立 smoke 数据"
    work_dir = tmp_path / "独立 smoke 工作"
    arguments = [
        "smoke",
        "--as-of",
        AS_OF.isoformat(),
        "--monitor-date",
        MONITOR_DATE.isoformat(),
        "--initial-capital",
        "123456",
        "--run-id",
        "RUN-REAL-CLI-QA",
        "--data-dir",
        str(data_dir),
        "--work-dir",
        str(work_dir),
    ]
    runner = CliRunner()
    result = runner.invoke(cli.app, arguments)

    assert result.exit_code == 0, result.output
    assert "演示完成" in result.output
    assert secret not in result.output
    # 锚定工具评估 + 锚定落库前校验 + 日频监测
    assert sum(script == _EVALUATE_SCRIPT for script, _ in sandbox_calls) == 2
    assert sum(script == _DAILY_SCRIPT for script, _ in sandbox_calls) == 1
    assert len(sandbox_calls) == 3
    assert secret not in json.dumps([input_data for _, input_data in sandbox_calls])

    repeated = runner.invoke(cli.app, arguments)
    assert repeated.exit_code == 0, repeated.output
    assert len(sandbox_calls) == 3

    database_path = data_dir / "fund_shadow.db"
    assert database_path.is_file()
    store = SQLiteStore(database_path)
    try:
        runs = store.list_runs()
        assert len(runs) == 1
        run = runs[0]
        assert run.run_id == "RUN-REAL-CLI-QA"
        assert run.status == "completed"
        assert run.current_stage == "daily_brief"
        assert run.snapshot_id and run.version_id and run.selected_candidate_id
        snapshot = store.get_snapshot(run.snapshot_id)
        assert snapshot.source == "DETERMINISTIC_TEST_FIXTURE_NOT_AKSHARE"
        candidates = store.list_candidates(run.run_id)
        assert len(candidates) == 1
        assert candidates[0].owner == "portfolio_researcher_1"
        assert candidates[0].metrics is not None
        assert candidates[0].metrics.daily_mse == pytest.approx(0.0, abs=1e-12)

        versions = store.list_versions(run.run_id)
        assert len(versions) == 1
        version = versions[0]
        assert version.status == "frozen"
        assert version.version_id == run.version_id
        assert version.candidate_id == run.selected_candidate_id
        selected = store.get_candidate(run.run_id, run.selected_candidate_id)
        assert version.metrics == selected.metrics
        ledger = store.list_ledger(version.version_id)
        assert {item.entry_type for item in ledger} == {"freeze", "initial_capital"}
        capital = next(item for item in ledger if item.entry_type == "initial_capital")
        assert capital.amount == 123_456.0

        monitors = store.list_monitor_runs(version.version_id)
        assert len(monitors) == 1
        monitor = monitors[0]
        assert monitor.monitor_date == MONITOR_DATE
        assert monitor.previous_date == AS_OF
        assert monitor.residual == pytest.approx(monitor.shadow_return - monitor.fund_return)
        assert monitor.cumulative_residual == pytest.approx(monitor.residual)
        assert sum(monitor.contributions.values()) == pytest.approx(monitor.shadow_return)
        assert all(
            math.isfinite(value)
            for value in (
                monitor.fund_return,
                monitor.shadow_return,
                monitor.residual,
                monitor.cumulative_residual,
            )
        )

        reports = store.list_reports(run.run_id)
        assert {item.report_type for item in reports} == {"short_report", "daily_brief"}
        assert len(reports) == 2
        for report in reports:
            path = Path(report.path)
            assert path.is_absolute() and path.is_file()
            assert path.read_text(encoding="utf-8") == report.markdown
            assert secret not in report.markdown
        short_report = next(item for item in reports if item.report_type == "short_report")
        daily_report = next(item for item in reports if item.report_type == "daily_brief")
        assert version.version_id in short_report.markdown
        assert "没有重大调仓" in short_report.markdown
        assert MONITOR_DATE.isoformat() in daily_report.markdown

        audits = store.list_audits(run.run_id)
        assert len(audits) == 8
        assert all(item.status == "ok" for item in audits)
        assert len(store.list_risk_reviews(run.run_id)) == 1
        assert any(item.status == "blocked" for item in store.list_events(run.run_id)) is False
        assert secret not in _database_text(database_path)

        with sqlite3.connect(database_path) as connection:
            assert connection.execute(
                "SELECT status,current_stage FROM runs WHERE run_id=?",
                (run.run_id,),
            ).fetchone() == ("completed", "daily_brief")
            assert connection.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] == 1
            assert connection.execute("SELECT COUNT(*) FROM audit_logs").fetchone()[0] == 8
            assert connection.execute("SELECT COUNT(*) FROM portfolio_versions").fetchone()[0] == 1
            assert connection.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0] == 2
            assert connection.execute("SELECT COUNT(*) FROM monitor_runs").fetchone()[0] == 1
            assert connection.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 2
    finally:
        store.close()

    versions_result = runner.invoke(cli.app, ["versions", "--data-dir", str(data_dir)])
    assert versions_result.exit_code == 0, versions_result.output
    assert run.version_id in versions_result.output
    audits_result = runner.invoke(cli.app, ["audits", "--data-dir", str(data_dir)])
    assert audits_result.exit_code == 0, audits_result.output
    assert "审计复盘" in audits_result.output
    assert "没有找到审计记录" not in audits_result.output


def _database_text(database_path: Path) -> str:
    tables = (
        "runs",
        "snapshots",
        "candidates",
        "audit_logs",
        "workflow_events",
        "risk_reviews",
        "portfolio_versions",
        "ledger_entries",
        "monitor_runs",
        "reports",
    )
    with sqlite3.connect(database_path) as connection:
        rows = [connection.execute(f"SELECT * FROM {table}").fetchall() for table in tables]
    return repr(rows)
