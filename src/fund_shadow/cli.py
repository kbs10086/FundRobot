from __future__ import annotations

import json
import os
import re
import tempfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Iterator, TypeVar

import typer
from dotenv import dotenv_values, load_dotenv
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table

from fund_shadow.ledger import VirtualPortfolioLedger
from fund_shadow.reporting import MarkdownReportWriter
from fund_shadow.schemas import (
    DailyMonitorMetrics,
    DateWindow,
    PortfolioVersion,
    ReportArtifact,
    ResearchRun,
    TaskRequest,
)
from fund_shadow.storage import SQLiteStore


load_dotenv()

app = typer.Typer(
    name="fund-shadow",
    help="多智能体基金影子组合研究、日频监测与自主策略投资组合建议系统",
    no_args_is_help=False,
    add_completion=False,
)
console = Console()
error_console = Console(stderr=True)
F = TypeVar("F", bound=Callable[..., Any])


def _secret_safe(message: str) -> str:
    safe = message
    secret = os.environ.get("LLM_API_KEY", "")
    if secret:
        safe = safe.replace(secret, "******")
    return re.sub(
        r"(?i)(api[_-]?key\s*[:=]\s*)([^\s,;}\]]+)",
        r"\1******",
        safe,
    )


def _user_error(exc: Exception) -> None:
    if isinstance(exc, KeyError):
        detail = str(exc).strip("'\"")
    else:
        detail = str(exc).strip()
    if not detail:
        detail = exc.__class__.__name__
    error_console.print(f"[bold red]操作失败：[/bold red]{_secret_safe(detail)}")
    raise typer.Exit(code=1) from None


def _handle_errors(function: F) -> F:
    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return function(*args, **kwargs)
        except typer.Exit:
            raise
        except Exception as exc:
            _user_error(exc)

    return wrapped  # type: ignore[return-value]


@contextmanager
def _open_store(data_dir: Path, filename: str = "fund_shadow.db") -> Iterator[SQLiteStore]:
    store = SQLiteStore(Path(data_dir).expanduser() / filename)
    try:
        yield store
    finally:
        store.close()


def _data_dir(value: Path | None = None) -> Path:
    return value or Path(os.environ.get("FUND_SHADOW_DATA_DIR", "./var"))


def _parse_date(value: str, label: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"{label}必须使用 YYYY-MM-DD 格式，当前为 {value!r}") from None


def _next_weekday(value: date) -> date:
    candidate = value + timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate


def _env_bool(name: str, default: bool) -> bool:
    text = os.environ.get(name)
    if text is None or not text.strip():
        return default
    normalized = text.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} 必须是 true 或 false")


def _build_data_provider(
    work_dir: Path,
    progress_callback: Callable[[str], None] | None = None,
) -> Any:
    from fund_shadow.data import AKShareDataProvider

    endpoints_text = os.environ.get(
        "AKSHARE_KLINE_ENDPOINTS", "eastmoney,sina,tencent"
    )
    endpoints = [
        item.strip().lower()
        for item in endpoints_text.split(",")
        if item.strip()
    ]
    monitor_text = os.environ.get("AKSHARE_MONITOR_CACHE_HOURS", "6")
    return AKShareDataProvider(
        cache_dir=work_dir / "akshare",
        cache_hours=float(os.environ.get("AKSHARE_CACHE_HOURS", "24")),
        request_interval_seconds=float(
            os.environ.get("AKSHARE_REQUEST_INTERVAL_SECONDS", "1.5")
        ),
        monitor_cache_hours=(
            float(monitor_text) if monitor_text.strip() else None
        ),
        max_calls_per_minute=int(
            os.environ.get("AKSHARE_MAX_CALLS_PER_MINUTE", "40")
        ),
        endpoint_cooldown_seconds=float(
            os.environ.get("AKSHARE_ENDPOINT_COOLDOWN_SECONDS", "300")
        ),
        kline_endpoints=endpoints,
        enable_baostock=_env_bool("BAOSTOCK_ENABLED", True),
        progress_callback=progress_callback,
    )


def _build_request(
    *,
    task_mode: str = "fund_shadow",
    fund_code: str = "000001",
    fund_name: str | None = None,
    reference_fund_code: str | None = None,
    universe: str = "",
    strategy_template: str | None = None,
    investment_scope: str | None = None,
    available_capital: float | None = None,
    volatility_tolerance: str | None = None,
    investment_notes: str | None = None,
    user_request_text: str | None = None,
    as_of: str | None = None,
    fit_start: str | None = None,
    fit_end: str | None = None,
    validation_start: str | None = None,
    validation_end: str | None = None,
    monitor_start: str | None = None,
    lookback_trading_days: int = 90,
    max_stock_weight: float = 0.2,
    cash_min: float = 0.0,
    cash_max: float = 1.0,
    initial_capital: float = 1_000_000,
) -> TaskRequest:
    as_of_date = _parse_date(as_of, "研究基准日") if as_of else date.today()
    validation_end_date = (
        _parse_date(validation_end, "验证窗口结束日") if validation_end else as_of_date
    )
    validation_start_date = (
        _parse_date(validation_start, "验证窗口开始日")
        if validation_start
        else validation_end_date - timedelta(days=29)
    )
    fit_end_date = (
        _parse_date(fit_end, "拟合窗口结束日")
        if fit_end
        else validation_start_date - timedelta(days=1)
    )
    fit_start_date = (
        _parse_date(fit_start, "拟合窗口开始日")
        if fit_start
        else fit_end_date - timedelta(days=59)
    )
    symbols = [item.strip() for item in re.split(r"[,，]", universe) if item.strip()]
    resolved_initial_capital = (
        available_capital if available_capital is not None else initial_capital
    )
    return TaskRequest(
        task_mode=task_mode,
        target_fund_code=(
            (fund_code.strip() or None) if task_mode == "fund_shadow" else None
        ),
        target_fund_name=(
            fund_name.strip()
            if task_mode == "fund_shadow" and fund_name and fund_name.strip()
            else None
        ),
        reference_fund_code=(
            reference_fund_code.strip()
            if task_mode == "portfolio_build"
            and reference_fund_code
            and reference_fund_code.strip()
            else None
        ),
        universe=symbols,
        strategy_template=strategy_template,
        investment_scope=investment_scope,
        available_capital=available_capital,
        volatility_tolerance=volatility_tolerance,
        investment_notes=investment_notes,
        user_request_text=(
            user_request_text.strip() if user_request_text and user_request_text.strip() else None
        ),
        as_of=as_of_date,
        fit_window=DateWindow(start=fit_start_date, end=fit_end_date),
        validation_window=DateWindow(
            start=validation_start_date,
            end=validation_end_date,
        ),
        monitor_start=(
            _parse_date(monitor_start, "监测开始日")
            if monitor_start
            else _next_weekday(as_of_date)
        ),
        lookback_trading_days=lookback_trading_days,
        max_stock_weight=max_stock_weight,
        cash_range=(cash_min, cash_max),
        initial_capital=resolved_initial_capital,
    )


def _parse_symbol_list(value: str) -> list[str]:
    return [item.strip() for item in re.split(r"[,，]", value) if item.strip()]


def _parse_optional_capital(value: str) -> float | None:
    text = value.strip().replace(",", "").replace("，", "")
    if not text:
        return None
    multiplier = 1.0
    if text.endswith("亿"):
        multiplier = 100_000_000.0
        text = text[:-1]
    elif text.endswith("万"):
        multiplier = 10_000.0
        text = text[:-1]
    number = float(text) * multiplier
    if number <= 0:
        raise ValueError("可用资金必须大于 0")
    return number


def _validate_reference_fund(fund_code: str, work_dir: Path) -> dict[str, Any]:
    provider = _build_data_provider(work_dir)
    return provider.resolve_public_fund(fund_code)


def _build_real_engine(store: SQLiteStore, work_dir: Path) -> Any:
    from fund_shadow.llm import LLMConfig, OpenAICompatibleClient
    from fund_shadow.quant import DeterministicQuantEngine
    from fund_shadow.sandbox import SubprocessSandbox
    from fund_shadow.orchestrator import WorkflowEngine

    work_dir.mkdir(parents=True, exist_ok=True)
    config = LLMConfig.from_env()
    llm = OpenAICompatibleClient(config, store)
    data_provider = _build_data_provider(
        work_dir,
        progress_callback=lambda message: console.print(f"[dim]{message}[/dim]"),
    )
    sandbox = SubprocessSandbox(
        work_dir=work_dir / "sandbox",
        timeout_seconds=float(os.environ.get("SANDBOX_TIMEOUT_SECONDS", "20")),
    )
    quant_engine = DeterministicQuantEngine(sandbox)
    return WorkflowEngine(
        store,
        llm,
        data_provider,
        quant_engine,
        VirtualPortfolioLedger(store),
        MarkdownReportWriter(store),
        prompt_root=Path("prompts/mvp"),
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


def build_demo_engine(store: SQLiteStore, work_dir: Path) -> Any:
    from fund_shadow.demo import build_demo_engine as factory

    return factory(store, work_dir)


def _print_run(run: ResearchRun) -> None:
    table = Table(title="研究运行", show_header=False)
    table.add_column("字段", style="cyan")
    table.add_column("值")
    table.add_row("运行 ID", run.run_id)
    table.add_row("状态", run.status)
    table.add_row("当前阶段", run.current_stage)
    table.add_row("基准日", run.request.as_of.isoformat())
    table.add_row("冻结版本", run.version_id or "尚未生成")
    if run.error:
        table.add_row("错误", _secret_safe(run.error))
    console.print(table)


def _version_table(versions: list[PortfolioVersion]) -> Table:
    table = Table(title="冻结组合版本")
    table.add_column("版本 ID", style="cyan")
    table.add_column("运行 ID")
    table.add_column("候选 ID")
    table.add_column("基准日")
    table.add_column("拟合 RMSE", justify="right")
    table.add_column("验证 RMSE", justify="right")
    table.add_column("状态")
    for version in versions:
        table.add_row(
            version.version_id,
            version.run_id,
            version.candidate_id,
            version.as_of.isoformat(),
            _number(version.metrics.fit_rmse),
            _number(version.metrics.validation_rmse),
            version.status,
        )
    return table


def _number(value: float | None) -> str:
    return "—" if value is None else f"{value:.6f}"


def _print_version_detail(version: PortfolioVersion) -> None:
    console.print(_version_table([version]))
    weights = Table(title=f"冻结权重：{version.version_id}")
    weights.add_column("类别")
    weights.add_column("代码")
    weights.add_column("权重", justify="right")
    for category, items in (
        ("股票", version.stock_weights),
        ("代理", version.proxy_weights),
    ):
        for symbol, weight in items.items():
            weights.add_row(category, symbol, f"{weight:.4%}")
    weights.add_row("现金", "CASH", f"{version.cash_weight:.4%}")
    console.print(weights)


def _print_monitor(metrics: DailyMonitorMetrics) -> None:
    table = Table(title="日频监测结果", show_header=False)
    table.add_column("字段", style="cyan")
    table.add_column("值")
    table.add_row("监测 ID", metrics.monitor_id)
    table.add_row("版本 ID", metrics.version_id)
    table.add_row("监测日", metrics.monitor_date.isoformat())
    table.add_row("基金收益", f"{metrics.fund_return:.4%}")
    table.add_row("影子收益", f"{metrics.shadow_return:.4%}")
    table.add_row("当日残差", f"{metrics.residual:.4%}")
    table.add_row("累计残差", f"{metrics.cumulative_residual:.4%}")
    table.add_row("预警", metrics.alert_level)
    console.print(table)
    if metrics.contributions:
        contributions = Table(title="残差贡献")
        contributions.add_column("代码")
        contributions.add_column("贡献", justify="right")
        for symbol, contribution in sorted(metrics.contributions.items()):
            contributions.add_row(symbol, f"{contribution:.6%}")
        console.print(contributions)


def _print_reports(reports: list[ReportArtifact]) -> None:
    if not reports:
        console.print("[yellow]尚未生成报告文件。[/yellow]")
        return
    table = Table(title="生成路径")
    table.add_column("报告 ID", style="cyan")
    table.add_column("类型")
    table.add_column("标题")
    table.add_column("路径")
    for report in reports:
        table.add_row(report.report_id, report.report_type, report.title, report.path)
    console.print(table)


def _execute_research(
    *,
    request: TaskRequest,
    run_id: str | None,
    data_dir: Path,
    work_dir: Path,
) -> ResearchRun:
    with _open_store(data_dir) as store:
        engine = _build_real_engine(store, work_dir)
        run = engine.run_research(request, run_id=run_id)
        _print_run(run)
        if run.version_id:
            _print_version_detail(store.get_version(run.version_id))
        _print_reports(store.list_reports(run.run_id))
        if run.status != "completed":
            raise typer.Exit(code=2)
        return run


def _execute_sync(
    *,
    request: TaskRequest,
    data_dir: Path,
    work_dir: Path,
) -> Any:
    provider = _build_data_provider(
        work_dir,
        progress_callback=lambda message: console.print(f"[dim]{message}[/dim]"),
    )
    snapshot = provider.build_snapshot(request)
    price_symbols = len({bar.symbol for bar in snapshot.stock_prices})
    provenance = next(
        (
            check.detail
            for check in snapshot.quality.checks
            if check.name == "data_source_provenance"
        ),
        "—",
    )
    table = Table(title="数据预取结果", show_header=False)
    table.add_column("字段", style="cyan")
    table.add_column("值")
    table.add_row("任务模式", snapshot.task_mode)
    table.add_row("基准日", snapshot.as_of.isoformat())
    table.add_row("披露持仓", str(len(snapshot.holdings)))
    table.add_row("股票数量", str(price_symbols))
    table.add_row("行情记录", str(len(snapshot.stock_prices)))
    table.add_row("净值记录", str(len(snapshot.fund_nav)))
    table.add_row("覆盖率", f"{snapshot.quality.coverage:.4f}")
    table.add_row("数据来源", snapshot.source)
    table.add_row("来源明细", provenance)
    console.print(table)
    for warning in snapshot.quality.warnings:
        console.print(f"[yellow]提示：[/yellow]{warning}")
    if not snapshot.quality.eligible:
        raise RuntimeError(
            "数据快照不可用："
            + "；".join(snapshot.quality.blockers or ["覆盖率为 0"])
        )
    console.print(
        Panel(
            f"缓存目录：{provider.cache_dir}\n"
            "后续 research 与 monitor 会优先复用本次缓存。",
            title="数据预取完成",
        )
    )
    return snapshot


def _execute_versions(run_id: str | None, data_dir: Path) -> None:
    with _open_store(data_dir) as store:
        versions = store.list_versions(run_id or None)
        versions.sort(key=lambda item: item.frozen_at, reverse=True)
        if not versions:
            console.print("[yellow]没有找到冻结组合版本。[/yellow]")
            return
        console.print(_version_table(versions))
        for version in versions:
            console.print(f"完整版本 ID：{version.version_id}")


def _execute_audits(run_id: str | None, data_dir: Path) -> None:
    with _open_store(data_dir) as store:
        audits = store.list_audits(run_id or None)
        if not audits:
            console.print("[yellow]没有找到审计记录。[/yellow]")
            return
        table = Table(title="审计复盘")
        table.add_column("审计 ID", style="cyan")
        table.add_column("运行 ID")
        table.add_column("角色")
        table.add_column("阶段")
        table.add_column("尝试", justify="right")
        table.add_column("修复", justify="right")
        table.add_column("状态")
        table.add_column("校验错误")
        for audit in audits:
            table.add_row(
                audit.audit_id,
                audit.run_id,
                audit.agent,
                audit.stage,
                str(audit.attempt),
                str(audit.repair_count),
                audit.status,
                "；".join(audit.validation_errors) or "—",
            )
        console.print(table)


@app.callback(invoke_without_command=True)
def main(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        _interactive_menu()


@app.command("configure")
@_handle_errors
def configure(
    env_file: Path = typer.Option(Path(".env"), "--env-file", help="配置文件路径"),
) -> None:
    """交互配置 OpenAI 兼容接口，密钥输入和输出均不回显。"""
    env_path = env_file.expanduser().resolve()
    existing = dict(dotenv_values(env_path)) if env_path.exists() else {}
    base_url = Prompt.ask("LLM Base URL", default=existing.get("LLM_BASE_URL") or "")
    model = Prompt.ask("LLM 模型", default=existing.get("LLM_MODEL") or "")
    api_key = Prompt.ask(
        "LLM API Key（留空保留原值）",
        password=True,
        default="",
        show_default=False,
    )
    effective_key = api_key or existing.get("LLM_API_KEY") or ""
    if not base_url.strip() or not model.strip() or not effective_key.strip():
        raise ValueError("Base URL、模型和 API Key 均不能为空")
    merge_system = Prompt.ask(
        "端点不支持 system 角色时合并到 user（true/false）",
        default=existing.get("LLM_MERGE_SYSTEM") or "false",
        choices=["true", "false"],
    )
    timeout = Prompt.ask(
        "请求超时秒数",
        default=existing.get("LLM_TIMEOUT_SECONDS") or "60",
    )
    retries = Prompt.ask(
        "网络重试次数",
        default=existing.get("LLM_NETWORK_RETRIES") or "2",
    )
    extra_params_text = Prompt.ask(
        "额外请求参数（JSON 对象）",
        default=existing.get("LLM_EXTRA_PARAMS") or "{}",
    )
    extra_params = json.loads(extra_params_text)
    if not isinstance(extra_params, dict):
        raise ValueError("额外请求参数必须是 JSON 对象")
    float(timeout)
    if int(retries) < 0:
        raise ValueError("网络重试次数不能小于 0")

    values = {
        "LLM_BASE_URL": base_url.strip(),
        "LLM_MODEL": model.strip(),
        "LLM_API_KEY": effective_key,
        "LLM_MERGE_SYSTEM": merge_system,
        "LLM_TIMEOUT_SECONDS": timeout,
        "LLM_NETWORK_RETRIES": retries,
        "LLM_EXTRA_PARAMS": json.dumps(extra_params, ensure_ascii=False),
        "FUND_SHADOW_DATA_DIR": existing.get("FUND_SHADOW_DATA_DIR") or "./var",
        "AKSHARE_CACHE_HOURS": existing.get("AKSHARE_CACHE_HOURS") or "24",
        "AKSHARE_MONITOR_CACHE_HOURS": existing.get("AKSHARE_MONITOR_CACHE_HOURS") or "6",
        "AKSHARE_REQUEST_INTERVAL_SECONDS": existing.get("AKSHARE_REQUEST_INTERVAL_SECONDS") or "1.5",
        "AKSHARE_MAX_CALLS_PER_MINUTE": existing.get("AKSHARE_MAX_CALLS_PER_MINUTE") or "40",
        "AKSHARE_ENDPOINT_COOLDOWN_SECONDS": existing.get("AKSHARE_ENDPOINT_COOLDOWN_SECONDS") or "300",
        "AKSHARE_KLINE_ENDPOINTS": existing.get("AKSHARE_KLINE_ENDPOINTS") or "eastmoney,sina,tencent",
        "BAOSTOCK_ENABLED": existing.get("BAOSTOCK_ENABLED") or "true",
        "ANCHOR_DAILY_MSE_THRESHOLD": existing.get("ANCHOR_DAILY_MSE_THRESHOLD") or "0.00002",
        "ANCHOR_TOTAL_RETURN_GAP_THRESHOLD": existing.get("ANCHOR_TOTAL_RETURN_GAP_THRESHOLD") or "0.02",
        "SIMULATION_DAILY_MSE_THRESHOLD": existing.get("SIMULATION_DAILY_MSE_THRESHOLD") or "0.00008",
        "SIMULATION_MAX_STOCK_WEIGHT": existing.get("SIMULATION_MAX_STOCK_WEIGHT") or "0.2",
        "SANDBOX_TIMEOUT_SECONDS": existing.get("SANDBOX_TIMEOUT_SECONDS") or "20",
    }
    env_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=env_path.parent,
            prefix=f".{env_path.name}-",
            delete=False,
        ) as temporary:
            temporary_name = temporary.name
            for key, value in values.items():
                escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
                temporary.write(f'{key}="{escaped}"\n')
            temporary.flush()
            os.fsync(temporary.fileno())
        os.chmod(temporary_name, 0o600)
        os.replace(temporary_name, env_path)
        temporary_name = None
    finally:
        if temporary_name is not None:
            Path(temporary_name).unlink(missing_ok=True)
    console.print(Panel(f"配置已保存到 {env_path}\nAPI Key 未显示。", title="配置完成"))


@app.command("research")
@_handle_errors
def research(
    task_mode: str = typer.Option("fund_shadow", "--task-mode", help="fund_shadow 或 portfolio_build"),
    fund_code: str = typer.Option("000001", "--fund-code", help="目标基金代码"),
    fund_name: str | None = typer.Option(None, "--fund-name", help="目标基金名称"),
    universe: str = typer.Option("", "--universe", help="股票池，使用逗号分隔"),
    strategy_template: str | None = typer.Option(None, "--strategy-template", help="组合构建策略模板"),
    as_of: str | None = typer.Option(None, "--as-of", help="研究基准日 YYYY-MM-DD"),
    fit_start: str | None = typer.Option(None, "--fit-start", help="拟合开始日"),
    fit_end: str | None = typer.Option(None, "--fit-end", help="拟合结束日"),
    validation_start: str | None = typer.Option(None, "--validation-start", help="验证开始日"),
    validation_end: str | None = typer.Option(None, "--validation-end", help="验证结束日"),
    monitor_start: str | None = typer.Option(None, "--monitor-start", help="监测开始日"),
    lookback_trading_days: int = typer.Option(90, "--lookback-trading-days", min=20, max=250, help="模拟回看的交易日数"),
    max_stock_weight: float = typer.Option(0.2, "--max-stock-weight", min=0, max=1),
    cash_min: float = typer.Option(0.0, "--cash-min", min=0, max=1),
    cash_max: float = typer.Option(1.0, "--cash-max", min=0, max=1),
    initial_capital: float = typer.Option(1_000_000, "--initial-capital", min=0.01),
    run_id: str | None = typer.Option(None, "--run-id", help="指定研究运行 ID"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="数据库目录"),
    work_dir: Path | None = typer.Option(None, "--work-dir", help="缓存与沙盒目录"),
) -> None:
    """使用真实 LLM 与 AKShare 数据新建研究。"""
    request = _build_request(
        task_mode=task_mode,
        fund_code=fund_code,
        fund_name=fund_name,
        universe=universe,
        strategy_template=strategy_template,
        as_of=as_of,
        fit_start=fit_start,
        fit_end=fit_end,
        validation_start=validation_start,
        validation_end=validation_end,
        monitor_start=monitor_start,
        lookback_trading_days=lookback_trading_days,
        max_stock_weight=max_stock_weight,
        cash_min=cash_min,
        cash_max=cash_max,
        initial_capital=initial_capital,
    )
    selected_data_dir = _data_dir(data_dir)
    _execute_research(
        request=request,
        run_id=run_id,
        data_dir=selected_data_dir,
        work_dir=work_dir or selected_data_dir / "work",
    )


@app.command("advise")
@_handle_errors
def advise(
    user_request_text: str | None = typer.Option(
        None,
        "--request",
        "--intent",
        help="自然语言投资需求，由研究总监解析；未给股票代码时用默认研究股票池",
    ),
    universe: str = typer.Option(
        "", "--universe", help="用户选股范围的可计算股票代码，逗号分隔"
    ),
    reference_fund_code: str | None = typer.Option(
        None, "--reference-fund-code", help="可选：想要模仿的公募基金代码"
    ),
    strategy_template: str | None = typer.Option(
        None, "--strategy-template", help="选股方式/策略说明"
    ),
    investment_scope: str | None = typer.Option(
        None, "--investment-scope", help="选股范围补充说明"
    ),
    available_capital: float | None = typer.Option(
        None, "--available-capital", min=0.01, help="可用资金；留空默认按 8 只构建"
    ),
    volatility_tolerance: str | None = typer.Option(
        None, "--volatility-tolerance", help="可接受的波动说明"
    ),
    investment_notes: str | None = typer.Option(
        None, "--investment-notes", help="其他投资要求"
    ),
    as_of: str | None = typer.Option(None, "--as-of", help="研究基准日 YYYY-MM-DD"),
    fit_start: str | None = typer.Option(None, "--fit-start", help="拟合开始日"),
    fit_end: str | None = typer.Option(None, "--fit-end", help="拟合结束日"),
    validation_start: str | None = typer.Option(None, "--validation-start", help="验证开始日"),
    validation_end: str | None = typer.Option(None, "--validation-end", help="验证结束日"),
    monitor_start: str | None = typer.Option(None, "--monitor-start", help="监测开始日"),
    lookback_trading_days: int = typer.Option(
        90, "--lookback-trading-days", min=20, max=250, help="模拟回看的交易日数"
    ),
    max_stock_weight: float = typer.Option(0.2, "--max-stock-weight", min=0, max=1),
    cash_min: float = typer.Option(0.0, "--cash-min", min=0, max=1),
    cash_max: float = typer.Option(1.0, "--cash-max", min=0, max=1),
    initial_capital: float = typer.Option(
        1_000_000, "--initial-capital", min=0.01
    ),
    run_id: str | None = typer.Option(None, "--run-id", help="指定研究运行 ID"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="数据库目录"),
    work_dir: Path | None = typer.Option(None, "--work-dir", help="缓存与沙盒目录"),
) -> None:
    """自主策略研究：按投资意向构建组合，可选模仿一只公募基金。"""
    symbols = _parse_symbol_list(universe)
    if not symbols and not reference_fund_code and not (user_request_text or "").strip():
        raise ValueError(
            "自主策略研究必须提供 --universe 股票代码、--reference-fund-code，"
            "或通过 --request 提供自然语言需求"
        )
    selected_data_dir = _data_dir(data_dir)
    selected_work_dir = work_dir or selected_data_dir / "work"
    if reference_fund_code:
        profile = _validate_reference_fund(
            reference_fund_code, selected_work_dir
        )
        console.print(
            f"[cyan]参考基金校验通过：[/cyan]"
            f"{reference_fund_code} {profile.get('fund_name')}"
        )
    request = _build_request(
        task_mode="portfolio_build",
        fund_code="",
        reference_fund_code=reference_fund_code,
        universe=universe,
        strategy_template=strategy_template,
        investment_scope=investment_scope,
        available_capital=available_capital,
        volatility_tolerance=volatility_tolerance,
        investment_notes=investment_notes,
        user_request_text=user_request_text,
        as_of=as_of,
        fit_start=fit_start,
        fit_end=fit_end,
        validation_start=validation_start,
        validation_end=validation_end,
        monitor_start=monitor_start,
        lookback_trading_days=lookback_trading_days,
        max_stock_weight=max_stock_weight,
        cash_min=cash_min,
        cash_max=cash_max,
        initial_capital=initial_capital,
    )
    _execute_research(
        request=request,
        run_id=run_id,
        data_dir=selected_data_dir,
        work_dir=selected_work_dir,
    )


@app.command("sync")
@_handle_errors
def sync(
    task_mode: str = typer.Option("fund_shadow", "--task-mode", help="fund_shadow 或 portfolio_build"),
    fund_code: str = typer.Option("000001", "--fund-code", help="目标基金代码"),
    fund_name: str | None = typer.Option(None, "--fund-name", help="目标基金名称"),
    universe: str = typer.Option("", "--universe", help="股票池，使用逗号分隔"),
    strategy_template: str | None = typer.Option(None, "--strategy-template", help="组合构建策略模板"),
    as_of: str | None = typer.Option(None, "--as-of", help="研究基准日 YYYY-MM-DD"),
    fit_start: str | None = typer.Option(None, "--fit-start", help="拟合开始日"),
    fit_end: str | None = typer.Option(None, "--fit-end", help="拟合结束日"),
    validation_start: str | None = typer.Option(None, "--validation-start", help="验证开始日"),
    validation_end: str | None = typer.Option(None, "--validation-end", help="验证结束日"),
    monitor_start: str | None = typer.Option(None, "--monitor-start", help="监测开始日"),
    lookback_trading_days: int = typer.Option(90, "--lookback-trading-days", min=20, max=250, help="模拟回看的交易日数"),
    max_stock_weight: float = typer.Option(0.2, "--max-stock-weight", min=0, max=1),
    cash_min: float = typer.Option(0.0, "--cash-min", min=0, max=1),
    cash_max: float = typer.Option(1.0, "--cash-max", min=0, max=1),
    initial_capital: float = typer.Option(1_000_000, "--initial-capital", min=0.01),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="数据库目录"),
    work_dir: Path | None = typer.Option(None, "--work-dir", help="缓存与沙盒目录"),
) -> None:
    """预取并缓存真实行情、净值和披露数据，不调用 LLM，不写入研究数据库。"""
    request = _build_request(
        task_mode=task_mode,
        fund_code=fund_code,
        fund_name=fund_name,
        universe=universe,
        strategy_template=strategy_template,
        as_of=as_of,
        fit_start=fit_start,
        fit_end=fit_end,
        validation_start=validation_start,
        validation_end=validation_end,
        monitor_start=monitor_start,
        lookback_trading_days=lookback_trading_days,
        max_stock_weight=max_stock_weight,
        cash_min=cash_min,
        cash_max=cash_max,
        initial_capital=initial_capital,
    )
    selected_data_dir = _data_dir(data_dir)
    _execute_sync(
        request=request,
        data_dir=selected_data_dir,
        work_dir=work_dir or selected_data_dir / "work",
    )


@app.command("monitor")
@_handle_errors
def monitor(
    version_id: str = typer.Option(..., "--version-id", help="冻结组合版本 ID"),
    monitor_date: str | None = typer.Option(None, "--date", help="监测日 YYYY-MM-DD，默认今天"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="数据库目录"),
    work_dir: Path | None = typer.Option(None, "--work-dir", help="缓存与沙盒目录"),
) -> None:
    """对已冻结组合执行一次日频监测，不调整权重。"""
    selected_data_dir = _data_dir(data_dir)
    selected_date = _parse_date(monitor_date, "监测日") if monitor_date else date.today()
    with _open_store(selected_data_dir) as store:
        engine = _build_real_engine(store, work_dir or selected_data_dir / "work")
        metrics = engine.run_daily_monitor(version_id, selected_date)
        _print_monitor(metrics)
        version = store.get_version(version_id)
        _print_reports(store.list_reports(version.run_id))


@app.command("versions")
@_handle_errors
def versions(
    run_id: str | None = typer.Option(None, "--run-id", help="按研究运行 ID 筛选"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="数据库目录"),
) -> None:
    """查看冻结组合及其确定性指标。"""
    _execute_versions(run_id, _data_dir(data_dir))


@app.command("audits")
@_handle_errors
def audits(
    run_id: str | None = typer.Option(None, "--run-id", help="按研究运行 ID 筛选"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="数据库目录"),
) -> None:
    """查看各角色调用、校验和修复记录。"""
    _execute_audits(run_id, _data_dir(data_dir))


@app.command("web")
@_handle_errors
def web(
    host: str = typer.Option("127.0.0.1", "--host", help="监听地址，默认仅本机可访问"),
    port: int = typer.Option(8765, "--port", min=1, max=65535, help="监听端口"),
    data_dir: Path | None = typer.Option(None, "--data-dir", help="研究库数据库目录"),
    demo_data_dir: Path | None = typer.Option(
        None, "--demo-data-dir", help="离线演示库数据库目录"
    ),
    static_dir: Path | None = typer.Option(
        None, "--static-dir", help="前端静态文件目录（默认 web/）"
    ),
    open_browser: bool = typer.Option(
        False, "--open", help="启动后自动打开默认浏览器"
    ),
) -> None:
    """启动本地 Web 交互工作台：基金研究、策略建议、版本、监测与报告。"""
    from fund_shadow.web import serve

    serve(
        host=host,
        port=port,
        data_dir=data_dir,
        demo_data_dir=demo_data_dir,
        static_dir=static_dir,
        open_browser=open_browser,
    )


@app.command("smoke")
@_handle_errors
def smoke(
    fund_code: str = typer.Option("000001", "--fund-code", help="演示目标基金代码"),
    as_of: str | None = typer.Option(None, "--as-of", help="演示研究基准日"),
    monitor_date: str | None = typer.Option(None, "--monitor-date", help="指定监测日"),
    initial_capital: float = typer.Option(1_000_000, "--initial-capital", min=0.01),
    run_id: str | None = typer.Option(None, "--run-id", help="指定演示运行 ID"),
    data_dir: Path = typer.Option(Path("./var/smoke"), "--data-dir", help="演示数据库目录"),
    work_dir: Path | None = typer.Option(None, "--work-dir", help="演示工作目录"),
) -> None:
    """用确定性演示引擎完成研究冻结及下一交易日监测。"""
    request = _build_request(
        fund_code=fund_code,
        as_of=as_of,
        initial_capital=initial_capital,
    )
    selected_work_dir = work_dir or data_dir / "work"
    with _open_store(data_dir, "fund_shadow.db") as store:
        engine = build_demo_engine(store, selected_work_dir)
        run = engine.run_research(request, run_id=run_id)
        _print_run(run)
        if run.status != "completed" or not run.version_id:
            raise RuntimeError("演示研究未完成或未生成冻结版本")
        version = store.get_version(run.version_id)
        _print_version_detail(version)
        selected_monitor_date = (
            _parse_date(monitor_date, "监测日")
            if monitor_date
            else _next_weekday(version.as_of)
        )
        metrics = engine.run_daily_monitor(version.version_id, selected_monitor_date)
        _print_monitor(metrics)
        reports = store.list_reports(run.run_id)
        _print_reports(reports)
        if not reports:
            raise RuntimeError("演示流程未生成 Markdown 报告")
        console.print(
            Panel(
                f"数据库：{Path(data_dir).expanduser().resolve() / 'fund_shadow.db'}\n"
                f"工作目录：{selected_work_dir.expanduser().resolve()}",
                title="演示完成",
            )
        )


def _prompt_optional_capital(label: str) -> float | None:
    while True:
        raw = Prompt.ask(label, default="")
        try:
            return _parse_optional_capital(raw)
        except (TypeError, ValueError):
            console.print("[red]请输入正数、带“万/亿”单位的金额，或留空。[/red]")


def _interactive_autonomous_research() -> None:
    """一次性收集自然语言投资需求，由研究总监解析后运行自主策略研究。"""
    console.print(
        Panel(
            "请一次性用自然语言描述您的投资需求，系统会交由研究总监解析核心意图、"
            "条件与歧义，不需要逐项填写。\n\n"
            "建议尽量包含以下方向：\n"
            "  1. 投资范围：股票代码，或行业/主题偏好；\n"
            "  2. 选股方式：例如均衡分散、低波动、动量、价值、质量；\n"
            "  3. 可用资金：例如 50 万元，未提供时默认最多 8 只；\n"
            "  4. 可接受波动：例如低波动、年化波动不超过 15%；\n"
            "  5. 持有数量/单票上限：例如最多 10 只、单票不超过 15%；\n"
            "  6. 是否模仿公募基金：若需要请写 6 位基金代码，例如“参考基金 000039”；\n"
            "  7. 其他约束：例如排除 ST、截至某个研究基准日。\n\n"
            "示例：我想用 50 万元投资银行和消费行业，偏好低波动、均衡分散，"
            "最多持有 10 只，单票不超过 15%，不模仿基金。\n\n"
            "没有参考基金时，将由量化研究研究员通过因子挖掘构建组合；"
            "指定参考基金时保持研究员 2/3 流程。",
            title="自主策略研究",
        )
    )
    raw_request = ""
    while not raw_request.strip():
        raw_request = Prompt.ask(
            "请描述您的投资需求（可直接粘贴完整句子或短句）",
            default="",
        )
        if not raw_request.strip():
            console.print("[yellow]请输入至少一句投资需求。[/yellow]")
    selected_data_dir = _data_dir()
    selected_work_dir = selected_data_dir / "work"
    request = _build_request(
        task_mode="portfolio_build",
        fund_code="",
        reference_fund_code=None,
        universe="",
        user_request_text=raw_request.strip(),
        as_of=None,
    )
    _execute_research(
        request=request,
        run_id=None,
        data_dir=selected_data_dir,
        work_dir=selected_work_dir,
    )


def _interactive_menu() -> None:
    console.print(
        Panel(
            "1. 配置向导\n"
            "2. 基金影子研究\n"
            "3. 自主策略研究\n"
            "4. 查看冻结组合\n"
            "5. 日频监测\n"
            "6. 审计复盘\n"
            "7. 数据预取\n"
            "0. 退出",
            title="基金研究与自主策略建议系统",
        )
    )
    while True:
        choice = Prompt.ask(
            "请选择",
            choices=["0", "1", "2", "3", "4", "5", "6", "7"],
            default="0",
        )
        try:
            if choice == "0":
                return
            if choice == "1":
                configure(Path(".env"))
            elif choice == "2":
                fund_code = Prompt.ask("目标基金代码", default="000001")
                as_of = Prompt.ask("研究基准日（留空为今天）", default="")
                request = _build_request(fund_code=fund_code, as_of=as_of or None)
                selected_data_dir = _data_dir()
                _execute_research(
                    request=request,
                    run_id=None,
                    data_dir=selected_data_dir,
                    work_dir=selected_data_dir / "work",
                )
            elif choice == "3":
                _interactive_autonomous_research()
            elif choice == "4":
                run_id = Prompt.ask("运行 ID（留空查看全部）", default="")
                _execute_versions(run_id or None, _data_dir())
            elif choice == "5":
                version_id = Prompt.ask("冻结版本 ID")
                monitor_date = Prompt.ask("监测日（留空为今天）", default="")
                selected_data_dir = _data_dir()
                with _open_store(selected_data_dir) as store:
                    engine = _build_real_engine(store, selected_data_dir / "work")
                    metrics = engine.run_daily_monitor(
                        version_id,
                        _parse_date(monitor_date, "监测日") if monitor_date else date.today(),
                    )
                    _print_monitor(metrics)
            elif choice == "6":
                run_id = Prompt.ask("运行 ID（留空查看全部）", default="")
                _execute_audits(run_id or None, _data_dir())
            elif choice == "7":
                fund_code = Prompt.ask("目标基金代码", default="000001")
                as_of = Prompt.ask("研究基准日（留空为今天）", default="")
                request = _build_request(fund_code=fund_code, as_of=as_of or None)
                selected_data_dir = _data_dir()
                _execute_sync(
                    request=request,
                    data_dir=selected_data_dir,
                    work_dir=selected_data_dir / "work",
                )
        except typer.Exit:
            continue
        except Exception as exc:
            _user_error(exc)
