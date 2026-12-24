"""Web 工作台后端与交互边界测试。

覆盖新增的 ``GET /api/jobs``、``POST /api/jobs`` 的 ``resume`` / ``sync`` 任务，
以及既有只读查询、健康检查、静态资源与路径穿越等 HTTP 边界。

测试约束：
- 完全离线：不访问 AKShare / 真实网络，不调用真实 LLM。
- 完全隔离：所有数据库与报告都放在 ``tmp_path`` 下，不写入真实 ``var/``。
- 后台任务通过 monkeypatch ``Workbench._execute_job`` 替换为确定性 stub；
  ``sync`` / ``resume`` 另外各有一条使用假数据源 / 假引擎的真实分支测试。
- 每个测试都还原 ``LLM_*`` 环境变量并屏蔽项目根 ``.env``，避免依赖本机配置。
- 后台线程与 HTTP 服务器均在 ``finally`` 中关闭。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any, Iterator
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pytest

from fund_shadow import data as data_module
from fund_shadow import demo as demo_module
from fund_shadow import web as web_module
from fund_shadow.demo import DemoFixtureDataProvider
from fund_shadow.schemas import (
    DailyMonitorMetrics,
    DataQuality,
    DateWindow,
    PortfolioMetrics,
    PortfolioVersion,
    ReportArtifact,
    ResearchRun,
    RunAuditLog,
    Snapshot,
    TaskRequest,
)
from fund_shadow.storage import SQLiteStore
from fund_shadow.web import ApiError, Job, Workbench, create_server

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = REPO_ROOT / "web"
AS_OF = date(2026, 12, 18)
MONITOR_START = date(2026, 12, 21)
REPORT_MARKDOWN = "# 简短研究报告\n\n测试用报告正文。\n"

JOB_SNAPSHOT_KEYS = {
    "id",
    "type",
    "profile",
    "title",
    "status",
    "stage",
    "stage_label",
    "run_id",
    "result",
    "error",
    "logs",
    "created_at",
    "started_at",
    "finished_at",
}
SYNC_SUMMARY_KEYS = {
    "task_mode",
    "as_of",
    "holdings",
    "symbols",
    "price_bars",
    "nav_points",
    "coverage",
    "source",
    "warnings",
}


# ---------------------------------------------------------------------------
# 环境隔离
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def isolate_llm_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """清空 LLM_* 环境变量并屏蔽项目根 .env，测试不依赖本机真实 LLM 配置。"""

    for key in list(os.environ):
        if key.startswith("LLM_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(web_module, "dotenv_values", lambda *_args, **_kwargs: {})


def _configure_llm(
    monkeypatch: pytest.MonkeyPatch,
    *,
    api_key: str = "sk-test-sentinel-9f3a",
) -> str:
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.invalid/v1")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_API_KEY", api_key)
    return api_key


# ---------------------------------------------------------------------------
# 数据夹具：只写 tmp_path，不碰真实 var/
# ---------------------------------------------------------------------------


def _make_request(fund_code: str = "000001", fund_name: str = "测试基金") -> TaskRequest:
    return TaskRequest(
        task_mode="fund_shadow",
        target_fund_code=fund_code,
        target_fund_name=fund_name,
        as_of=AS_OF,
        fit_window=DateWindow(start=date(2026, 9, 20), end=date(2026, 11, 18)),
        validation_window=DateWindow(start=date(2026, 11, 19), end=AS_OF),
        monitor_start=MONITOR_START,
        max_stock_weight=0.2,
        initial_capital=1_000_000,
    )


def _make_run(
    run_id: str,
    *,
    status: str,
    stage: str,
    fund_code: str = "000001",
    version_id: str | None = None,
    error: str | None = None,
) -> ResearchRun:
    return ResearchRun(
        run_id=run_id,
        request=_make_request(fund_code),
        status=status,
        current_stage=stage,
        version_id=version_id,
        error=error,
    )


def _seed_database(
    data_dir: Path,
    *,
    runs: list[ResearchRun],
    versions: list[PortfolioVersion] | None = None,
    reports: list[ReportArtifact] | None = None,
    audits: list[RunAuditLog] | None = None,
    monitors: list[DailyMonitorMetrics] | None = None,
) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    store = SQLiteStore(data_dir / "fund_shadow.db")
    try:
        for run in runs:
            store.create_run(run)
        for version in versions or []:
            store.save_version(version)
        for report in reports or []:
            store.save_report(report)
        for audit in audits or []:
            store.save_audit(audit)
        for monitor in monitors or []:
            store.save_monitor(monitor)
    finally:
        store.close()


def _db_counts(data_dir: Path) -> dict[str, int]:
    """直接读 SQLite 计数，用于断言只读接口/预取任务没有写库。"""

    connection = sqlite3.connect(str(data_dir / "fund_shadow.db"))
    try:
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
        return {
            table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in tables
        }
    finally:
        connection.close()


@pytest.fixture
def workbench(tmp_path: Path) -> Workbench:
    """独立研究库 + 独立演示库的最小 Web 工作台。"""

    main_dir = tmp_path / "main"
    demo_dir = tmp_path / "demo"
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_path = reports_dir / "short_report.md"
    # 用 write_bytes 避免 Windows 文本模式的换行转换，保证下载内容与数据库一致。
    report_path.write_bytes(REPORT_MARKDOWN.encode("utf-8"))

    fit_window = DateWindow(start=date(2026, 9, 20), end=date(2026, 11, 18))
    version = PortfolioVersion(
        version_id="VER-MAIN-DONE",
        run_id="RUN-MAIN-DONE",
        snapshot_id="SNAP-MAIN-DONE",
        candidate_id="P1-A",
        as_of=AS_OF,
        stock_weights={"600000": 0.6, "600036": 0.2},
        proxy_weights={},
        cash_weight=0.2,
        metrics=PortfolioMetrics(lookback_days=90, coverage=0.96),
        fit_window=fit_window,
        monitor_start=MONITOR_START,
    )
    report = ReportArtifact(
        report_id="RPT-MAIN-1",
        run_id="RUN-MAIN-DONE",
        report_type="short_report",
        title="简短研究报告",
        markdown=REPORT_MARKDOWN,
        path=str(report_path),
    )
    audit = RunAuditLog(
        audit_id="AUD-MAIN-1",
        run_id="RUN-MAIN-DONE",
        agent="report_editor",
        stage="short_report",
        attempt=0,
        raw_output="{}",
        parsed_result={"ok": True},
        status="ok",
    )
    monitor = DailyMonitorMetrics(
        monitor_id="MON-MAIN-1",
        version_id="VER-MAIN-DONE",
        monitor_date=MONITOR_START,
        previous_date=AS_OF,
        fund_return=0.001,
        shadow_return=0.0012,
        residual=0.0002,
        cumulative_residual=0.0002,
        contributions={"600000": 0.0001},
        fund_nav=1.001,
        previous_fund_nav=1.0,
        shadow_nav=1.0012,
        previous_shadow_nav=1.0,
        data_quality_ok=True,
        alert_level="normal",
    )
    _seed_database(
        main_dir,
        runs=[
            _make_run(
                "RUN-MAIN-DONE",
                status="completed",
                stage="short_report",
                version_id="VER-MAIN-DONE",
            ),
            _make_run(
                "RUN-MAIN-BLOCKED",
                status="blocked",
                stage="anchor_check",
                error="等待补充数据",
            ),
        ],
        versions=[version],
        reports=[report],
        audits=[audit],
        monitors=[monitor],
    )
    _seed_database(
        demo_dir,
        runs=[
            _make_run(
                "RUN-DEMO-DONE",
                status="completed",
                stage="short_report",
                version_id="VER-DEMO-DONE",
            ),
            _make_run("RUN-DEMO-RUNNING", status="running", stage="data_snapshot"),
        ],
    )
    return Workbench(data_dir=main_dir, demo_data_dir=demo_dir, static_dir=STATIC_DIR)


# ---------------------------------------------------------------------------
# 后台任务 stub 与轮询辅助
# ---------------------------------------------------------------------------


def _install_stub_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> list[dict[str, Any]]:
    """替换 Workbench._execute_job，保留 submit_job 的校验与 202 异步语义。"""

    calls: list[dict[str, Any]] = []

    def fake_execute_job(self: Workbench, job: Job) -> dict[str, Any]:
        calls.append(
            {
                "id": job.id,
                "type": job.type,
                "profile": job.profile,
                "title": job.title,
                "params": dict(job.params),
            }
        )
        if job.type == "resume":
            return {
                "run_id": job.params.get("_run_id"),
                "version_id": None,
                "report_ids": [],
            }
        if job.type == "sync":
            return {
                "summary": {
                    "task_mode": "fund_shadow",
                    "as_of": "2026-12-18",
                    "holdings": 6,
                    "symbols": 6,
                    "price_bars": 60,
                    "nav_points": 60,
                    "coverage": 1.0,
                    "source": "STUB",
                    "warnings": [],
                }
            }
        return {"run_id": "RUN-STUB", "version_id": None, "report_ids": []}

    monkeypatch.setattr(Workbench, "_execute_job", fake_execute_job)
    return calls


def _wait_for_job(
    workbench: Workbench,
    job_id: str,
    *,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """轮询任务直到结束，并等待活跃任务标记清理（避免紧邻提交触发 409）。"""

    deadline = time.monotonic() + timeout
    snapshot = workbench.job(job_id)
    while snapshot["status"] in {"queued", "running"} and time.monotonic() < deadline:
        time.sleep(0.005)
        snapshot = workbench.job(job_id)
    if snapshot["status"] in {"queued", "running"}:
        raise AssertionError(f"任务 {job_id} 在 {timeout} 秒内未结束：{snapshot['status']}")
    while time.monotonic() < deadline:
        if workbench.health().get("active_job") is None:
            break
        time.sleep(0.005)
    return snapshot


def _submit_job(
    workbench: Workbench,
    payload: dict[str, Any],
    *,
    timeout: float = 10.0,
    wait: bool = True,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        try:
            submitted = workbench.submit_job(payload)
            break
        except ApiError as exc:
            # 上一个任务线程清理活跃标记存在极短窗口，重试 409 避免偶发失败。
            if exc.status == 409 and time.monotonic() < deadline:
                time.sleep(0.01)
                continue
            raise
    if not wait:
        return submitted
    return _wait_for_job(workbench, submitted["id"], timeout=timeout)


# ---------------------------------------------------------------------------
# HTTP 辅助
# ---------------------------------------------------------------------------


def _lower_headers(headers: Any) -> dict[str, str]:
    return {str(name).lower(): str(value) for name, value in headers.items()}


def _http_request(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    data: bytes | None = None
    headers: dict[str, str] = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, _lower_headers(response.headers), response.read()
    except HTTPError as exc:
        try:
            body = exc.read()
        finally:
            exc.close()
        return exc.code, _lower_headers(exc.headers), body


def _http_get(url: str) -> tuple[int, dict[str, str], bytes]:
    return _http_request(url)


def _http_post_json(url: str, payload: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    return _http_request(url, method="POST", payload=payload)


def _wait_http_ready(base: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urlopen(base + "/api/health", timeout=1) as response:
                if response.status == 200:
                    response.read()
                    return
        except (URLError, OSError) as exc:
            last_error = exc
        time.sleep(0.02)
    raise AssertionError(f"测试 Web 服务未就绪：{last_error}")


@contextmanager
def _running_server(workbench: Workbench) -> Iterator[str]:
    server = create_server(workbench, port=0)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        name="fund-shadow-test-web",
        daemon=True,
    )
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        _wait_http_ready(base)
        yield base
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def live_server(workbench: Workbench) -> Iterator[str]:
    with _running_server(workbench) as base:
        yield base


def _http_wait_job(base: str, job_id: str, *, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    snapshot: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        status, _headers, body = _http_get(f"{base}/api/jobs/{job_id}")
        assert status == 200
        snapshot = json.loads(body)
        if snapshot["status"] in {"completed", "failed"}:
            break
        time.sleep(0.01)
    else:
        raise AssertionError(f"HTTP 任务 {job_id} 在 {timeout} 秒内未结束：{snapshot}")
    while time.monotonic() < deadline:
        _status, _headers, body = _http_get(f"{base}/api/jobs")
        if json.loads(body)["active_job"] is None:
            break
        time.sleep(0.01)
    return snapshot


# ---------------------------------------------------------------------------
# GET /api/jobs：空列表、排序、过滤与 24 条上限
# ---------------------------------------------------------------------------


def test_jobs_list_is_empty_initially_and_rejects_unknown_profile(
    workbench: Workbench,
) -> None:
    assert workbench.jobs() == {"jobs": [], "active_job": None}
    assert workbench.jobs("main") == {"jobs": [], "active_job": None}
    assert workbench.jobs("demo") == {"jobs": [], "active_job": None}

    with pytest.raises(ApiError) as excinfo:
        workbench.jobs("ghost")
    assert excinfo.value.status == 400
    assert excinfo.value.message == "未知数据源: ghost"


def test_jobs_list_newest_first_and_filtered_by_profile(
    monkeypatch: pytest.MonkeyPatch,
    workbench: Workbench,
) -> None:
    calls = _install_stub_executor(monkeypatch)
    first = _submit_job(
        workbench,
        {"profile": "main", "type": "sync", "fund_code": "000001", "as_of": "2026-12-18"},
    )
    second = _submit_job(
        workbench,
        {
            "profile": "demo",
            "type": "demo_smoke",
            "fund_code": "000001",
            "as_of": "2026-12-18",
        },
    )
    third = _submit_job(
        workbench,
        {"profile": "demo", "type": "resume", "run_id": "RUN-DEMO-RUNNING"},
    )

    assert first["type"] == "sync"
    assert first["title"] == "数据预取 · 000001"
    assert first["status"] == "completed"
    assert second["type"] == "demo_smoke"
    assert second["title"] == "离线演示 · 000001"
    assert third["type"] == "resume"
    assert third["title"] == "恢复运行 · RUN-DEMO-RUNNING"

    state = workbench.jobs()
    assert state["active_job"] is None
    assert [item["id"] for item in state["jobs"]] == [
        third["id"],
        second["id"],
        first["id"],
    ]
    created = [item["created_at"] for item in state["jobs"]]
    assert created == sorted(created, reverse=True)
    for item in state["jobs"]:
        assert JOB_SNAPSHOT_KEYS <= set(item)
        assert item["status"] == "completed"
        assert item["result"] is not None

    assert [item["id"] for item in workbench.jobs("main")["jobs"]] == [first["id"]]
    assert [item["id"] for item in workbench.jobs("demo")["jobs"]] == [
        third["id"],
        second["id"],
    ]
    assert workbench.jobs("main")["active_job"] is None
    assert workbench.jobs("demo")["active_job"] is None
    # 显式空 profile 与 main 等价（与 /api/runs?profile= 的归一化保持一致）
    assert [item["id"] for item in workbench.jobs("")["jobs"]] == [first["id"]]

    assert [call["type"] for call in calls] == ["sync", "demo_smoke", "resume"]
    assert calls[0]["params"]["_request"].target_fund_code == "000001"
    assert calls[0]["params"]["_request"].as_of == AS_OF
    assert calls[2]["params"]["_run_id"] == "RUN-DEMO-RUNNING"
    assert [call["title"] for call in calls] == [
        "数据预取 · 000001",
        "离线演示 · 000001",
        "恢复运行 · RUN-DEMO-RUNNING",
    ]


def test_jobs_list_keeps_only_latest_24(
    monkeypatch: pytest.MonkeyPatch,
    workbench: Workbench,
) -> None:
    _install_stub_executor(monkeypatch)
    submitted_ids: list[str] = []
    for index in range(26):
        job = _submit_job(
            workbench,
            {
                "profile": "demo",
                "type": "demo_smoke",
                "fund_code": f"{index:06d}",
                "as_of": "2026-12-18",
            },
        )
        submitted_ids.append(job["id"])

    state = workbench.jobs()
    assert state["active_job"] is None
    listed = [item["id"] for item in state["jobs"]]
    assert len(listed) == 24
    assert listed == list(reversed(submitted_ids[-24:]))
    assert set(submitted_ids[:2]).isdisjoint(listed)
    assert set(submitted_ids[-24:]) == set(listed)
    assert [item["id"] for item in workbench.jobs("demo")["jobs"]] == listed
    assert workbench.jobs("main")["jobs"] == []


def test_active_job_is_visible_while_running_and_blocks_second_submit(
    monkeypatch: pytest.MonkeyPatch,
    workbench: Workbench,
) -> None:
    gate = threading.Event()
    started = threading.Event()
    executed: list[str] = []

    def fake_execute_job(self: Workbench, job: Job) -> dict[str, Any]:
        executed.append(job.id)
        started.set()
        if not gate.wait(10):
            raise RuntimeError("stub 执行超时")
        return {
            "summary": {
                "task_mode": "fund_shadow",
                "as_of": "2026-12-18",
                "holdings": 6,
                "symbols": 6,
                "price_bars": 60,
                "nav_points": 60,
                "coverage": 1.0,
                "source": "STUB",
                "warnings": [],
            }
        }

    monkeypatch.setattr(Workbench, "_execute_job", fake_execute_job)
    try:
        submitted = _submit_job(
            workbench,
            {
                "profile": "main",
                "type": "sync",
                "fund_code": "000001",
                "as_of": "2026-12-18",
            },
            wait=False,
        )
        assert started.wait(5), "stub 执行器没有开始执行"
        main_state = workbench.jobs("main")
        assert main_state["active_job"] is not None
        assert main_state["active_job"]["id"] == submitted["id"]
        assert main_state["active_job"]["status"] in {"queued", "running"}
        assert len(main_state["jobs"]) == 1
        assert workbench.jobs("demo") == {"jobs": [], "active_job": None}
        assert workbench.jobs()["active_job"]["id"] == submitted["id"]
        assert workbench.health()["active_job"]["id"] == submitted["id"]

        with pytest.raises(ApiError) as excinfo:
            workbench.submit_job(
                {
                    "profile": "demo",
                    "type": "demo_smoke",
                    "fund_code": "000001",
                    "as_of": "2026-12-18",
                }
            )
        assert excinfo.value.status == 409
        assert "已有任务正在运行" in excinfo.value.message
        assert workbench.jobs()["active_job"]["id"] == submitted["id"]

        gate.set()
        done = _wait_for_job(workbench, submitted["id"])
        assert done["status"] == "completed"
        assert executed == [submitted["id"]]
        assert workbench.jobs()["active_job"] is None
        assert workbench.jobs("main")["active_job"] is None
    finally:
        gate.set()


# ---------------------------------------------------------------------------
# POST /api/jobs：resume 校验与成功路径
# ---------------------------------------------------------------------------


def test_resume_validation_rejects_bad_requests_without_creating_jobs(
    monkeypatch: pytest.MonkeyPatch,
    workbench: Workbench,
    tmp_path: Path,
) -> None:
    _install_stub_executor(monkeypatch)

    # 缺少 / 空白 run_id
    for payload in (
        {"profile": "demo", "type": "resume"},
        {"profile": "demo", "type": "resume", "run_id": ""},
        {"profile": "demo", "type": "resume", "run_id": "   "},
    ):
        with pytest.raises(ApiError) as excinfo:
            workbench.submit_job(payload)
        assert excinfo.value.status == 400
        assert excinfo.value.message == "请选择要恢复的运行"

    # 未知数据源
    with pytest.raises(ApiError) as excinfo:
        workbench.submit_job({"profile": "ghost", "type": "resume", "run_id": "RUN-X"})
    assert excinfo.value.status == 400
    assert excinfo.value.message == "未知数据源: ghost"

    # 运行不存在
    with pytest.raises(ApiError) as excinfo:
        workbench.submit_job(
            {"profile": "demo", "type": "resume", "run_id": "RUN-NOT-EXIST"}
        )
    assert excinfo.value.status == 404
    assert excinfo.value.message == "研究运行不存在"

    # 已完成（main 与 demo，且先于 LLM 校验返回）
    for profile, run_id in (("main", "RUN-MAIN-DONE"), ("demo", "RUN-DEMO-DONE")):
        with pytest.raises(ApiError) as excinfo:
            workbench.submit_job({"profile": profile, "type": "resume", "run_id": run_id})
        assert excinfo.value.status == 400
        assert excinfo.value.message == "该运行已完成，无需恢复"

    # 该数据源还没有数据库
    empty = Workbench(
        data_dir=tmp_path / "no-main",
        demo_data_dir=tmp_path / "no-demo",
        static_dir=STATIC_DIR,
    )
    with pytest.raises(ApiError) as excinfo:
        empty.submit_job({"profile": "demo", "type": "resume", "run_id": "RUN-DEMO-RUNNING"})
    assert excinfo.value.status == 404
    assert excinfo.value.message == "所选数据源还没有数据库"
    assert empty.jobs() == {"jobs": [], "active_job": None}

    # main profile 未配置 LLM
    assert workbench.llm_status()["configured"] is False
    with pytest.raises(ApiError) as excinfo:
        workbench.submit_job(
            {"profile": "main", "type": "resume", "run_id": "RUN-MAIN-BLOCKED"}
        )
    assert excinfo.value.status == 400
    assert "真实引擎尚未配置" in excinfo.value.message

    # 未知任务类型
    with pytest.raises(ApiError) as excinfo:
        workbench.submit_job({"profile": "demo", "type": "resume-unknown"})
    assert excinfo.value.status == 400
    assert excinfo.value.message == "不支持的任务类型"

    # 所有失败提交都不应留下任务记录
    assert workbench.jobs() == {"jobs": [], "active_job": None}


def test_resume_success_paths_with_stub_executor(
    monkeypatch: pytest.MonkeyPatch,
    workbench: Workbench,
) -> None:
    calls = _install_stub_executor(monkeypatch)

    # demo profile：无需 LLM 即可恢复
    demo_job = _submit_job(
        workbench,
        {"profile": "demo", "type": "resume", "run_id": "RUN-DEMO-RUNNING"},
    )
    assert demo_job["type"] == "resume"
    assert demo_job["profile"] == "demo"
    assert demo_job["status"] == "completed"
    assert demo_job["title"] == "恢复运行 · RUN-DEMO-RUNNING"
    assert demo_job["result"] == {
        "run_id": "RUN-DEMO-RUNNING",
        "version_id": None,
        "report_ids": [],
    }
    demo_state = workbench.jobs("demo")
    assert demo_state["active_job"] is None
    assert [item["id"] for item in demo_state["jobs"]] == [demo_job["id"]]
    assert demo_state["jobs"][0]["result"] == demo_job["result"]
    assert workbench.jobs("main")["jobs"] == []

    # main profile：配置 LLM 后允许
    _configure_llm(monkeypatch)
    assert workbench.llm_status()["configured"] is True
    main_job = _submit_job(
        workbench,
        {"profile": "main", "type": "resume", "run_id": "RUN-MAIN-BLOCKED"},
    )
    assert main_job["type"] == "resume"
    assert main_job["profile"] == "main"
    assert main_job["status"] == "completed"
    assert main_job["title"] == "恢复运行 · RUN-MAIN-BLOCKED"
    assert main_job["result"] == {
        "run_id": "RUN-MAIN-BLOCKED",
        "version_id": None,
        "report_ids": [],
    }
    main_state = workbench.jobs("main")
    assert main_state["active_job"] is None
    assert [item["id"] for item in main_state["jobs"]] == [main_job["id"]]

    assert calls[0]["params"]["_run_id"] == "RUN-DEMO-RUNNING"
    assert calls[1]["params"]["_run_id"] == "RUN-MAIN-BLOCKED"
    assert [call["title"] for call in calls] == [
        "恢复运行 · RUN-DEMO-RUNNING",
        "恢复运行 · RUN-MAIN-BLOCKED",
    ]


def test_resume_demo_execution_calls_resume_research(
    monkeypatch: pytest.MonkeyPatch,
    workbench: Workbench,
) -> None:
    """不替换 _execute_job，验证 demo 恢复分支确实调用 engine.resume_research。"""

    engines: list[Any] = []

    class FakeEngine:
        def __init__(self, store: SQLiteStore, work_dir: Path) -> None:
            self.store = store
            self.work_dir = work_dir
            self.report_dir: Path | None = None
            self.resumed_run_ids: list[str] = []

        def resume_research(self, run_id: str) -> ResearchRun:
            self.resumed_run_ids.append(run_id)
            run = self.store.get_run(run_id)
            return run.model_copy(
                update={
                    "status": "completed",
                    "current_stage": "short_report",
                    "version_id": "VER-DEMO-RESUMED",
                }
            )

    def fake_build_demo_engine(store: SQLiteStore, work_dir: Path) -> FakeEngine:
        engine = FakeEngine(store, work_dir)
        engines.append(engine)
        return engine

    # 兼容函数内延迟导入与模块顶层导入两种实现方式。
    monkeypatch.setattr(demo_module, "build_demo_engine", fake_build_demo_engine)
    monkeypatch.setattr(
        web_module, "build_demo_engine", fake_build_demo_engine, raising=False
    )

    job = _submit_job(
        workbench,
        {"profile": "demo", "type": "resume", "run_id": "RUN-DEMO-RUNNING"},
    )
    assert job["status"] == "completed", job
    assert job["result"] == {
        "run_id": "RUN-DEMO-RUNNING",
        "version_id": "VER-DEMO-RESUMED",
        "report_ids": [],
    }
    assert engines, "应通过 build_demo_engine 构建演示引擎"
    engine = engines[0]
    assert engine.resumed_run_ids == ["RUN-DEMO-RUNNING"]
    assert engine.report_dir == workbench.profiles["demo"].work_dir / "reports"
    assert any("运行恢复完成" in entry["message"] for entry in job["logs"])


# ---------------------------------------------------------------------------
# POST /api/jobs：sync 校验、无需 LLM 与真实执行分支
# ---------------------------------------------------------------------------


def test_sync_validation_and_real_profile_does_not_require_llm(
    monkeypatch: pytest.MonkeyPatch,
    workbench: Workbench,
) -> None:
    calls = _install_stub_executor(monkeypatch)
    assert workbench.llm_status()["configured"] is False

    # demo profile 不允许数据预取
    with pytest.raises(ApiError) as excinfo:
        workbench.submit_job(
            {
                "profile": "demo",
                "type": "sync",
                "fund_code": "000001",
                "as_of": "2026-12-18",
            }
        )
    assert excinfo.value.status == 400
    assert excinfo.value.message == "数据预取只能在研究库中执行"

    # 字段校验
    bad_payloads = [
        (
            {"profile": "main", "type": "sync", "as_of": "2026-12-18"},
            "基金代码必须是 6 位数字",
        ),
        (
            {"profile": "main", "type": "sync", "fund_code": "12345", "as_of": "2026-12-18"},
            "基金代码必须是 6 位数字",
        ),
        (
            {"profile": "main", "type": "sync", "fund_code": "ABCDEF", "as_of": "2026-12-18"},
            "基金代码必须是 6 位数字",
        ),
        (
            {"profile": "main", "type": "sync", "fund_code": "000001", "as_of": "2026/12/18"},
            "研究基准日必须使用 YYYY-MM-DD 格式",
        ),
        (
            {
                "profile": "main",
                "type": "sync",
                "fund_code": "000001",
                "as_of": "2026-12-18",
                "lookback_trading_days": 5,
            },
            "回看交易日数必须在 20–250 之间",
        ),
    ]
    for payload, message in bad_payloads:
        with pytest.raises(ApiError) as excinfo:
            workbench.submit_job(payload)
        assert excinfo.value.status == 400
        assert excinfo.value.message == message

    # research 任务仍然要求 LLM 配置，证明校验未被整体移除
    with pytest.raises(ApiError) as excinfo:
        workbench.submit_job(
            {"profile": "main", "type": "research", "fund_code": "000001", "as_of": "2026-12-18"}
        )
    assert excinfo.value.status == 400
    assert "真实引擎尚未配置" in excinfo.value.message
    assert workbench.jobs() == {"jobs": [], "active_job": None}

    # sync 不需要 LLM 配置
    assert workbench.llm_status()["configured"] is False
    job = _submit_job(
        workbench,
        {"profile": "main", "type": "sync", "fund_code": "000001", "as_of": "2026-12-18"},
    )
    assert job["status"] == "completed"
    assert job["type"] == "sync"
    assert job["profile"] == "main"
    assert job["title"] == "数据预取 · 000001"
    summary = job["result"]["summary"]
    assert SYNC_SUMMARY_KEYS <= set(summary)
    assert summary["task_mode"] == "fund_shadow"
    assert summary["as_of"] == "2026-12-18"
    request = calls[0]["params"]["_request"]
    assert request.target_fund_code == "000001"
    assert request.as_of == AS_OF


def test_sync_execution_builds_summary_without_writing_database(
    monkeypatch: pytest.MonkeyPatch,
    workbench: Workbench,
) -> None:
    """不替换 _execute_job，用假数据源验证 sync 摘要字段与“不写研究库”契约。"""

    main_dir = workbench.profiles["main"].data_dir
    counts_before = _db_counts(main_dir)
    provider_calls: list[TaskRequest] = []
    snapshots: list[Snapshot] = []

    class FakeProvider:
        def __init__(self, **kwargs: Any) -> None:
            self.cache_dir = kwargs.get("cache_dir")
            self.kwargs = kwargs
            self.progress_callback = kwargs.get("progress_callback")

        def build_snapshot(self, request: TaskRequest) -> Snapshot:
            provider_calls.append(request)
            if self.progress_callback is not None:
                self.progress_callback("fake provider: 正在构建确定性快照")
            snapshot = DemoFixtureDataProvider().build_snapshot(request)
            snapshots.append(snapshot)
            return snapshot

    # _build_data_provider 内部按需从 fund_shadow.data 导入 AKShareDataProvider，
    # 替换该类即可确保任何调用路径都不会触网。
    monkeypatch.setattr(data_module, "AKShareDataProvider", FakeProvider)

    job = _submit_job(
        workbench,
        {"profile": "main", "type": "sync", "fund_code": "000001", "as_of": "2026-12-18"},
    )
    assert job["status"] == "completed", job
    assert job["type"] == "sync"
    assert job["profile"] == "main"
    assert job["title"] == "数据预取 · 000001"
    assert len(provider_calls) == 1
    assert len(snapshots) == 1
    request = provider_calls[0]
    assert request.target_fund_code == "000001"
    assert request.as_of == AS_OF

    snapshot = snapshots[0]
    summary = job["result"]["summary"]
    assert SYNC_SUMMARY_KEYS <= set(summary)
    assert summary["task_mode"] == "fund_shadow"
    assert summary["as_of"] == "2026-12-18"
    assert summary["holdings"] == len(snapshot.holdings)
    assert summary["symbols"] == len({bar.symbol for bar in snapshot.stock_prices})
    assert summary["price_bars"] == len(snapshot.stock_prices)
    assert summary["nav_points"] == len(snapshot.fund_nav)
    assert summary["coverage"] == pytest.approx(float(snapshot.quality.coverage))
    assert summary["source"] == snapshot.source
    assert summary["warnings"] == list(snapshot.quality.warnings)
    assert summary["holdings"] == 6
    assert summary["symbols"] == 6
    assert summary["price_bars"] > 0
    assert summary["nav_points"] > 0
    assert summary["coverage"] == pytest.approx(1.0)
    assert summary["source"] == "DETERMINISTIC_TEST_FIXTURE_NOT_AKSHARE"
    assert summary["warnings"] == []

    # 预取任务不写入研究数据库
    assert _db_counts(main_dir) == counts_before
    assert any("数据预取完成" in entry["message"] for entry in job["logs"])


def test_sync_ineligible_snapshot_fails_job_without_writing_database(
    monkeypatch: pytest.MonkeyPatch,
    workbench: Workbench,
) -> None:
    main_dir = workbench.profiles["main"].data_dir
    counts_before = _db_counts(main_dir)

    class IneligibleProvider:
        def __init__(self, **kwargs: Any) -> None:
            self.cache_dir = kwargs.get("cache_dir")

        def build_snapshot(self, request: TaskRequest) -> Snapshot:
            snapshot = DemoFixtureDataProvider().build_snapshot(request)
            quality = snapshot.quality.model_copy(
                update={
                    "eligible": False,
                    "coverage": 0.0,
                    "blockers": ["行情缺失"],
                    "warnings": ["测试提示"],
                }
            )
            return snapshot.model_copy(update={"quality": quality})

    monkeypatch.setattr(data_module, "AKShareDataProvider", IneligibleProvider)

    job = _submit_job(
        workbench,
        {"profile": "main", "type": "sync", "fund_code": "000001", "as_of": "2026-12-18"},
    )
    assert job["status"] == "failed"
    assert job["result"] is None
    assert job["error"] == "数据快照不可用：行情缺失"
    assert any("数据快照不可用" in entry["message"] for entry in job["logs"])
    assert _db_counts(main_dir) == counts_before


# ---------------------------------------------------------------------------
# 健康检查、秘密信息与既有只读接口
# ---------------------------------------------------------------------------


def test_health_reports_profiles_and_never_exposes_secret(
    monkeypatch: pytest.MonkeyPatch,
    workbench: Workbench,
) -> None:
    secret = _configure_llm(monkeypatch)

    health = workbench.health()
    assert health["ok"] is True
    assert health["version"]
    assert set(health["profiles"]) == {"main", "demo"}
    assert health["profiles"]["main"]["engine"] == "real"
    assert health["profiles"]["main"]["exists"] is True
    assert health["profiles"]["main"]["available"] is True
    assert health["profiles"]["demo"]["engine"] == "demo"
    assert health["profiles"]["demo"]["exists"] is True
    assert health["profiles"]["demo"]["available"] is True

    llm = health["llm"]
    assert llm["configured"] is True
    assert llm["model"] == "test-model"
    assert llm["base_url"] == "https://llm.invalid/v1"
    assert "api_key" not in llm
    dumped = json.dumps(health, ensure_ascii=False)
    assert secret not in dumped

    # 缺少任一 LLM_* 配置时：main 不可用、demo 仍可用，且不泄露密钥
    monkeypatch.delenv("LLM_API_KEY")
    status = workbench.llm_status()
    assert status["configured"] is False
    assert "LLM_API_KEY" in status["missing"]
    health_without = workbench.health()
    assert health_without["profiles"]["main"]["available"] is False
    assert health_without["profiles"]["demo"]["available"] is True
    assert health_without["llm"]["configured"] is False
    assert "api_key" not in health_without["llm"]
    assert secret not in json.dumps(health_without, ensure_ascii=False)


def test_read_only_endpoints_do_not_mutate_database_or_jobs(
    monkeypatch: pytest.MonkeyPatch,
    workbench: Workbench,
) -> None:
    _configure_llm(monkeypatch)
    main_counts = _db_counts(workbench.profiles["main"].data_dir)
    demo_counts = _db_counts(workbench.profiles["demo"].data_dir)

    overview = workbench.overview("main")
    assert overview["profile"] == "main"
    assert overview["counts"]["runs"] == 2
    assert overview["counts"]["completed_runs"] == 1
    assert overview["counts"]["blocked_runs"] == 1
    assert overview["counts"]["versions"] == 1
    assert overview["counts"]["reports"] == 1
    assert overview["counts"]["audits"] == 1
    assert overview["counts"]["monitors"] == 1

    runs = workbench.runs("main")
    assert {item["id"] for item in runs["runs"]} == {
        "RUN-MAIN-DONE",
        "RUN-MAIN-BLOCKED",
    }
    versions = workbench.versions("main")
    assert [item["id"] for item in versions["versions"]] == ["VER-MAIN-DONE"]
    reports = workbench.reports("main")
    assert [item["id"] for item in reports["reports"]] == ["RPT-MAIN-1"]
    monitors = workbench.monitors(profile_key="main")
    assert [item["metrics"]["monitor_id"] for item in monitors["monitors"]] == [
        "MON-MAIN-1"
    ]
    audits = workbench.audits(profile_key="main")
    assert [item["id"] for item in audits["audits"]] == ["AUD-MAIN-1"]

    run_detail = workbench.run_detail("RUN-MAIN-DONE", "main")
    assert run_detail["run"]["id"] == "RUN-MAIN-DONE"
    assert run_detail["run"]["report_ids"] == ["RPT-MAIN-1"]
    assert run_detail["version"]["id"] == "VER-MAIN-DONE"
    report_detail = workbench.report_detail("RPT-MAIN-1", "main")
    assert report_detail["markdown"] == REPORT_MARKDOWN
    version_detail = workbench.version_detail("VER-MAIN-DONE", "main")
    assert version_detail["id"] == "VER-MAIN-DONE"

    # GET /api/jobs 与 health 是只读的
    assert workbench.jobs() == {"jobs": [], "active_job": None}
    assert workbench.jobs("main") == {"jobs": [], "active_job": None}
    with pytest.raises(ApiError) as excinfo:
        workbench.jobs("ghost")
    assert excinfo.value.status == 400
    assert "未知数据源: ghost" in excinfo.value.message
    assert workbench.health()["ok"] is True
    assert workbench.jobs() == {"jobs": [], "active_job": None}

    assert _db_counts(workbench.profiles["main"].data_dir) == main_counts
    assert _db_counts(workbench.profiles["demo"].data_dir) == demo_counts


# ---------------------------------------------------------------------------
# HTTP 层：只读接口、静态资源、路径穿越与 202 异步提交
# ---------------------------------------------------------------------------


def test_http_read_endpoints_and_static_assets(
    workbench: Workbench,
    live_server: str,
) -> None:
    base = live_server

    status, headers, body = _http_get(base + "/api/health")
    assert status == 200
    assert headers["content-type"] == "application/json; charset=utf-8"
    health = json.loads(body)
    assert health["ok"] is True
    assert health["profiles"]["demo"]["available"] is True
    assert health["profiles"]["main"]["available"] is False

    status, headers, body = _http_get(base + "/api/jobs")
    assert status == 200
    assert headers["content-type"] == "application/json; charset=utf-8"
    assert json.loads(body) == {"jobs": [], "active_job": None}

    for path in (
        "/api/overview?profile=main",
        "/api/runs?profile=main",
        "/api/versions?profile=main",
        "/api/reports?profile=main",
        "/api/monitors?profile=main",
        "/api/audits?profile=main",
    ):
        status, headers, body = _http_get(base + path)
        assert status == 200, path
        assert headers["content-type"] == "application/json; charset=utf-8"
        assert isinstance(json.loads(body), dict)

    # 非法 profile / 未知 API
    status, headers, body = _http_get(base + "/api/jobs?profile=ghost")
    assert status == 400
    assert headers["content-type"] == "application/json; charset=utf-8"
    assert json.loads(body) == {"error": "未知数据源: ghost"}
    status, _headers, body = _http_get(base + "/api/does-not-exist")
    assert status == 404
    assert json.loads(body) == {"error": "接口不存在"}

    # 静态首页与安全响应头
    status, headers, body = _http_get(base + "/")
    assert status == 200
    assert headers["content-type"] == "text/html; charset=utf-8"
    html = body.decode("utf-8")
    assert "影子研究台" in html
    # 使用相对资源路径，避免被挂到子路径时丢失样式与脚本
    assert 'href="./css/styles.css"' in html
    assert 'src="./js/boot-guard.js"' in html
    assert 'src="./js/app.js"' in html
    assert "default-src 'self'" in headers.get("content-security-policy", "")
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("x-frame-options") == "DENY"

    # 静态资源 Content-Type
    for path, expected in (
        ("/css/styles.css", "text/css; charset=utf-8"),
        ("/js/api.js", "text/javascript; charset=utf-8"),
        ("/js/boot-guard.js", "text/javascript; charset=utf-8"),
        ("/favicon.svg", "image/svg+xml; charset=utf-8"),
    ):
        status, headers, body = _http_get(base + path)
        assert status == 200, path
        assert headers["content-type"] == expected, path
        assert body

    # 报告详情与 Markdown 附件下载
    status, headers, body = _http_get(base + "/api/reports/RPT-MAIN-1?profile=main")
    assert status == 200
    assert json.loads(body)["markdown"] == REPORT_MARKDOWN
    status, headers, body = _http_get(
        base + "/api/reports/RPT-MAIN-1/download?profile=main"
    )
    assert status == 200
    assert headers["content-type"] == "text/markdown; charset=utf-8"
    assert "attachment" in headers.get("content-disposition", "")
    assert body.decode("utf-8") == REPORT_MARKDOWN

    # 缺失的静态资源
    status, headers, body = _http_get(base + "/js/does-not-exist.js")
    assert status == 404
    assert headers["content-type"] == "application/json; charset=utf-8"


def test_http_static_path_traversal_is_rejected(
    workbench: Workbench,
    live_server: str,
) -> None:
    base = live_server
    readme_bytes = (REPO_ROOT / "README.md").read_bytes()

    for path in (
        "/../README.md",
        "/%2e%2e/README.md",
        "/..%2fREADME.md",
        "/%2e%2e%2fREADME.md",
        "/..%5cREADME.md",
        "/..",
    ):
        status, headers, body = _http_get(base + path)
        assert status in {403, 404}, (path, status, body[:120])
        assert headers["content-type"] == "application/json; charset=utf-8"
        assert body != readme_bytes
        payload = json.loads(body)
        assert "error" in payload
        assert "README" not in payload["error"]

    # 静态目录内不存在 README.md，直接访问应为 404
    status, _headers, _body = _http_get(base + "/README.md")
    assert status == 404


def test_http_job_submission_returns_202_and_polls_until_complete(
    monkeypatch: pytest.MonkeyPatch,
    workbench: Workbench,
    live_server: str,
) -> None:
    base = live_server
    calls = _install_stub_executor(monkeypatch)

    # POST /api/jobs 提交 sync 任务：202 + {"job": snapshot}
    status, headers, body = _http_post_json(
        base + "/api/jobs",
        {"profile": "main", "type": "sync", "fund_code": "000001", "as_of": "2026-12-18"},
    )
    assert status == 202
    assert headers["content-type"] == "application/json; charset=utf-8"
    submitted = json.loads(body)["job"]
    assert JOB_SNAPSHOT_KEYS <= set(submitted)
    assert submitted["type"] == "sync"
    assert submitted["profile"] == "main"
    assert submitted["title"] == "数据预取 · 000001"
    assert submitted["status"] in {"queued", "running", "completed"}

    # 轮询 /api/jobs/{id} 等待完成
    finished = _http_wait_job(base, submitted["id"])
    assert finished["status"] == "completed"
    assert finished["result"]["summary"]["as_of"] == "2026-12-18"
    assert SYNC_SUMMARY_KEYS <= set(finished["result"]["summary"])

    # 列表包含关系与 profile 过滤
    status, _headers, body = _http_get(base + "/api/jobs?profile=main")
    assert status == 200
    listing = json.loads(body)
    assert listing["active_job"] is None
    assert [item["id"] for item in listing["jobs"]] == [submitted["id"]]
    status, _headers, body = _http_get(base + "/api/jobs?profile=demo")
    assert json.loads(body) == {"jobs": [], "active_job": None}
    status, _headers, body = _http_get(base + "/api/jobs")
    assert [item["id"] for item in json.loads(body)["jobs"]] == [submitted["id"]]

    # HTTP 层校验错误与状态码
    status, _headers, body = _http_post_json(
        base + "/api/jobs",
        {"profile": "demo", "type": "resume", "run_id": "RUN-DEMO-DONE"},
    )
    assert status == 400
    assert json.loads(body) == {"error": "该运行已完成，无需恢复"}

    status, _headers, body = _http_post_json(
        base + "/api/jobs",
        {"profile": "demo", "type": "sync", "fund_code": "000001", "as_of": "2026-12-18"},
    )
    assert status == 400
    assert json.loads(body) == {"error": "数据预取只能在研究库中执行"}

    status, _headers, body = _http_post_json(
        base + "/api/jobs", {"profile": "demo", "type": "unknown"}
    )
    assert status == 400
    assert json.loads(body) == {"error": "不支持的任务类型"}

    status, _headers, body = _http_post_json(base + "/api/other", {})
    assert status == 404
    assert json.loads(body) == {"error": "接口不存在"}

    status, _headers, body = _http_get(base + "/api/jobs/JOB-NOT-EXIST")
    assert status == 404
    assert "任务不存在" in json.loads(body)["error"]

    # 失败的提交没有创建新任务，stub 只执行了一次
    assert len(calls) == 1
    status, _headers, body = _http_get(base + "/api/jobs")
    assert len(json.loads(body)["jobs"]) == 1


def test_http_jobs_empty_profile_query_is_normalized_to_main(
    monkeypatch: pytest.MonkeyPatch,
    workbench: Workbench,
    live_server: str,
) -> None:
    """空 profile 查询与 /api/runs?profile= 一致按 main 处理；省略 profile 才返回全部。"""

    base = live_server
    _install_stub_executor(monkeypatch)
    main_job = _submit_job(
        workbench,
        {"profile": "main", "type": "sync", "fund_code": "000001", "as_of": "2026-12-18"},
    )
    demo_job = _submit_job(
        workbench,
        {
            "profile": "demo",
            "type": "demo_smoke",
            "fund_code": "000001",
            "as_of": "2026-12-18",
        },
    )

    # 省略 profile：返回全部任务，最新在前
    status, _headers, body = _http_get(base + "/api/jobs")
    assert status == 200
    all_payload = json.loads(body)
    assert all_payload["active_job"] is None
    assert [item["id"] for item in all_payload["jobs"]] == [
        demo_job["id"],
        main_job["id"],
    ]

    # ?profile= 空值：与 ?profile=main 相同，只返回 main 任务
    for path in ("/api/jobs?profile=", "/api/jobs?profile=main"):
        status, _headers, body = _http_get(base + path)
        assert status == 200, path
        payload = json.loads(body)
        assert payload["active_job"] is None
        assert [item["id"] for item in payload["jobs"]] == [main_job["id"]], path

    # ?profile=demo：只返回 demo 任务
    status, _headers, body = _http_get(base + "/api/jobs?profile=demo")
    assert status == 200
    demo_payload = json.loads(body)
    assert demo_payload["active_job"] is None
    assert [item["id"] for item in demo_payload["jobs"]] == [demo_job["id"]]
