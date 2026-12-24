from __future__ import annotations

import csv
import json
import mimetypes
import os
import re
import sqlite3
import sys
import threading
import traceback
import uuid
import webbrowser
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, unquote, urlparse

from dotenv import dotenv_values, load_dotenv

from fund_shadow import __version__
from fund_shadow.schemas import (
    DailyMonitorMetrics,
    PortfolioVersion,
    ReportArtifact,
    ResearchRun,
    RunAuditLog,
    TaskRequest,
)
from fund_shadow.storage import SQLiteStore


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_STATIC_DIR = PROJECT_ROOT / "web"
PROMPT_ROOT = PROJECT_ROOT / "prompts" / "mvp"

JSON_LIMIT = 1_000_000
STATIC_EXTENSIONS = {
    ".html",
    ".css",
    ".js",
    ".svg",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".ico",
    ".json",
    ".woff2",
}
ASSET_EXTENSIONS = {".svg", ".csv", ".png", ".jpg", ".jpeg", ".webp", ".pdf"}
BENCHMARK_OPTIONS: tuple[dict[str, str], ...] = (
    {"code": "000300", "name": "沪深300"},
    {"code": "000905", "name": "中证500"},
    {"code": "000852", "name": "中证1000"},
    {"code": "932000", "name": "中证2000"},
    {"code": "399006", "name": "创业板指数"},
)
BENCHMARK_NAME_BY_CODE = {item["code"]: item["name"] for item in BENCHMARK_OPTIONS}
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".md": "text/markdown; charset=utf-8",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}

STATUS_LABELS = {
    "created": "已创建",
    "running": "运行中",
    "completed": "已完成",
    "blocked": "已阻断",
    "failed": "失败",
    "cancelled": "已终止",
    "ok": "完成",
    "retrying": "修复重试",
}
OWNER_LABELS = {
    "portfolio_researcher_1": "组合研究员 1",
    "portfolio_researcher_2": "组合研究员 2",
    "portfolio_researcher_3": "组合研究员 3",
    "quant_research_researcher": "量化研究研究员",
    "risk_researcher": "风控研究员",
    "research_director": "研究总监",
    "data_researcher": "数据研究员",
    "report_editor": "报告编辑员",
}
AGENT_LABELS = {
    "research_director": "研究总监",
    "data_researcher": "数据研究员",
    "portfolio_researcher_1": "组合研究员 1",
    "portfolio_researcher_2": "组合研究员 2",
    "portfolio_researcher_3": "组合研究员 3",
    "quant_research_researcher": "量化研究研究员",
    "risk_researcher": "风控研究员",
    "report_editor": "报告编辑员",
}
STAGE_LABELS = {
    "intake": "需求校验与解析",
    "data_snapshot": "数据快照",
    "snapshot": "数据快照",
    "data_request": "补充数据请求",
    "anchor_check": "锚定组合检查",
    "simulation_2": "研究员 2 权重优化",
    "simulation_3": "研究员 3 行业贴合",
    "discussion": "研究员排序与投票",
    "pre_selection": "选前风控审查",
    "ledger_freeze": "冻结虚拟账本",
    "full_report": "完整研究报告",
    "short_report": "简短研究报告",
    "advice_report": "策略建议报告",
    "stock_selection": "选股条件构建",
    "factor_research": "因子挖掘",
    "daily_refresh": "日频数据刷新",
    "monitor_review": "监测复核",
    "daily_brief": "日频简报",
}


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        self.status = status
        self.message = message
        super().__init__(message)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _secret_safe(message: str) -> str:
    safe = str(message or "")
    secret = os.environ.get("LLM_API_KEY", "")
    if secret:
        safe = safe.replace(secret, "******")
    return re.sub(
        r"(?i)(api[_-]?key\s*[:=]\s*)([^\s,;}\]]+)",
        r"\1******",
        safe,
    )


def _as_iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _model_dump(model: Any) -> Any:
    if model is None:
        return None
    if hasattr(model, "model_dump"):
        return model.model_dump(mode="json")
    return model


def _parse_date(value: Any, label: str) -> date:
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise ApiError(400, f"{label}必须使用 YYYY-MM-DD 格式") from None


def _as_int(value: Any, label: str, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ApiError(400, f"{label}必须是整数") from None
    if number < low or number > high:
        raise ApiError(400, f"{label}必须在 {low}–{high} 之间")
    return number


def _as_float(value: Any, label: str, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ApiError(400, f"{label}必须是数字") from None
    if number < low or number > high:
        raise ApiError(400, f"{label}必须在 {low}–{high} 之间")
    return number


def _as_optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _snippet(markdown: str, limit: int = 150) -> str:
    text = markdown or ""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[#>*`_|]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def _run_title(request: TaskRequest) -> str:
    if request.task_mode == "fund_shadow":
        return f"基金影子研究 · {request.target_fund_code or '未指定基金'}"
    if request.reference_fund_code:
        return f"自主策略研究 · 参考基金 {request.reference_fund_code}"
    if request.user_request_text:
        short = re.sub(r"\s+", " ", request.user_request_text).strip()
        return f"自主策略研究 · {short[:24]}{'…' if len(short) > 24 else ''}"
    if request.universe:
        return f"自主策略研究 · {len(request.universe)} 只股票池"
    return "自主策略研究"


def _run_subtitle(request: TaskRequest) -> str:
    if request.task_mode == "fund_shadow":
        return f"基准日 {request.as_of.isoformat()} · 回看 {request.lookback_trading_days} 个交易日"
    if request.reference_fund_code:
        return f"参考基金路径 · 基准日 {request.as_of.isoformat()}"
    if request.user_request_text:
        return "自然语言需求 · 量化因子路径"
    return "结构化条件 · 量化因子路径"


def _run_summary(run: ResearchRun, reports: list[ReportArtifact] | None = None) -> dict[str, Any]:
    request = run.request
    ordered_reports = sorted(reports or [], key=lambda item: item.created_at, reverse=True)
    return {
        "id": run.run_id,
        "status": run.status,
        "status_label": STATUS_LABELS.get(run.status, run.status),
        "stage": run.current_stage,
        "stage_label": STAGE_LABELS.get(run.current_stage, run.current_stage),
        "task_mode": request.task_mode,
        "title": _run_title(request),
        "subtitle": _run_subtitle(request),
        "as_of": _as_iso(request.as_of),
        "created_at": _as_iso(run.created_at),
        "updated_at": _as_iso(run.updated_at),
        "version_id": run.version_id,
        "selected_candidate_id": run.selected_candidate_id,
        "fund_code": request.target_fund_code,
        "fund_name": request.target_fund_name,
        "reference_fund_code": request.reference_fund_code,
        "user_request_text": request.user_request_text,
        "initial_capital": request.initial_capital,
        "lookback_trading_days": request.lookback_trading_days,
        "error": _secret_safe(run.error) if run.error else None,
        "report_count": len(ordered_reports),
        "report_ids": [item.report_id for item in ordered_reports],
        "latest_report_id": ordered_reports[0].report_id if ordered_reports else None,
    }


def _report_summary(report: ReportArtifact, run: ResearchRun | None = None) -> dict[str, Any]:
    return {
        "id": report.report_id,
        "run_id": report.run_id,
        "type": report.report_type,
        "title": report.title,
        "created_at": _as_iso(report.created_at),
        "snippet": _snippet(report.markdown),
        "attachment_count": len(report.attachments or []),
        "task_mode": run.request.task_mode if run else None,
        "run_title": _run_title(run.request) if run else None,
        "filename": Path(report.path).name,
    }


def _version_summary(version: PortfolioVersion, run: ResearchRun | None = None) -> dict[str, Any]:
    top = sorted(version.stock_weights.items(), key=lambda item: item[1], reverse=True)[:4]
    return {
        "id": version.version_id,
        "run_id": version.run_id,
        "title": _run_title(run.request) if run else "冻结组合",
        "candidate_id": version.candidate_id,
        "as_of": _as_iso(version.as_of),
        "frozen_at": _as_iso(version.frozen_at),
        "status": version.status,
        "cash_weight": version.cash_weight,
        "stock_count": len(version.stock_weights),
        "proxy_count": len(version.proxy_weights),
        "top_holdings": [
            {"symbol": symbol, "weight": weight} for symbol, weight in top
        ],
        "metrics": _model_dump(version.metrics) or {},
        "monitor_start": _as_iso(version.monitor_start),
        "lookback_days": version.metrics.lookback_days,
        "residual_threshold": version.residual_threshold,
        "cumulative_threshold": version.cumulative_threshold,
    }


def _audit_summary(audit: RunAuditLog) -> dict[str, Any]:
    return {
        "id": audit.audit_id,
        "run_id": audit.run_id,
        "agent": audit.agent,
        "agent_label": AGENT_LABELS.get(audit.agent, audit.agent),
        "stage": audit.stage,
        "stage_label": STAGE_LABELS.get(audit.stage, audit.stage),
        "attempt": audit.attempt,
        "repair_count": audit.repair_count,
        "status": audit.status,
        "status_label": STATUS_LABELS.get(audit.status, audit.status),
        "started_at": _as_iso(audit.started_at),
        "finished_at": _as_iso(audit.finished_at),
        "validation_error_count": len(audit.validation_errors),
        "validation_errors": list(audit.validation_errors),
    }


@dataclass(frozen=True)
class Profile:
    key: str
    label: str
    data_dir: Path
    engine: str
    description: str

    @property
    def db_path(self) -> Path:
        return self.data_dir / "fund_shadow.db"

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"


class JobCancelledError(RuntimeError):
    """用户主动请求提前终止后台任务。"""


class _CancellableLLMProxy:
    """在每次 LLM 调用前后检查任务是否已请求终止，保证安全协作中断。"""

    def __init__(self, inner: Any, job: "Job") -> None:
        self._inner = inner
        self._job = job

    def complete_json(self, *args: Any, **kwargs: Any) -> Any:
        self._job.check_cancelled()
        result = self._inner.complete_json(*args, **kwargs)
        self._job.check_cancelled()
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _JobStore(SQLiteStore):
    """把运行时产生的新运行与事件镜像到任务日志，并在阶段边界检查终止信号。"""

    def __init__(self, database_path: str | Path, job: "Job") -> None:
        self._job = job
        super().__init__(database_path)

    def create_run(self, run: ResearchRun) -> ResearchRun:
        self._job.check_cancelled()
        saved = super().create_run(run)
        self._job.attach_run(run.run_id)
        self._job.log(f"已创建运行 {run.run_id}")
        return saved

    def save_run(self, run: ResearchRun) -> ResearchRun:
        self._job.check_cancelled()
        return super().save_run(run)

    def append_event(self, event: Any) -> Any:
        self._job.check_cancelled()
        saved = super().append_event(event)
        self._job.observe_event(event.stage, event.status)
        return saved

    def save_snapshot(self, run_id: str, snapshot: Any) -> Any:
        self._job.check_cancelled()
        return super().save_snapshot(run_id, snapshot)

    def save_candidate(self, run_id: str, candidate: Any) -> Any:
        self._job.check_cancelled()
        return super().save_candidate(run_id, candidate)

    def save_audit(self, audit: RunAuditLog) -> RunAuditLog:
        self._job.check_cancelled()
        return super().save_audit(audit)

    def save_risk_review(self, review: Any) -> Any:
        self._job.check_cancelled()
        return super().save_risk_review(review)

    def save_version(self, version: PortfolioVersion) -> PortfolioVersion:
        self._job.check_cancelled()
        return super().save_version(version)

    def save_report(self, report: ReportArtifact) -> ReportArtifact:
        self._job.check_cancelled()
        return super().save_report(report)


class Job:
    def __init__(self, job_type: str, profile: str, title: str, params: dict[str, Any]) -> None:
        self.id = f"JOB-{uuid.uuid4().hex[:10].upper()}"
        self.type = job_type
        self.profile = profile
        self.title = title
        self.params = params
        self.status = "queued"
        self.stage = "queued"
        self.run_id: str | None = None
        self.result: dict[str, Any] | None = None
        self.error: str | None = None
        self.logs: list[dict[str, str]] = []
        self.created_at = _now_iso()
        self.started_at: str | None = None
        self.finished_at: str | None = None
        self.cancel_requested = False
        self.cancel_event = threading.Event()
        self._lock = threading.RLock()

    def log(self, message: str, level: str = "info") -> None:
        text = _secret_safe(message).strip()
        if not text:
            return
        with self._lock:
            self.logs.append({"time": _now_iso(), "level": level, "message": text})
            if len(self.logs) > 500:
                self.logs = self.logs[-500:]

    def attach_run(self, run_id: str) -> None:
        with self._lock:
            self.run_id = run_id

    def observe_event(self, stage: str, status: str) -> None:
        with self._lock:
            self.stage = stage
        if status in {"failed", "blocked"}:
            self.log(f"阶段 {STAGE_LABELS.get(stage, stage)} 返回 {STATUS_LABELS.get(status, status)}", "error")

    def request_cancel(self) -> bool:
        with self._lock:
            if self.status not in {"queued", "running"}:
                return False
            already = self.cancel_requested
            self.cancel_requested = True
            self.cancel_event.set()
        if not already:
            self.log("收到用户终止请求，正在等待当前步骤安全停止…", "warning")
        return True

    def check_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise JobCancelledError("任务已被用户提前终止")

    def mark_running(self) -> None:
        with self._lock:
            self.status = "running"
            self.started_at = _now_iso()

    def finish(self, result: dict[str, Any]) -> None:
        with self._lock:
            self.result = result
            self.status = "completed"
            self.finished_at = _now_iso()

    def mark_cancelled(self, message: str = "任务已被用户提前终止") -> None:
        with self._lock:
            self.error = _secret_safe(message) or "任务已被用户提前终止"
            self.status = "cancelled"
            self.finished_at = _now_iso()
            self.log(self.error, "warning")

    def fail(self, message: str) -> None:
        with self._lock:
            self.error = _secret_safe(message) or "任务执行失败"
            self.status = "failed"
            self.finished_at = _now_iso()
            self.log(self.error, "error")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "id": self.id,
                "type": self.type,
                "profile": self.profile,
                "title": self.title,
                "status": self.status,
                "stage": self.stage,
                "stage_label": STAGE_LABELS.get(self.stage, self.stage),
                "run_id": self.run_id,
                "result": self.result,
                "error": self.error,
                "logs": list(self.logs),
                "created_at": self.created_at,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "cancel_requested": self.cancel_requested,
            }


class Workbench:
    """本地 Web 工作台的业务边界：只读查询与后台工作流任务。"""

    def __init__(
        self,
        *,
        data_dir: str | Path | None = None,
        demo_data_dir: str | Path | None = None,
        static_dir: str | Path | None = None,
    ) -> None:
        main_dir = Path(
            data_dir
            or os.environ.get("FUND_SHADOW_DATA_DIR")
            or "./var"
        ).expanduser()
        if not main_dir.is_absolute():
            main_dir = (Path.cwd() / main_dir).resolve()
        demo_dir = Path(
            demo_data_dir
            or os.environ.get("FUND_SHADOW_WEB_DEMO_DIR")
            or "./var/smoke"
        ).expanduser()
        if not demo_dir.is_absolute():
            demo_dir = (Path.cwd() / demo_dir).resolve()
        static = Path(static_dir or DEFAULT_STATIC_DIR).expanduser().resolve()
        self.profiles = {
            "main": Profile(
                key="main",
                label="研究库",
                data_dir=main_dir,
                engine="real",
                description="读取 ./var 中的真实研究与监测记录，并调用真实 LLM / AKShare 引擎。",
            ),
            "demo": Profile(
                key="demo",
                label="离线演示库",
                data_dir=demo_dir,
                engine="demo",
                description="使用确定性教学 fixture 的独立数据库，不访问网络、不写入研究库。",
            ),
        }
        self.static_dir = static
        self._jobs: dict[str, Job] = {}
        self._active_job_id: str | None = None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ profiles
    def profile(self, key: str | None) -> Profile:
        selected = (key or "main").strip()
        profile = self.profiles.get(selected)
        if profile is None:
            raise ApiError(400, f"未知数据源: {selected}")
        return profile

    def _open_read_store(self, profile: Profile) -> SQLiteStore | None:
        if not profile.db_path.exists():
            return None
        return SQLiteStore(profile.db_path)

    def _raw_counts(self, profile: Profile) -> dict[str, int]:
        counts = {
            "runs": 0,
            "completed_runs": 0,
            "blocked_runs": 0,
            "failed_runs": 0,
            "running_runs": 0,
            "versions": 0,
            "reports": 0,
            "audits": 0,
            "monitors": 0,
        }
        if not profile.db_path.exists():
            return counts
        connection = sqlite3.connect(str(profile.db_path))
        try:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "runs" in tables:
                for status, amount in connection.execute(
                    "SELECT status, COUNT(*) FROM runs GROUP BY status"
                ):
                    counts["runs"] += int(amount)
                    if status == "completed":
                        counts["completed_runs"] = int(amount)
                    elif status == "blocked":
                        counts["blocked_runs"] = int(amount)
                    elif status == "failed":
                        counts["failed_runs"] = int(amount)
                    elif status in {"created", "running"}:
                        counts["running_runs"] += int(amount)
            for key, table in (
                ("versions", "portfolio_versions"),
                ("reports", "reports"),
                ("audits", "audit_logs"),
                ("monitors", "monitor_runs"),
            ):
                if table in tables:
                    counts[key] = int(
                        connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    )
        finally:
            connection.close()
        return counts

    # ------------------------------------------------------------------ config
    def llm_status(self) -> dict[str, Any]:
        file_values = {
            key: value
            for key, value in dotenv_values(PROJECT_ROOT / ".env").items()
            if value is not None
        }
        values: dict[str, Any] = {**file_values, **os.environ}
        missing = [
            key
            for key in ("LLM_BASE_URL", "LLM_MODEL", "LLM_API_KEY")
            if not str(values.get(key) or "").strip()
        ]
        try:
            from fund_shadow.llm import LLMConfig

            config = LLMConfig.from_env(values)
            return {
                "configured": True,
                "missing": [],
                "model": config.model,
                "base_url": config.base_url,
                "timeout_seconds": config.timeout_seconds,
                "network_retries": config.network_retries,
            }
        except Exception as exc:  # 配置缺失或格式错误都不应阻断查询页面
            return {
                "configured": False,
                "missing": missing,
                "model": _as_optional_text(values.get("LLM_MODEL")),
                "base_url": _as_optional_text(values.get("LLM_BASE_URL")),
                "reason": _secret_safe(str(exc)),
            }

    def _defaults(self) -> dict[str, Any]:
        def env_float(name: str, fallback: float) -> float:
            try:
                return float(os.environ.get(name, fallback))
            except (TypeError, ValueError):
                return fallback

        def env_int(name: str, fallback: int) -> int:
            try:
                return int(os.environ.get(name, fallback))
            except (TypeError, ValueError):
                return fallback

        return {
            "lookback_trading_days": 90,
            "max_stock_weight": 0.2,
            "initial_capital": 1_000_000.0,
            "anchor_daily_mse_threshold": env_float("ANCHOR_DAILY_MSE_THRESHOLD", 2e-5),
            "anchor_total_return_gap_threshold": env_float(
                "ANCHOR_TOTAL_RETURN_GAP_THRESHOLD", 0.02
            ),
            "simulation_daily_mse_threshold": env_float(
                "SIMULATION_DAILY_MSE_THRESHOLD", 8e-5
            ),
            "simulation_max_stock_weight": env_float("SIMULATION_MAX_STOCK_WEIGHT", 0.2),
            "default_universe_size": env_int("FUND_SHADOW_DEFAULT_UNIVERSE_SIZE", 50),
            "timezone": "Asia/Shanghai",
        }

    def health(self) -> dict[str, Any]:
        llm = self.llm_status()
        profiles = {}
        for key, profile in self.profiles.items():
            profiles[key] = {
                "key": key,
                "label": profile.label,
                "engine": profile.engine,
                "exists": profile.db_path.exists(),
                "available": True if profile.engine == "demo" else bool(llm["configured"]),
                "description": profile.description,
                "data_dir": str(profile.data_dir),
            }
        with self._lock:
            active = self._jobs.get(self._active_job_id) if self._active_job_id else None
            active_job = active.snapshot() if active else None
        return {
            "ok": True,
            "version": __version__,
            "generated_at": _now_iso(),
            "profiles": profiles,
            "llm": llm,
            "defaults": self._defaults(),
            "active_job": active_job,
            "disclaimer": (
                "本系统仅用于课程教学与研究，不连接真实券商，不构成投资建议；"
                "历史拟合结果不代表未来表现。"
            ),
        }

    # ------------------------------------------------------------------ reads
    def overview(self, profile_key: str | None = None) -> dict[str, Any]:
        profile = self.profile(profile_key)
        counts = self._raw_counts(profile)
        store = self._open_read_store(profile)
        if store is None:
            return {
                "profile": profile.key,
                "profile_label": profile.label,
                "counts": counts,
                "runs": [],
                "versions": [],
                "reports": [],
                "generated_at": _now_iso(),
            }
        try:
            runs = store.list_runs()
            run_summaries: list[dict[str, Any]] = []
            report_summaries: list[dict[str, Any]] = []
            for run in runs:
                reports = store.list_reports(run.run_id)
                run_summaries.append(_run_summary(run, reports))
                for report in reports:
                    report_summaries.append(_report_summary(report, run))
            version_summaries: list[dict[str, Any]] = []
            versions = sorted(
                store.list_versions(), key=lambda item: item.frozen_at, reverse=True
            )
            for version in versions:
                try:
                    linked_run = store.get_run(version.run_id)
                except KeyError:
                    linked_run = None
                version_summaries.append(_version_summary(version, linked_run))
            report_summaries.sort(
                key=lambda item: item.get("created_at") or "", reverse=True
            )
            return {
                "profile": profile.key,
                "profile_label": profile.label,
                "counts": counts,
                "runs": run_summaries[:5],
                "versions": version_summaries[:3],
                "reports": report_summaries[:4],
                "generated_at": _now_iso(),
            }
        finally:
            store.close()

    def runs(self, profile_key: str | None = None) -> dict[str, Any]:
        profile = self.profile(profile_key)
        store = self._open_read_store(profile)
        if store is None:
            return {"profile": profile.key, "runs": []}
        try:
            summaries = []
            for run in store.list_runs():
                summaries.append(_run_summary(run, store.list_reports(run.run_id)))
            return {"profile": profile.key, "runs": summaries}
        finally:
            store.close()

    def _snapshot_insights(
        self, store: SQLiteStore, snapshot_id: str | None
    ) -> dict[str, Any]:
        if not snapshot_id:
            return {"summary": None, "names": {}}
        try:
            connection = sqlite3.connect(str(store.database_path))
            try:
                row = connection.execute(
                    "SELECT data FROM snapshots WHERE snapshot_id=?", (snapshot_id,)
                ).fetchone()
            finally:
                connection.close()
            if row is None:
                return {"summary": None, "names": {}}
            data = json.loads(row[0])
            names: dict[str, str] = {}
            for holding in data.get("holdings") or []:
                if holding.get("symbol") and holding.get("name"):
                    names[str(holding["symbol"])] = str(holding["name"])
            for symbol, metadata in (data.get("stock_metadata") or {}).items():
                if isinstance(metadata, dict) and metadata.get("name"):
                    names.setdefault(str(symbol), str(metadata["name"]))
            quality = data.get("quality") or {}
            holdings = data.get("holdings") or []
            summary = {
                "snapshot_id": snapshot_id,
                "target_fund_name": data.get("target_fund_name"),
                "reference_fund_name": data.get("reference_fund_name"),
                "fund_type": data.get("fund_type"),
                "fund_benchmark": data.get("fund_benchmark"),
                "benchmark_index_name": data.get("benchmark_index_name"),
                "benchmark_index_code": data.get("benchmark_index_code"),
                "benchmark_index_reason": data.get("benchmark_index_reason"),
                "benchmark_index_is_default": bool(data.get("benchmark_index_is_default")),
                "source": data.get("source"),
                "coverage": quality.get("coverage"),
                "eligible": quality.get("eligible"),
                "warnings": list(quality.get("warnings") or []),
                "holding_count": len(holdings),
                "holdings_weight": sum(float(item.get("weight") or 0) for item in holdings),
                "lookback_window": data.get("lookback_window"),
                "complete_report_kind": data.get("complete_report_kind"),
            }
            return {"summary": summary, "names": names}
        except Exception:
            return {"summary": None, "names": {}}

    def run_detail(self, run_id: str, profile_key: str | None = None) -> dict[str, Any]:
        profile = self.profile(profile_key)
        store = self._open_read_store(profile)
        if store is None:
            raise ApiError(404, "研究运行不存在")
        try:
            try:
                run = store.get_run(run_id)
            except KeyError:
                raise ApiError(404, "研究运行不存在") from None
            reports = store.list_reports(run.run_id)
            report_summaries = sorted(
                (_report_summary(item, run) for item in reports),
                key=lambda item: item.get("created_at") or "",
                reverse=True,
            )
            version = None
            monitors: list[dict[str, Any]] = []
            if run.version_id:
                try:
                    version_obj = store.get_version(run.version_id)
                    version = _version_summary(version_obj, run)
                    monitors = [
                        _model_dump(item)
                        for item in store.list_monitor_runs(version_obj.version_id)
                    ]
                except KeyError:
                    version = None
            candidates = []
            for candidate in store.list_candidates(run.run_id):
                candidates.append(
                    {
                        "id": candidate.candidate_id,
                        "parent_candidate_id": candidate.parent_candidate_id,
                        "owner": candidate.owner,
                        "owner_label": OWNER_LABELS.get(candidate.owner, candidate.owner),
                        "task_mode": candidate.task_mode,
                        "cash_weight": candidate.cash_weight,
                        "stock_count": len(candidate.stock_weights),
                        "proxy_count": len(candidate.proxy_weights),
                        "metrics": _model_dump(candidate.metrics),
                        "rationale": candidate.rationale,
                        "assumptions": list(candidate.assumptions),
                        "key_risks": list(candidate.key_risks),
                        "confidence": candidate.confidence,
                        "constraints_check": candidate.constraints_check,
                        "top_holdings": [
                            {"symbol": symbol, "weight": weight}
                            for symbol, weight in sorted(
                                candidate.stock_weights.items(),
                                key=lambda item: item[1],
                                reverse=True,
                            )[:5]
                        ],
                    }
                )
            audits = sorted(
                (_audit_summary(item) for item in store.list_audits(run.run_id)),
                key=lambda item: item.get("started_at") or "",
            )
            insights = self._snapshot_insights(store, run.snapshot_id)
            events = [
                {
                    "stage": event.stage,
                    "stage_label": STAGE_LABELS.get(event.stage, event.stage),
                    "status": event.status,
                    "status_label": STATUS_LABELS.get(event.status, event.status),
                    "created_at": _as_iso(event.created_at),
                    "payload": event.payload,
                }
                for event in store.list_events(run.run_id)
            ]
            return {
                "profile": profile.key,
                "run": _run_summary(run, reports),
                "request": _model_dump(run.request),
                "parsed_intent": _model_dump(run.parsed_intent),
                "scorecard": _model_dump(run.scorecard),
                "task_brief": _model_dump(run.task_brief),
                "snapshot": insights["summary"],
                "events": events,
                "candidates": candidates,
                "risk_reviews": [
                    _model_dump(item) for item in store.list_risk_reviews(run.run_id)
                ],
                "audits": audits,
                "version": version,
                "reports": report_summaries,
                "monitors": monitors,
            }
        finally:
            store.close()

    def versions(self, profile_key: str | None = None) -> dict[str, Any]:
        profile = self.profile(profile_key)
        store = self._open_read_store(profile)
        if store is None:
            return {"profile": profile.key, "versions": []}
        try:
            summaries = []
            for version in sorted(
                store.list_versions(), key=lambda item: item.frozen_at, reverse=True
            ):
                try:
                    linked_run = store.get_run(version.run_id)
                except KeyError:
                    linked_run = None
                summaries.append(_version_summary(version, linked_run))
            return {"profile": profile.key, "versions": summaries}
        finally:
            store.close()

    def version_detail(
        self, version_id: str, profile_key: str | None = None
    ) -> dict[str, Any]:
        profile = self.profile(profile_key)
        store = self._open_read_store(profile)
        if store is None:
            raise ApiError(404, "冻结版本不存在")
        try:
            try:
                version = store.get_version(version_id)
            except KeyError:
                raise ApiError(404, "冻结版本不存在") from None
            try:
                run = store.get_run(version.run_id)
            except KeyError:
                run = None
            insights = self._snapshot_insights(store, version.snapshot_id)
            names = insights["names"]
            holdings = [
                {
                    "symbol": symbol,
                    "name": names.get(symbol),
                    "weight": weight,
                }
                for symbol, weight in sorted(
                    version.stock_weights.items(),
                    key=lambda item: item[1],
                    reverse=True,
                )
            ]
            proxies = [
                {
                    "symbol": symbol,
                    "name": names.get(symbol),
                    "weight": weight,
                }
                for symbol, weight in sorted(
                    version.proxy_weights.items(),
                    key=lambda item: item[1],
                    reverse=True,
                )
            ]
            reports = sorted(
                (
                    _report_summary(item, run)
                    for item in store.list_reports(version.run_id)
                ),
                key=lambda item: item.get("created_at") or "",
                reverse=True,
            )
            monitors = [
                _model_dump(item)
                for item in store.list_monitor_runs(version.version_id)
            ]
            detail = _version_summary(version, run)
            detail.update(
                {
                    "profile": profile.key,
                    "snapshot_id": version.snapshot_id,
                    "holdings": holdings,
                    "proxies": proxies,
                    "residual_threshold": version.residual_threshold,
                    "cumulative_threshold": version.cumulative_threshold,
                    "fit_window": _model_dump(version.fit_window),
                    "reports": reports,
                    "monitors": monitors,
                    "run": _run_summary(run, store.list_reports(run.run_id)) if run else None,
                    "snapshot": insights["summary"],
                }
            )
            return detail
        finally:
            store.close()

    def _iter_reports(self, store: SQLiteStore) -> list[tuple[ReportArtifact, ResearchRun | None]]:
        items: list[tuple[ReportArtifact, ResearchRun | None]] = []
        runs_by_id = {run.run_id: run for run in store.list_runs()}
        for run in runs_by_id.values():
            for report in store.list_reports(run.run_id):
                items.append((report, run))
        return items

    def reports(self, profile_key: str | None = None) -> dict[str, Any]:
        profile = self.profile(profile_key)
        store = self._open_read_store(profile)
        if store is None:
            return {"profile": profile.key, "reports": []}
        try:
            items = self._iter_reports(store)
            items.sort(key=lambda item: item[0].created_at, reverse=True)
            return {
                "profile": profile.key,
                "reports": [_report_summary(report, run) for report, run in items],
            }
        finally:
            store.close()

    def _report_assets(
        self, report: ReportArtifact, profile_key: str
    ) -> list[dict[str, Any]]:
        report_path = Path(report.path)
        directory = report_path.parent
        assets: list[dict[str, Any]] = []
        if not directory.is_dir():
            return assets
        for item in sorted(directory.iterdir(), key=lambda path: path.name.lower()):
            if not item.is_file() or item.suffix.lower() not in ASSET_EXTENSIONS:
                continue
            asset_type = {
                ".svg": "image",
                ".png": "image",
                ".jpg": "image",
                ".jpeg": "image",
                ".webp": "image",
                ".csv": "data",
                ".pdf": "document",
            }.get(item.suffix.lower(), "file")
            assets.append(
                {
                    "name": item.name,
                    "url": (
                        "/api/report-asset?profile="
                        + quote(profile_key)
                        + "&report_id="
                        + quote(report.report_id)
                        + "&name="
                        + quote(item.name)
                    ),
                    "type": asset_type,
                    "size": item.stat().st_size,
                }
            )
        return assets

    @staticmethod
    def _snapshot_symbol_names(snapshot: Any) -> dict[str, str]:
        if snapshot is None:
            return {}
        names: dict[str, str] = {}
        for holding in [*getattr(snapshot, "holdings", []), *getattr(snapshot, "latest_quarterly_holdings", [])]:
            symbol = str(getattr(holding, "symbol", "") or "").strip()
            name = str(getattr(holding, "name", "") or "").strip()
            if symbol and name and name != symbol:
                names[symbol] = name
        for symbol, meta in (getattr(snapshot, "stock_metadata", None) or {}).items():
            if symbol in names or not isinstance(meta, dict):
                continue
            for key in ("name", "stock_name", "名称", "简称"):
                candidate = str(meta.get(key) or "").strip()
                if candidate and candidate != symbol:
                    names[symbol] = candidate
                    break
        return names

    @staticmethod
    def _find_report_csv(report: ReportArtifact) -> Path | None:
        report_dir = Path(report.path).resolve().parent
        for raw in report.attachments or []:
            candidate = (report_dir / Path(str(raw)).name).resolve()
            if candidate.parent == report_dir and candidate.suffix.lower() == ".csv" and candidate.is_file():
                return candidate
        if report_dir.is_dir():
            for candidate in sorted(report_dir.glob("*.csv")):
                if candidate.is_file():
                    return candidate
        return None

    def report_detail(
        self, report_id: str, profile_key: str | None = None
    ) -> dict[str, Any]:
        profile = self.profile(profile_key)
        store = self._open_read_store(profile)
        if store is None:
            raise ApiError(404, "报告不存在")
        try:
            found: tuple[ReportArtifact, ResearchRun | None] | None = None
            for report, run in self._iter_reports(store):
                if report.report_id == report_id:
                    found = (report, run)
                    break
            if found is None:
                raise ApiError(404, "报告不存在")
            report, run = found
            summary = _report_summary(report, run)
            snapshot = None
            if run and run.snapshot_id:
                try:
                    snapshot = store.get_snapshot(run.snapshot_id)
                except KeyError:
                    snapshot = None
            csv_path = self._find_report_csv(report)
            default_bench = (
                snapshot.benchmark_index_code
                if snapshot and snapshot.benchmark_index_code in BENCHMARK_NAME_BY_CODE
                else "000905"
            )
            return {
                "profile": profile.key,
                "report": summary,
                "markdown": report.markdown,
                "assets": self._report_assets(report, profile.key),
                "run": _run_summary(run, store.list_reports(run.run_id)) if run else None,
                "symbol_names": self._snapshot_symbol_names(snapshot),
                "has_visualization": csv_path is not None,
                "default_benchmark": default_bench,
                "benchmark_options": list(BENCHMARK_OPTIONS),
                "download_url": (
                    "/api/reports/"
                    + quote(report.report_id)
                    + "/download?profile="
                    + quote(profile.key)
                ),
            }
        finally:
            store.close()

    def report_visualization(
        self,
        report_id: str,
        benchmark_code: str | None = None,
        profile_key: str | None = None,
    ) -> dict[str, Any]:
        profile = self.profile(profile_key)
        store = self._open_read_store(profile)
        if store is None:
            raise ApiError(404, "报告不存在")
        try:
            found: tuple[ReportArtifact, ResearchRun | None] | None = None
            for report, run in self._iter_reports(store):
                if report.report_id == report_id:
                    found = (report, run)
                    break
            if found is None:
                raise ApiError(404, "报告不存在")
            report, run = found
            snapshot = None
            if run and run.snapshot_id:
                try:
                    snapshot = store.get_snapshot(run.snapshot_id)
                except KeyError:
                    snapshot = None
        finally:
            store.close()

        csv_path = self._find_report_csv(report)
        if csv_path is None:
            return {
                "available": False,
                "benchmark_options": list(BENCHMARK_OPTIONS),
                "error": "该报告没有可用的组合收益率序列数据。",
            }

        def _to_float(val: Any) -> float | None:
            text = str(val or "").strip()
            if not text:
                return None
            try:
                return float(text)
            except ValueError:
                return None

        def _daily_from_cum(series: list[float | None]) -> list[float | None]:
            out: list[float | None] = []
            prev: float | None = None
            for value in series:
                if value is None:
                    out.append(None)
                    continue
                if prev is None:
                    out.append(0.0)
                else:
                    denom = 1.0 + prev
                    out.append(((1.0 + value) / denom - 1.0) if abs(denom) > 1e-12 else 0.0)
                prev = value
            return out

        dates: list[str] = []
        portfolio_cum: list[float | None] = []
        target_cum: list[float | None] = []
        csv_bench_cum: list[float | None] = []
        with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                day = str(row.get("date") or "").strip()
                if not day:
                    continue
                dates.append(day)
                portfolio_cum.append(_to_float(row.get("portfolio_return")))
                target_cum.append(_to_float(row.get("target_fund_return")))
                csv_bench_cum.append(_to_float(row.get("benchmark_return")))

        if not dates:
            return {
                "available": False,
                "benchmark_options": list(BENCHMARK_OPTIONS),
                "error": "组合收益率序列为空。",
            }

        snap_bench_code = getattr(snapshot, "benchmark_index_code", None) if snapshot else None
        snap_bench_name = getattr(snapshot, "benchmark_index_name", None) if snapshot else None
        requested = (benchmark_code or "").strip()
        if requested and requested not in BENCHMARK_NAME_BY_CODE:
            raise ApiError(400, f"不支持的对标基准代码：{requested}")
        active_code = requested or (
            snap_bench_code if snap_bench_code in BENCHMARK_NAME_BY_CODE else "000905"
        )
        active_name = BENCHMARK_NAME_BY_CODE.get(active_code, snap_bench_name or active_code)

        bench_cum: list[float | None] = [None] * len(dates)
        benchmark_available = False
        benchmark_error: str | None = None

        # 1) 若与快照默认基准一致且 CSV 已有数据，直接复用
        if (not requested or active_code == snap_bench_code) and any(
            v is not None for v in csv_bench_cum
        ):
            bench_cum = csv_bench_cum
            benchmark_available = True
        else:
            # 2) 从本地缓存或 AKShare 拉取指定指数收盘序列并按交易日对齐
            bars = []
            if (
                snapshot is not None
                and snap_bench_code == active_code
                and getattr(snapshot, "benchmark_index_prices", None)
            ):
                bars = list(snapshot.benchmark_index_prices)
            else:
                try:
                    from fund_shadow.cli import _build_data_provider

                    start_d = date.fromisoformat(dates[0]) - timedelta(days=7)
                    end_d = date.fromisoformat(dates[-1])
                    provider = _build_data_provider(profile.work_dir)
                    bars = provider._get_index_prices(active_code, active_name, start_d, end_d)
                except Exception as exc:
                    benchmark_error = f"获取 {active_name}({active_code}) 指数行情失败：{exc}"
            if bars:
                close_by_day = {bar.trade_date.isoformat(): float(bar.close) for bar in bars}
                sorted_days = sorted(close_by_day.keys())
                aligned_closes: list[float | None] = []
                for day in dates:
                    if day in close_by_day:
                        aligned_closes.append(close_by_day[day])
                    else:
                        prior = [d for d in sorted_days if d <= day]
                        aligned_closes.append(close_by_day[prior[-1]] if prior else None)
                base_close = next((c for c in aligned_closes if c is not None and c > 0), None)
                if base_close is not None:
                    bench_cum = [
                        ((c / base_close) - 1.0) if (c is not None) else None
                        for c in aligned_closes
                    ]
                    benchmark_available = True
                elif not benchmark_error:
                    benchmark_error = f"{active_name}({active_code}) 在该历史窗口内无可用行情"

        portfolio_daily = _daily_from_cum(portfolio_cum)
        target_daily = _daily_from_cum(target_cum)
        bench_daily = _daily_from_cum(bench_cum)
        has_target = any(v is not None for v in target_cum)

        points: list[dict[str, Any]] = []
        for i, day in enumerate(dates):
            p_cum = portfolio_cum[i]
            p_day = portfolio_daily[i]
            b_cum = bench_cum[i]
            b_day = bench_daily[i]
            t_cum = target_cum[i]
            t_day = target_daily[i]
            points.append({
                "date": day,
                "portfolio_cum": p_cum,
                "portfolio_daily": p_day,
                "benchmark_cum": b_cum,
                "benchmark_daily": b_day,
                "deviation_cum": (
                    (p_cum - b_cum) if (p_cum is not None and b_cum is not None) else None
                ),
                "deviation_daily": (
                    (p_day - b_day) if (p_day is not None and b_day is not None) else None
                ),
                "target_cum": t_cum,
                "target_daily": t_day,
                "target_deviation_cum": (
                    (p_cum - t_cum) if (p_cum is not None and t_cum is not None) else None
                ),
            })

        target_label = None
        if snapshot and (snapshot.target_fund_code or snapshot.reference_fund_code):
            code = snapshot.target_fund_code or snapshot.reference_fund_code
            name = snapshot.target_fund_name or snapshot.reference_fund_name or ""
            target_label = f"{name} ({code})".strip() if name else str(code)

        return {
            "available": True,
            "report_id": report.report_id,
            "window": {"start": dates[0], "end": dates[-1], "days": len(dates)},
            "benchmark": {
                "code": active_code,
                "name": active_name,
                "available": benchmark_available,
                "error": benchmark_error,
            },
            "benchmark_options": list(BENCHMARK_OPTIONS),
            "has_target_fund": has_target,
            "target_fund_label": target_label,
            "points": points,
        }

    def report_file(self, report_id: str, profile_key: str | None = None) -> ReportArtifact:
        profile = self.profile(profile_key)
        store = self._open_read_store(profile)
        if store is None:
            raise ApiError(404, "报告不存在")
        try:
            for report, _run in self._iter_reports(store):
                if report.report_id == report_id:
                    return report
            raise ApiError(404, "报告不存在")
        finally:
            store.close()

    def report_asset_path(
        self, report_id: str, name: str, profile_key: str | None = None
    ) -> Path:
        report = self.report_file(report_id, profile_key)
        clean_name = Path(str(name)).name
        if not clean_name or clean_name != str(name):
            raise ApiError(400, "附件名称不合法")
        if Path(clean_name).suffix.lower() not in ASSET_EXTENSIONS:
            raise ApiError(400, "不支持的附件类型")
        target = (Path(report.path).resolve().parent / clean_name).resolve()
        if target.parent != Path(report.path).resolve().parent:
            raise ApiError(400, "附件路径不合法")
        if not target.is_file():
            raise ApiError(404, "附件不存在")
        return target

    def audits(
        self, run_id: str | None = None, profile_key: str | None = None
    ) -> dict[str, Any]:
        profile = self.profile(profile_key)
        store = self._open_read_store(profile)
        if store is None:
            return {"profile": profile.key, "audits": []}
        try:
            audits = sorted(
                (audit for audit in store.list_audits(run_id or None)),
                key=lambda item: item.started_at,
                reverse=True,
            )
            return {
                "profile": profile.key,
                "audits": [_audit_summary(item) for item in audits],
            }
        finally:
            store.close()

    def audit_detail(
        self, audit_id: str, profile_key: str | None = None
    ) -> dict[str, Any]:
        profile = self.profile(profile_key)
        store = self._open_read_store(profile)
        if store is None:
            raise ApiError(404, "审计记录不存在")
        try:
            for audit in store.list_audits():
                if audit.audit_id != audit_id:
                    continue
                try:
                    run = store.get_run(audit.run_id)
                except KeyError:
                    run = None
                return {
                    "profile": profile.key,
                    "audit": {
                        **_audit_summary(audit),
                        "raw_output": audit.raw_output,
                        "parsed_result": audit.parsed_result,
                    },
                    "run": _run_summary(run, store.list_reports(run.run_id)) if run else None,
                }
            raise ApiError(404, "审计记录不存在")
        finally:
            store.close()

    def monitors(
        self,
        version_id: str | None = None,
        profile_key: str | None = None,
    ) -> dict[str, Any]:
        profile = self.profile(profile_key)
        store = self._open_read_store(profile)
        if store is None:
            return {"profile": profile.key, "monitors": []}
        try:
            summaries: dict[str, dict[str, Any]] = {}
            all_versions = store.list_versions()
            for version in all_versions:
                try:
                    linked_run = store.get_run(version.run_id)
                except KeyError:
                    linked_run = None
                summaries[version.version_id] = _version_summary(version, linked_run)
            items: list[dict[str, Any]] = []
            for version in all_versions:
                if version_id and version.version_id != version_id:
                    continue
                for metrics in store.list_monitor_runs(version.version_id):
                    items.append(
                        {
                            "metrics": _model_dump(metrics),
                            "version_id": version.version_id,
                            "version_title": summaries.get(version.version_id, {}).get(
                                "title", "冻结组合"
                            ),
                            "monitor_start": _as_iso(version.monitor_start),
                            "residual_threshold": version.residual_threshold,
                            "cumulative_threshold": version.cumulative_threshold,
                            "candidate_id": version.candidate_id,
                        }
                    )
            items.sort(
                key=lambda item: (
                    item["metrics"].get("monitor_date") or "",
                    item["metrics"].get("monitor_id") or "",
                ),
                reverse=True,
            )
            return {"profile": profile.key, "monitors": items}
        finally:
            store.close()

    def job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise ApiError(404, "任务不存在或服务已重启")
        return job.snapshot()

    def jobs(self, profile_key: str | None = None) -> dict[str, Any]:
        """列出当前服务进程内的任务记录；提供 profile 时只返回该数据源的任务。"""

        selected = self.profile(profile_key) if profile_key is not None else None
        with self._lock:
            collected = [
                job
                for job in self._jobs.values()
                if selected is None or job.profile == selected.key
            ]
            active = self._jobs.get(self._active_job_id) if self._active_job_id else None
        snapshots = [job.snapshot() for job in collected]
        snapshots.sort(key=lambda item: item.get("created_at") or "", reverse=True)
        active_job = None
        if active is not None and (selected is None or active.profile == selected.key):
            active_job = active.snapshot()
        return {"jobs": snapshots[:24], "active_job": active_job}

    # ------------------------------------------------------------------ jobs
    def _validate_llm_ready(self) -> None:
        status = self.llm_status()
        if status["configured"]:
            return
        missing = "、".join(status.get("missing") or []) or "LLM 配置"
        raise ApiError(
            400,
            f"真实引擎尚未配置（缺少 {missing}）。请先在项目根目录执行 "
            "`fund-shadow configure` 并重启 Web 服务，或切换到离线演示库。",
        )

    def _build_job_request(
        self, job_type: str, params: dict[str, Any]
    ) -> TaskRequest:
        from fund_shadow.cli import _build_request, _parse_optional_capital

        as_of = _as_optional_text(params.get("as_of")) or date.today().isoformat()
        _parse_date(as_of, "研究基准日")
        lookback = _as_int(
            params.get("lookback_trading_days", 90), "回看交易日数", 20, 250
        )
        max_weight = _as_float(
            params.get("max_stock_weight", 0.2), "单票上限", 0.0, 1.0
        )
        initial_capital = _as_float(
            params.get("initial_capital", 1_000_000), "期初资金", 0.01, 1e15
        )
        if job_type in {"research", "demo_smoke", "sync"}:
            fund_code = (_as_optional_text(params.get("fund_code")) or "")
            if not re.fullmatch(r"\d{6}", fund_code):
                raise ApiError(400, "基金代码必须是 6 位数字")
            return _build_request(
                task_mode="fund_shadow",
                fund_code=fund_code,
                fund_name=_as_optional_text(params.get("fund_name")),
                as_of=as_of,
                lookback_trading_days=lookback,
                max_stock_weight=max_weight,
                initial_capital=initial_capital,
            )
        if job_type == "advise":
            request_text = _as_optional_text(
                params.get("request_text")
                or params.get("user_request_text")
                or params.get("request")
            )
            if request_text and len(request_text) > 4000:
                raise ApiError(400, "投资需求不能超过 4000 字")
            raw_universe = params.get("universe")
            if isinstance(raw_universe, list):
                universe = ",".join(str(item).strip() for item in raw_universe if str(item).strip())
            else:
                universe = str(raw_universe or "")
            reference_code = _as_optional_text(params.get("reference_fund_code"))
            if reference_code and not re.fullmatch(r"\d{6}", reference_code):
                raise ApiError(400, "参考基金代码必须是 6 位数字")
            capital: float | None = None
            capital_raw = params.get("available_capital")
            if capital_raw not in (None, ""):
                if isinstance(capital_raw, (int, float)):
                    capital = _as_float(capital_raw, "可用资金", 0.01, 1e15)
                else:
                    try:
                        capital = _parse_optional_capital(str(capital_raw))
                    except (TypeError, ValueError) as exc:
                        raise ApiError(400, str(exc)) from None
            if not request_text and not universe.strip() and not reference_code:
                raise ApiError(
                    400, "请至少填写自然语言需求、股票池或参考基金代码中的一项"
                )
            try:
                return _build_request(
                    task_mode="portfolio_build",
                    fund_code="",
                    universe=universe,
                    reference_fund_code=reference_code,
                    strategy_template=_as_optional_text(params.get("strategy_template")),
                    investment_scope=_as_optional_text(params.get("investment_scope")),
                    available_capital=capital,
                    volatility_tolerance=_as_optional_text(
                        params.get("volatility_tolerance")
                    ),
                    investment_notes=_as_optional_text(params.get("investment_notes")),
                    user_request_text=request_text,
                    as_of=as_of,
                    lookback_trading_days=lookback,
                    max_stock_weight=max_weight,
                    initial_capital=initial_capital,
                )
            except ValueError as exc:
                raise ApiError(400, str(exc)) from None
        raise ApiError(400, f"不支持的任务类型: {job_type}")

    def submit_job(self, payload: dict[str, Any]) -> dict[str, Any]:
        profile_key = str(payload.get("profile") or "main")
        profile = self.profile(profile_key)
        job_type = str(payload.get("type") or "").strip()
        if job_type not in {
            "research",
            "advise",
            "demo_smoke",
            "monitor",
            "resume",
            "sync",
        }:
            raise ApiError(400, "不支持的任务类型")
        if job_type == "demo_smoke" and profile.engine != "demo":
            raise ApiError(400, "离线演示任务只能写入离线演示库")
        if job_type in {"research", "advise"} and profile.engine != "real":
            raise ApiError(400, "真实研究任务只能在研究库中执行")
        if job_type == "sync" and profile.engine != "real":
            raise ApiError(400, "数据预取只能在研究库中执行")
        prepared: dict[str, Any] = dict(payload)
        title = ""
        if job_type == "monitor":
            version_id = _as_optional_text(payload.get("version_id"))
            if not version_id:
                raise ApiError(400, "请选择要监测的冻结版本")
            store = self._open_read_store(profile)
            if store is None:
                raise ApiError(404, "所选数据源还没有数据库")
            try:
                try:
                    version = store.get_version(version_id)
                except KeyError:
                    raise ApiError(404, "冻结版本不存在") from None
            finally:
                store.close()
            monitor_date = _parse_date(
                _as_optional_text(payload.get("date")) or date.today().isoformat(),
                "监测日",
            )
            if monitor_date < version.monitor_start:
                raise ApiError(
                    400,
                    f"监测日不能早于版本监测开始日 {version.monitor_start.isoformat()}",
                )
            if profile.engine == "real":
                self._validate_llm_ready()
            else:
                if monitor_date.weekday() >= 5:
                    raise ApiError(400, "离线演示库只覆盖交易日（周一至周五），请选择工作日")
                fixture_end = version.monitor_start + timedelta(days=20)
                if monitor_date > fixture_end:
                    raise ApiError(
                        400,
                        "离线演示 fixture 仅覆盖到 "
                        f"{fixture_end.isoformat()}，请选择更早的监测日",
                    )
            prepared["_version_id"] = version.version_id
            prepared["_monitor_date"] = monitor_date.isoformat()
            title = f"日频监测 · {version_id}"
        elif job_type == "resume":
            run_id = _as_optional_text(payload.get("run_id"))
            if not run_id:
                raise ApiError(400, "请选择要恢复的运行")
            store = self._open_read_store(profile)
            if store is None:
                raise ApiError(404, "所选数据源还没有数据库")
            try:
                try:
                    run = store.get_run(run_id)
                except KeyError:
                    raise ApiError(404, "研究运行不存在") from None
            finally:
                store.close()
            if run.status == "completed":
                raise ApiError(400, "该运行已完成，无需恢复")
            if profile.engine == "real":
                self._validate_llm_ready()
            prepared["_run_id"] = run.run_id
            title = f"恢复运行 · {run.run_id}"
        else:
            try:
                request = self._build_job_request(job_type, payload)
            except ApiError:
                raise
            except Exception as exc:
                raise ApiError(400, _secret_safe(str(exc))) from None
            if profile.engine == "real" and job_type != "sync":
                self._validate_llm_ready()
            prepared["_request"] = request
            if job_type == "demo_smoke":
                title = f"离线演示 · {request.target_fund_code}"
            elif job_type == "sync":
                title = f"数据预取 · {request.target_fund_code}"
            else:
                title = _run_title(request)
        with self._lock:
            if self._active_job_id:
                raise ApiError(409, "已有任务正在运行，请等待完成后再提交新任务")
            job = Job(job_type, profile.key, title, prepared)
            self._jobs[job.id] = job
            self._active_job_id = job.id
            self._prune_jobs()
        thread = threading.Thread(
            target=self._job_thread,
            args=(job,),
            name=f"fund-shadow-{job.id}",
            daemon=True,
        )
        thread.start()
        return job.snapshot()

    def _prune_jobs(self) -> None:
        if len(self._jobs) <= 24:
            return
        for job_id in sorted(
            self._jobs,
            key=lambda item: self._jobs[item].created_at,
        )[: len(self._jobs) - 24]:
            if job_id != self._active_job_id:
                self._jobs.pop(job_id, None)

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise ApiError(404, f"任务不存在: {job_id}")
        if not job.request_cancel():
            raise ApiError(409, "该任务已结束，无需终止")
        return job.snapshot()

    def _is_run_active_in_job(self, run_id: str, profile_key: str) -> bool:
        with self._lock:
            active_id = self._active_job_id
            active = self._jobs.get(active_id) if active_id else None
        if active is None or active.status not in {"queued", "running"}:
            return False
        if active.profile != profile_key:
            return False
        return active.run_id == run_id or active.params.get("_run_id") == run_id

    @staticmethod
    def _cleanup_report_files(profile: Profile, report: ReportArtifact) -> int:
        removed = 0
        data_root = profile.data_dir.resolve()
        report_path = Path(report.path).resolve()
        try:
            report_path.relative_to(data_root)
        except ValueError:
            return 0
        report_dir = report_path.parent
        candidates = [report_path]
        for item in report.attachments or []:
            name = Path(str(item.get("path") or item.get("name") or "")).name
            if name:
                candidates.append((report_dir / name).resolve())
        for target in candidates:
            try:
                target.relative_to(data_root)
            except ValueError:
                continue
            if target.is_file():
                try:
                    target.unlink()
                    removed += 1
                except OSError:
                    pass
        try:
            if report_dir.exists() and report_dir != data_root and not any(report_dir.iterdir()):
                report_dir.rmdir()
        except OSError:
            pass
        return removed

    def delete_report(self, report_id: str, profile_key: str) -> dict[str, Any]:
        profile = self.profile(profile_key)
        store = self._open_read_store(profile)
        if store is None:
            raise ApiError(404, f"报告不存在: {report_id}")
        try:
            try:
                report = store.get_report(report_id)
            except KeyError as exc:
                raise ApiError(404, f"报告不存在: {report_id}") from exc
            if self._is_run_active_in_job(report.run_id, profile.key):
                raise ApiError(409, "关联研究任务正在执行中，请先终止或等待完成后再删除")
            deleted = store.delete_report(report_id)
            removed_files = self._cleanup_report_files(profile, deleted)
            return {
                "deleted": True,
                "report_id": deleted.report_id,
                "run_id": deleted.run_id,
                "removed_files": removed_files,
            }
        finally:
            store.close()

    def delete_version(self, version_id: str, profile_key: str) -> dict[str, Any]:
        profile = self.profile(profile_key)
        store = self._open_read_store(profile)
        if store is None:
            raise ApiError(404, f"冻结版本不存在: {version_id}")
        try:
            try:
                version = store.get_version(version_id)
            except KeyError as exc:
                raise ApiError(404, f"冻结版本不存在: {version_id}") from exc
            if self._is_run_active_in_job(version.run_id, profile.key):
                raise ApiError(409, "关联研究任务正在执行中，请先终止或等待完成后再删除")
            summary = store.delete_version(version_id)
            return {"deleted": True, **summary}
        finally:
            store.close()

    def delete_run(self, run_id: str, profile_key: str) -> dict[str, Any]:
        profile = self.profile(profile_key)
        if self._is_run_active_in_job(run_id, profile.key):
            raise ApiError(409, "该运行正在执行中，请先点击「终止任务」后再删除")
        store = self._open_read_store(profile)
        if store is None:
            raise ApiError(404, f"研究运行不存在: {run_id}")
        try:
            try:
                summary = store.delete_run(run_id)
            except KeyError as exc:
                raise ApiError(404, f"研究运行不存在: {run_id}") from exc
            removed_files = 0
            for report in summary.pop("reports", []):
                removed_files += self._cleanup_report_files(profile, report)
            return {"deleted": True, "removed_files": removed_files, **summary}
        finally:
            store.close()

    def _mark_run_cancelled(self, job: Job, message: str) -> None:
        if not job.run_id:
            return
        try:
            profile = self.profile(job.profile)
            if not profile.db_path.exists():
                return
            store = SQLiteStore(profile.db_path)
            try:
                run = store.get_run(job.run_id)
                if run.status in {"created", "running"}:
                    run.status = "blocked"
                    run.error = _secret_safe(message) or "任务已被用户提前终止"
                    store.save_run(run)
            finally:
                store.close()
        except Exception:
            pass

    def _job_thread(self, job: Job) -> None:
        job.mark_running()
        try:
            job.check_cancelled()
            result = self._execute_job(job)
            job.check_cancelled()
            job.finish(result)
        except JobCancelledError as exc:
            detail = _secret_safe(str(exc)) or "任务已被用户提前终止"
            self._mark_run_cancelled(job, detail)
            job.mark_cancelled(detail)
        except Exception as exc:
            if job.cancel_event.is_set():
                detail = "任务已被用户提前终止"
                self._mark_run_cancelled(job, detail)
                job.mark_cancelled(detail)
            else:
                detail = _secret_safe(str(exc)) or exc.__class__.__name__
                job.fail(detail)
                print(
                    f"[fund-shadow web] job {job.id} failed:\n"
                    + _secret_safe(traceback.format_exc()),
                    file=sys.stderr,
                    flush=True,
                )
        finally:
            with self._lock:
                if self._active_job_id == job.id:
                    self._active_job_id = None

    def _build_real_engine(self, store: SQLiteStore, profile: Profile, job: Job) -> tuple[Any, Any]:
        from fund_shadow.cli import _build_data_provider
        from fund_shadow.ledger import VirtualPortfolioLedger
        from fund_shadow.llm import LLMConfig, OpenAICompatibleClient
        from fund_shadow.orchestrator import WorkflowEngine
        from fund_shadow.quant import DeterministicQuantEngine
        from fund_shadow.reporting import MarkdownReportWriter
        from fund_shadow.sandbox import SubprocessSandbox

        config = LLMConfig.from_env()
        raw_llm = OpenAICompatibleClient(config, store)
        llm = _CancellableLLMProxy(raw_llm, job)
        profile.work_dir.mkdir(parents=True, exist_ok=True)

        def _on_progress(message: str) -> None:
            job.check_cancelled()
            job.log(message)

        data_provider = _build_data_provider(
            profile.work_dir,
            progress_callback=_on_progress,
        )
        sandbox = SubprocessSandbox(
            work_dir=profile.work_dir / "sandbox",
            timeout_seconds=float(os.environ.get("SANDBOX_TIMEOUT_SECONDS", "20")),
        )
        engine = WorkflowEngine(
            store,
            llm,
            data_provider,
            DeterministicQuantEngine(sandbox),
            VirtualPortfolioLedger(store),
            MarkdownReportWriter(store),
            prompt_root=PROMPT_ROOT,
            anchor_daily_mse_threshold=float(
                os.environ.get("ANCHOR_DAILY_MSE_THRESHOLD", "0.00002")
            ),
            anchor_total_return_gap_threshold=float(
                os.environ.get("ANCHOR_TOTAL_RETURN_GAP_THRESHOLD", "0.02")
            ),
            simulation_daily_mse_threshold=float(
                os.environ.get("SIMULATION_DAILY_MSE_THRESHOLD", "0.00008")
            ),
            simulation_max_stock_weight=float(
                os.environ.get("SIMULATION_MAX_STOCK_WEIGHT", "0.2")
            ),
        )
        engine.report_dir = profile.data_dir / "reports"
        return engine, llm

    def _execute_sync_job(self, job: Job, profile: Profile) -> dict[str, Any]:
        """仅预取并缓存数据；不创建 _JobStore，也不写入研究数据库。"""

        from fund_shadow.cli import _build_data_provider

        request = job.params["_request"]
        job.log(
            f"开始预取数据：{request.target_fund_code or '目标基金'} "
            f"@ {request.as_of.isoformat()}"
        )

        def _on_progress(message: str) -> None:
            job.check_cancelled()
            job.log(message)

        provider = _build_data_provider(
            profile.work_dir,
            progress_callback=_on_progress,
        )
        snapshot = provider.build_snapshot(request)
        if not snapshot.quality.eligible:
            raise RuntimeError(
                "数据快照不可用："
                + "；".join(snapshot.quality.blockers or ["覆盖率不足"])
            )
        summary = {
            "task_mode": snapshot.task_mode,
            "as_of": snapshot.as_of.isoformat(),
            "holdings": len(snapshot.holdings),
            "symbols": len({bar.symbol for bar in snapshot.stock_prices}),
            "price_bars": len(snapshot.stock_prices),
            "nav_points": len(snapshot.fund_nav),
            "coverage": float(snapshot.quality.coverage),
            "source": snapshot.source,
            "warnings": list(snapshot.quality.warnings),
        }
        for warning in summary["warnings"]:
            job.log(f"数据预取提示：{warning}", "warning")
        job.log(
            f"数据预取完成：披露持仓 {summary['holdings']} 条，"
            f"股票 {summary['symbols']} 只，行情 {summary['price_bars']} 条，"
            f"净值 {summary['nav_points']} 条，覆盖率 {summary['coverage']:.2%}。",
            "success",
        )
        return {"summary": summary}

    def _execute_job(self, job: Job) -> dict[str, Any]:
        profile = self.profile(job.profile)
        if job.type == "sync":
            return self._execute_sync_job(job, profile)
        profile.data_dir.mkdir(parents=True, exist_ok=True)
        store = _JobStore(profile.db_path, job)
        llm = None
        try:
            if job.type == "demo_smoke":
                from fund_shadow.cli import _next_weekday
                from fund_shadow.demo import build_demo_engine

                engine = build_demo_engine(store, profile.work_dir)
                report_root = profile.work_dir / "reports"
                engine.report_dir = report_root
                job.log("离线演示任务已启动：确定性 fixture + MockLLM + 真实 Python 沙盒。")
                run = engine.run_research(job.params["_request"])
                if run.status != "completed" or not run.version_id:
                    job.result = {
                        "run_id": run.run_id,
                        "version_id": run.version_id,
                        "report_ids": [item.report_id for item in store.list_reports(run.run_id)],
                    }
                    raise RuntimeError(
                        f"研究未完成（{run.status}）：{run.error or '未生成冻结版本'}"
                    )
                version = store.get_version(run.version_id)
                monitor_date = _next_weekday(version.as_of)
                metrics = engine.run_daily_monitor(version.version_id, monitor_date)
                reports = store.list_reports(run.run_id)
                job.log(
                    f"研究完成并冻结 {version.version_id}；"
                    f"已在 {metrics.monitor_date.isoformat()} 执行日频监测。",
                    "success",
                )
                return {
                    "run_id": run.run_id,
                    "version_id": version.version_id,
                    "monitor_id": metrics.monitor_id,
                    "report_ids": [item.report_id for item in reports],
                }
            if job.type == "monitor":
                version_id = str(job.params["_version_id"])
                monitor_date = date.fromisoformat(str(job.params["_monitor_date"]))
                if profile.engine == "demo":
                    from fund_shadow.demo import build_demo_engine

                    engine = build_demo_engine(store, profile.work_dir)
                    engine.report_dir = profile.work_dir / "reports"
                    # 每次监测任务都会新建演示引擎；直接用冻结版本所属运行重放 fixture，
                    # 让 provider 的确定性价格与净值序列在独立监测任务中同样可用。
                    try:
                        linked_version = store.get_version(version_id)
                        linked_run = store.get_run(linked_version.run_id)
                        engine.data_provider.build_snapshot(linked_run.request)
                    except Exception as exc:
                        raise RuntimeError(
                            f"离线演示 fixture 初始化失败：{exc}"
                        ) from exc
                    extra_close = None
                else:
                    engine, llm = self._build_real_engine(store, profile, job)
                    extra_close = llm
                job.log(f"开始日频监测：{version_id} @ {monitor_date.isoformat()}")
                metrics = engine.run_daily_monitor(version_id, monitor_date)
                version = store.get_version(version_id)
                reports = store.list_reports(version.run_id)
                job.log(
                    f"监测完成：当日残差 {metrics.residual:.4%}，"
                    f"累计残差 {metrics.cumulative_residual:.4%}，预警 {metrics.alert_level}。",
                    "success",
                )
                if extra_close is not None:
                    try:
                        extra_close.close()
                    except Exception:
                        pass
                    llm = None
                return {
                    "run_id": version.run_id,
                    "version_id": version_id,
                    "monitor_id": metrics.monitor_id,
                    "report_ids": [item.report_id for item in reports],
                }
            if job.type == "resume":
                run_id = str(job.params["_run_id"])
                if profile.engine == "demo":
                    from fund_shadow.demo import build_demo_engine

                    engine = build_demo_engine(store, profile.work_dir)
                    engine.report_dir = profile.work_dir / "reports"
                else:
                    engine, llm = self._build_real_engine(store, profile, job)
                job.log(f"开始恢复运行：{run_id}")
                run = engine.resume_research(run_id)
                reports = store.list_reports(run.run_id)
                result = {
                    "run_id": run.run_id,
                    "version_id": run.version_id,
                    "report_ids": [item.report_id for item in reports],
                }
                if run.status != "completed":
                    job.result = result
                    raise RuntimeError(
                        f"恢复未完成（{run.status}）：{run.error or '请查看运行详情'}"
                    )
                job.log(
                    f"运行恢复完成：{run.run_id}"
                    + (f"，冻结版本 {run.version_id}" if run.version_id else "。"),
                    "success",
                )
                return result
            engine, llm = self._build_real_engine(store, profile, job)
            job.log("真实引擎已就绪：LLM、AKShare 数据源与 Python 沙盒。")
            run = engine.run_research(job.params["_request"])
            reports = store.list_reports(run.run_id)
            result = {
                "run_id": run.run_id,
                "version_id": run.version_id,
                "report_ids": [item.report_id for item in reports],
            }
            if run.status != "completed":
                job.result = result
                raise RuntimeError(
                    f"研究未完成（{run.status}）：{run.error or '请查看运行详情'}"
                )
            job.log(
                f"研究完成：{run.run_id}"
                + (f"，冻结版本 {run.version_id}" if run.version_id else "。"),
                "success",
            )
            return result
        finally:
            if llm is not None:
                try:
                    llm.close()
                except Exception:
                    pass
            store.close()


class WorkbenchHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], workbench: Workbench) -> None:
        self.workbench = workbench
        super().__init__(server_address, WebRequestHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        error = sys.exc_info()[1]
        if isinstance(error, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError)):
            return
        super().handle_error(request, client_address)


class WebRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"FundShadowWeb/{__version__}"

    @property
    def workbench(self) -> Workbench:
        return self.server.workbench  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if os.environ.get("FUND_SHADOW_WEB_VERBOSE", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            super().log_message(format, *args)

    # ------------------------------------------------------------------ HTTP
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        try:
            if parsed.path.startswith("/api/"):
                self._handle_api_get(parsed)
            else:
                self._serve_static(parsed.path)
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self._handle_internal_error()

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        try:
            segments = [unquote(item) for item in parsed.path.strip("/").split("/") if item]
            if segments == ["api", "jobs"]:
                payload = self._read_json()
                job = self.workbench.submit_job(payload)
                self._send_json(202, {"job": job})
                return
            if len(segments) == 4 and segments[0] == "api" and segments[1] == "jobs" and segments[3] == "cancel":
                job = self.workbench.cancel_job(segments[2])
                self._send_json(200, {"job": job})
                return
            raise ApiError(404, "接口不存在")
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self._handle_internal_error()

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        try:
            segments = [unquote(item) for item in parsed.path.strip("/").split("/") if item]
            if len(segments) != 3 or segments[0] != "api":
                raise ApiError(404, "接口不存在")
            params = parse_qs(parsed.query, keep_blank_values=True)
            profile_key = (params.get("profile") or ["main"])[0]
            resource, item_id = segments[1], segments[2]
            if resource == "runs":
                self._send_json(200, self.workbench.delete_run(item_id, profile_key))
                return
            if resource == "reports":
                self._send_json(200, self.workbench.delete_report(item_id, profile_key))
                return
            if resource == "versions":
                self._send_json(200, self.workbench.delete_version(item_id, profile_key))
                return
            raise ApiError(404, "接口不存在")
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self._handle_internal_error()

    def do_HEAD(self) -> None:  # noqa: N802
        self.send_error(405, "Method Not Allowed")

    def _handle_internal_error(self) -> None:
        print(
            "[fund-shadow web] unhandled request error:\n"
            + _secret_safe(traceback.format_exc()),
            file=sys.stderr,
            flush=True,
        )
        self._send_json(500, {"error": "服务器内部错误，请查看服务端日志"})

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise ApiError(400, "请求体长度不合法") from None
        if length <= 0:
            return {}
        if length > JSON_LIMIT:
            raise ApiError(413, "请求体过大")
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "请求体不是合法的 UTF-8 JSON") from None
        if not isinstance(payload, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        return payload

    # ------------------------------------------------------------------ API
    def _handle_api_get(self, parsed: Any) -> None:
        segments = [unquote(item) for item in parsed.path.strip("/").split("/") if item]
        if not segments or segments[0] != "api":
            raise ApiError(404, "接口不存在")
        resource = segments[1] if len(segments) > 1 else ""
        params = parse_qs(parsed.query, keep_blank_values=True)
        profile_key = (params.get("profile") or ["main"])[0]
        if resource == "health" and len(segments) == 2:
            self._send_json(200, self.workbench.health())
            return
        if resource == "overview" and len(segments) == 2:
            self._send_json(200, self.workbench.overview(profile_key))
            return
        if resource == "runs":
            if len(segments) == 2:
                self._send_json(200, self.workbench.runs(profile_key))
                return
            if len(segments) == 3:
                self._send_json(200, self.workbench.run_detail(segments[2], profile_key))
                return
        if resource == "versions":
            if len(segments) == 2:
                self._send_json(200, self.workbench.versions(profile_key))
                return
            if len(segments) == 3:
                self._send_json(
                    200, self.workbench.version_detail(segments[2], profile_key)
                )
                return
        if resource == "reports":
            if len(segments) == 2:
                self._send_json(200, self.workbench.reports(profile_key))
                return
            if len(segments) == 3:
                self._send_json(
                    200, self.workbench.report_detail(segments[2], profile_key)
                )
                return
            if len(segments) == 4 and segments[3] == "download":
                self._download_report(segments[2], profile_key)
                return
            if len(segments) == 4 and segments[3] == "visualization":
                benchmark = (params.get("benchmark") or [None])[0] or None
                self._send_json(
                    200,
                    self.workbench.report_visualization(
                        segments[2], benchmark_code=benchmark, profile_key=profile_key
                    ),
                )
                return
        if resource == "report-asset" and len(segments) == 2:
            report_id = (params.get("report_id") or [""])[0]
            name = (params.get("name") or [""])[0]
            if not report_id or not name:
                raise ApiError(400, "缺少附件参数")
            target = self.workbench.report_asset_path(report_id, name, profile_key)
            self._send_file(
                target,
                download=target.suffix.lower() in {".csv", ".pdf"},
            )
            return
        if resource == "audits":
            if len(segments) == 2:
                run_id = (params.get("run_id") or [None])[0] or None
                self._send_json(200, self.workbench.audits(run_id, profile_key))
                return
            if len(segments) == 3:
                self._send_json(
                    200, self.workbench.audit_detail(segments[2], profile_key)
                )
                return
        if resource == "monitors" and len(segments) == 2:
            version_id = (params.get("version_id") or [None])[0] or None
            self._send_json(200, self.workbench.monitors(version_id, profile_key))
            return
        if resource == "jobs":
            if len(segments) == 2:
                profile_param = (params.get("profile") or [None])[0]
                self._send_json(200, self.workbench.jobs(profile_param))
                return
            if len(segments) == 3:
                self._send_json(200, self.workbench.job(segments[2]))
                return
        raise ApiError(404, "接口不存在")

    def _download_report(self, report_id: str, profile_key: str) -> None:
        report = self.workbench.report_file(report_id, profile_key)
        path = Path(report.path)
        if not path.is_file():
            raise ApiError(404, "报告文件不存在")
        body = path.read_bytes()
        filename = path.name
        self._send_bytes(
            200,
            body,
            CONTENT_TYPES[".md"],
            extra_headers={
                "Content-Disposition": (
                    'attachment; filename="report.md"; filename*=UTF-8\'\''
                    + quote(filename)
                )
            },
            cache_control="no-store",
        )

    # ------------------------------------------------------------------ static
    def _serve_static(self, request_path: str) -> None:
        root = self.workbench.static_dir
        relative = unquote(request_path).lstrip("/")
        if not relative:
            relative = "index.html"
        candidate = (root / relative).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            raise ApiError(403, "禁止访问静态目录之外的路径") from None
        if candidate.is_dir():
            candidate = candidate / "index.html"
        if not candidate.is_file():
            if Path(relative).suffix == "":
                candidate = root / "index.html"
                if not candidate.is_file():
                    raise ApiError(404, "页面不存在")
            else:
                raise ApiError(404, "静态资源不存在")
        if candidate.suffix.lower() not in STATIC_EXTENSIONS:
            raise ApiError(404, "静态资源不存在")
        content_type = CONTENT_TYPES.get(candidate.suffix.lower())
        if content_type is None:
            content_type = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
        headers: dict[str, str] = {}
        if candidate.suffix.lower() == ".html":
            headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "img-src 'self' data:; "
                "style-src 'self' 'unsafe-inline'; "
                "script-src 'self'; "
                "connect-src 'self'; "
                "font-src 'self' data:; "
                "base-uri 'self'; "
                "form-action 'self'; "
                "frame-ancestors 'none'"
            )
        self._send_bytes(
            200,
            candidate.read_bytes(),
            content_type,
            extra_headers=headers,
            cache_control="no-cache",
        )

    def _send_file(self, path: Path, *, download: bool = False) -> None:
        content_type = CONTENT_TYPES.get(path.suffix.lower()) or (
            mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        )
        headers: dict[str, str] = {}
        if download:
            headers["Content-Disposition"] = (
                'attachment; filename="asset'
                + path.suffix
                + '"; filename*=UTF-8\'\''
                + quote(path.name)
            )
        self._send_bytes(
            200,
            path.read_bytes(),
            content_type,
            extra_headers=headers,
            cache_control="no-store",
        )

    # ------------------------------------------------------------------ wire
    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", cache_control="no-store")

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        extra_headers: dict[str, str] | None = None,
        cache_control: str = "no-store",
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


def create_server(
    workbench: Workbench,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> WorkbenchHTTPServer:
    return WorkbenchHTTPServer((host, port), workbench)


def serve(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    data_dir: str | Path | None = None,
    demo_data_dir: str | Path | None = None,
    static_dir: str | Path | None = None,
    open_browser: bool = False,
) -> None:
    """启动本地 Web 服务；默认只监听 127.0.0.1。"""
    load_dotenv(PROJECT_ROOT / ".env")
    load_dotenv()
    workbench = Workbench(
        data_dir=data_dir,
        demo_data_dir=demo_data_dir,
        static_dir=static_dir,
    )
    if not workbench.static_dir.is_dir():
        raise RuntimeError(f"未找到 Web 前端目录：{workbench.static_dir}")
    server = create_server(workbench, host=host, port=port)
    actual_port = server.server_address[1]
    display_host = "127.0.0.1" if host in {"0.0.0.0", "::"} else host
    url = f"http://{display_host}:{actual_port}/"
    print(f"Fund Shadow Web 工作台已启动：{url}")
    print(f"研究库：{workbench.profiles['main'].data_dir}")
    print(f"离线演示库：{workbench.profiles['demo'].data_dir}")
    print("按 Ctrl+C 停止服务。")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        print("\n正在停止 Web 服务...")
    finally:
        server.server_close()


if __name__ == "__main__":  # pragma: no cover - 直接运行辅助入口
    import argparse

    parser = argparse.ArgumentParser(description="Fund Shadow 本地 Web 工作台")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--demo-data-dir", default=None)
    parser.add_argument("--static-dir", default=None)
    parser.add_argument("--open", action="store_true", dest="open_browser")
    arguments = parser.parse_args()
    serve(
        host=arguments.host,
        port=arguments.port,
        data_dir=arguments.data_dir,
        demo_data_dir=arguments.demo_data_dir,
        static_dir=arguments.static_dir,
        open_browser=arguments.open_browser,
    )
