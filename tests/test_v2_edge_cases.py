"""2.0 升级边界测试：自然语言入口、单次交互、图表附件与默认数据缺口。

本文件只依赖公开接口与轻量 fake/fixture，不修改既有测试和测试数据。
"""

from __future__ import annotations

import csv
import re
from datetime import date, timedelta
from html import unescape
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from rich.prompt import Prompt
from typer.testing import CliRunner

from fund_shadow import cli
from fund_shadow.data import AKShareDataProvider, DataUnavailableError
from fund_shadow.demo import DEMO_SYMBOLS, DEMO_WEIGHTS, DemoFixtureDataProvider
from fund_shadow.ledger import VirtualPortfolioLedger
from fund_shadow.mock_llm import MockLLM
from fund_shadow.orchestrator import WorkflowEngine
from fund_shadow.quant import DeterministicQuantEngine
from fund_shadow.reporting import MarkdownReportWriter
from fund_shadow.sandbox import SubprocessSandbox
from fund_shadow.schemas import (
    DateWindow,
    DisclosedHolding,
    PortfolioCandidate,
    QualityCheck,
    Snapshot,
    TaskRequest,
)
from fund_shadow.storage import SQLiteStore
from fund_shadow.visualization import build_advice_visualization


AS_OF = date(2026, 12, 18)
FIT_WINDOW = DateWindow(start=date(2026, 9, 20), end=date(2026, 11, 18))
VALIDATION_WINDOW = DateWindow(start=date(2026, 11, 19), end=AS_OF)
PROMPT_ROOT = Path(__file__).resolve().parents[1] / "prompts" / "mvp"

NL_ADVICE_REQUEST = (
    "我想用50万元投资银行和消费行业，偏好低波动、分散，"
    "最多10只，单票不超过15%，不模仿基金，截至2026-12-18。"
)
NO_REFERENCE_FLOW_TEXT = (
    "我想用50万元投资制造业与金融业，偏好低波动、分散，不模仿基金。"
)
REFERENCE_FLOW_TEXT = (
    "想模仿公募基金000039的风格，可用资金50万元，均衡分散，可接受中等波动。"
)
DEFAULT_POOL_TEXT = "我想用50万元投资金融业，偏好低波动、分散，不模仿基金。"


# ---------------------------------------------------------------------------
# CLI / 交互式辅助
# ---------------------------------------------------------------------------


def _capture_execute_research(
    monkeypatch: pytest.MonkeyPatch,
) -> list[TaskRequest]:
    captured: list[TaskRequest] = []

    def fake_execute_research(**kwargs: Any) -> None:
        captured.append(kwargs["request"])

    monkeypatch.setattr(cli, "_execute_research", fake_execute_research)
    return captured


def _install_prompt_answers(
    monkeypatch: pytest.MonkeyPatch,
    answers: list[str],
) -> list[str]:
    iterator = iter(answers)
    prompts: list[str] = []

    def fake_ask(prompt: str, **kwargs: Any) -> str:
        prompts.append(str(prompt))
        return next(iterator)

    monkeypatch.setattr(Prompt, "ask", fake_ask)
    return prompts


def _cli_output(result: Any) -> str:
    # 不同 Click 版本对 stderr 的合并方式不同，两处都检查。
    return (getattr(result, "output", "") or "") + (
        getattr(result, "stderr", "") or ""
    )


# ---------------------------------------------------------------------------
# 轻量数据源 fixture（不访问网络）
# ---------------------------------------------------------------------------


class NoReferenceAdviceProvider(DemoFixtureDataProvider):
    """无参考基金的轻量 fixture：显式用户池、默认中证500与确定性行情。"""

    def build_snapshot(self, request: TaskRequest) -> Snapshot:
        snapshot = super().build_snapshot(request)
        return snapshot.model_copy(
            update={
                "user_universe": list(request.universe),
                "target_fund_name": None,
                "benchmark_index_reason": "未提供参考基金，按规则默认使用中证500。",
            }
        )


class ReferenceAdviceProvider(DemoFixtureDataProvider):
    """参考基金 fixture：提供完整持仓和净值，触发研究员2/3与偏离图。"""

    def build_snapshot(self, request: TaskRequest) -> Snapshot:
        snapshot = super().build_snapshot(request)
        report_date = request.as_of - timedelta(days=100)
        availability_date = request.as_of - timedelta(days=70)
        holdings = [
            DisclosedHolding(
                symbol=symbol,
                name=f"演示股票{index + 1}",
                weight=weight,
                report_date=report_date,
                availability_date=availability_date,
                report_id="DEMO-REFERENCE-REPORT",
            )
            for index, (symbol, weight) in enumerate(
                zip(DEMO_SYMBOLS, DEMO_WEIGHTS, strict=True)
            )
        ]
        return snapshot.model_copy(
            update={
                "reference_fund_code": request.reference_fund_code,
                "reference_fund_name": "演示参考基金",
                "target_fund_name": None,
                "user_universe": list(request.universe),
                "holdings": holdings,
                "latest_quarterly_holdings": holdings,
                "complete_report_kind": "interim",
                "complete_report_id": "DEMO-REFERENCE-REPORT",
                "complete_report_availability_date": availability_date,
                "latest_quarterly_report_id": "DEMO-REFERENCE-REPORT",
                "benchmark_index_reason": (
                    "演示混合基金未披露跟踪指数，按规则默认使用中证500。"
                ),
            }
        )


class MissingBenchmarkAdviceProvider(NoReferenceAdviceProvider):
    """基准指数行情获取失败：快照保留基准配置但无收盘序列，并显式 warning。"""

    def build_snapshot(self, request: TaskRequest) -> Snapshot:
        snapshot = super().build_snapshot(request)
        checks = [
            check
            for check in snapshot.quality.checks
            if check.name != "benchmark_index"
        ]
        checks.append(
            QualityCheck(
                name="benchmark_index",
                status="warn",
                detail=(
                    "基准指数：中证500（000905）；未取得指数收盘序列，"
                    "报告无法展示基准比较"
                ),
            )
        )
        return snapshot.model_copy(
            update={
                "benchmark_index_source": None,
                "benchmark_index_prices": [],
                "quality": snapshot.quality.model_copy(
                    update={
                        "checks": checks,
                        "warnings": [
                            *snapshot.quality.warnings,
                            "基准指数 中证500 行情获取失败：模拟指数接口不可用",
                        ],
                    }
                ),
            }
        )


def _build_advice_engine(
    tmp_path: Path,
    provider: DemoFixtureDataProvider,
) -> tuple[SQLiteStore, WorkflowEngine]:
    store = SQLiteStore(tmp_path / "edge.db")
    engine = WorkflowEngine(
        store,
        MockLLM(),
        provider,
        DeterministicQuantEngine(SubprocessSandbox(tmp_path / "sandbox")),
        VirtualPortfolioLedger(store),
        MarkdownReportWriter(store),
        prompt_root=PROMPT_ROOT,
    )
    engine.report_dir = tmp_path / "reports"
    return store, engine


def _no_reference_request() -> TaskRequest:
    return TaskRequest(
        task_mode="portfolio_build",
        universe=list(DEMO_SYMBOLS),
        user_request_text=NO_REFERENCE_FLOW_TEXT,
        as_of=AS_OF,
        fit_window=FIT_WINDOW,
        validation_window=VALIDATION_WINDOW,
        lookback_trading_days=90,
    )


def _reference_request() -> TaskRequest:
    return TaskRequest(
        task_mode="portfolio_build",
        reference_fund_code="000039",
        universe=list(DEMO_SYMBOLS),
        user_request_text=REFERENCE_FLOW_TEXT,
        as_of=AS_OF,
        fit_window=FIT_WINDOW,
        validation_window=VALIDATION_WINDOW,
        lookback_trading_days=90,
    )


def _natural_language_only_request(text: str) -> TaskRequest:
    return TaskRequest(
        task_mode="portfolio_build",
        user_request_text=text,
        as_of=AS_OF,
        fit_window=FIT_WINDOW,
        validation_window=VALIDATION_WINDOW,
        lookback_trading_days=90,
    )


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _demo_candidate() -> PortfolioCandidate:
    return PortfolioCandidate(
        candidate_id="EDGE-CAND",
        task_mode="portfolio_build",
        stock_weights={
            symbol: weight
            for symbol, weight in zip(DEMO_SYMBOLS, DEMO_WEIGHTS, strict=True)
        },
        cash_weight=0.0,
        rationale="边界测试用确定性组合",
    )


def _legend_collisions(svg: str) -> list[str]:
    """估算图例色块和文字占用的 x 区间，返回同一行内发生重叠的项。"""

    issues: list[str] = []
    swatches = [
        (float(x1), float(y1), float(x2), float(y2))
        for x1, y1, x2, y2 in re.findall(
            r'<line x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="([\d.]+)" '
            r'stroke="#[0-9a-fA-F]+" stroke-width="3"/>',
            svg,
        )
    ]
    for y in sorted(
        {round(y1, 2) for _, y1, _, y2 in swatches if abs(y1 - y2) < 1e-6}
    ):
        spans = sorted(
            (x1, x2) for x1, y1, x2, y2 in swatches if abs(y1 - y) < 1e-6
        )
        for (_, previous_end), (next_start, _) in zip(spans, spans[1:]):
            if previous_end > next_start:
                issues.append(
                    f"y={y:g} 图例色块重叠：前一色块结束 {previous_end:g} "
                    f"> 后一色块开始 {next_start:g}"
                )

    labels = [
        (float(x), float(y), unescape(text))
        for x, y, text in re.findall(
            r'<text class="legend" x="([\d.]+)" y="([\d.]+)"[^>]*>(.*?)</text>',
            svg,
        )
    ]
    for y in sorted({round(y, 2) for _, y, _ in labels}):
        spans: list[tuple[float, float, str]] = []
        for x, label_y, text in labels:
            if abs(label_y - y) >= 1e-6:
                continue
            # SVG 图例字号 12px，中文按 12px、ASCII 按 7px 保守估算。
            estimated_width = sum(
                12.0 if ord(character) > 127 else 7.0 for character in text
            )
            spans.append((x, x + estimated_width, text))
        spans.sort()
        for (_, previous_end, previous_text), (next_start, _, next_text) in zip(
            spans, spans[1:]
        ):
            if previous_end > next_start:
                issues.append(
                    f"y={y:g} 图例文字重叠：{previous_text!r} 结束于 "
                    f"{previous_end:.1f}，{next_text!r} 开始于 {next_start:.1f}"
                )
    return issues


# ---------------------------------------------------------------------------
# 1. advise --request 自然语言入口
# ---------------------------------------------------------------------------


def test_advise_request_accepts_natural_language_without_codes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _capture_execute_research(monkeypatch)

    result = CliRunner().invoke(
        cli.app,
        ["advise", "--request", NL_ADVICE_REQUEST, "--as-of", "2026-12-18"],
    )

    assert result.exit_code == 0, _cli_output(result)
    assert len(captured) == 1
    request = captured[0]
    assert request.task_mode == "portfolio_build"
    assert request.user_request_text == NL_ADVICE_REQUEST
    assert request.universe == []
    assert request.reference_fund_code is None
    assert request.target_fund_code is None
    assert request.as_of == AS_OF
    # CLI 只负责传递原文，不在入口处抢先解析自然语言中的资金/策略/范围。
    assert request.available_capital is None
    assert request.strategy_template is None
    assert request.investment_scope is None
    assert request.volatility_tolerance is None


def test_advise_request_leaves_reference_fund_parsing_to_director(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = "想参考基金 000039 的均衡风格，可用资金50万元，可接受中等波动。"
    captured = _capture_execute_research(monkeypatch)

    result = CliRunner().invoke(
        cli.app,
        ["advise", "--request", text, "--as-of", "2026-12-18"],
    )

    assert result.exit_code == 0, _cli_output(result)
    assert len(captured) == 1
    request = captured[0]
    # 未显式传 --reference-fund-code 时，代码留在原文里交由研究总监解析。
    assert request.reference_fund_code is None
    assert request.universe == []
    assert request.user_request_text == text


def test_advise_with_reference_fund_flag_and_request_preserves_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text = "想参考基金 000039 的风格，可用资金50万元，均衡分散。"
    captured = _capture_execute_research(monkeypatch)
    validations: list[str] = []

    def fake_validate_reference_fund(
        fund_code: str,
        work_dir: Path,
    ) -> dict[str, Any]:
        validations.append(fund_code)
        return {"fund_code": fund_code, "fund_name": "演示基金"}

    monkeypatch.setattr(
        cli, "_validate_reference_fund", fake_validate_reference_fund
    )

    result = CliRunner().invoke(
        cli.app,
        [
            "advise",
            "--request",
            text,
            "--reference-fund-code",
            "000039",
            "--as-of",
            "2026-12-18",
        ],
    )

    assert result.exit_code == 0, _cli_output(result)
    assert validations == ["000039"]
    assert len(captured) == 1
    request = captured[0]
    assert request.reference_fund_code == "000039"
    assert request.universe == []
    assert request.user_request_text == text


@pytest.mark.parametrize(
    "args",
    [
        ["advise"],
        ["advise", "--request", "   ", "--as-of", "2026-12-18"],
    ],
)
def test_advise_rejects_missing_natural_language_request(
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
) -> None:
    captured = _capture_execute_research(monkeypatch)

    result = CliRunner().invoke(cli.app, args)

    assert result.exit_code != 0
    output = _cli_output(result)
    assert "必须提供" in output
    assert "--request" in output
    assert "自然语言需求" in output
    assert captured == []


def test_advise_invalid_reference_fund_blocks_before_research(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _capture_execute_research(monkeypatch)

    def fake_validate_reference_fund(
        fund_code: str,
        work_dir: Path,
    ) -> dict[str, Any]:
        raise DataUnavailableError(
            f"基金代码 {fund_code} 未识别为可查询的公募基金"
        )

    monkeypatch.setattr(
        cli, "_validate_reference_fund", fake_validate_reference_fund
    )

    result = CliRunner().invoke(
        cli.app,
        [
            "advise",
            "--request",
            NL_ADVICE_REQUEST,
            "--reference-fund-code",
            "000000",
            "--as-of",
            "2026-12-18",
        ],
    )

    assert result.exit_code != 0
    assert "未识别为可查询的公募基金" in _cli_output(result)
    assert captured == []


# ---------------------------------------------------------------------------
# 2. 交互式自主策略研究：只问一次自然语言需求
# ---------------------------------------------------------------------------


def test_interactive_autonomous_asks_once_for_natural_language_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_text = (
        "我想用50万元投资银行和消费行业，偏好低波动、分散，"
        "最多10只，单票不超过15%，不模仿基金。"
    )
    prompts = _install_prompt_answers(monkeypatch, [raw_text])
    captured = _capture_execute_research(monkeypatch)

    cli._interactive_autonomous_research()

    assert len(prompts) == 1
    assert "投资需求" in prompts[0]
    assert "股票代码" not in prompts[0]
    assert "基金代码" not in prompts[0]
    assert len(captured) == 1
    request = captured[0]
    assert request.task_mode == "portfolio_build"
    assert request.user_request_text == raw_text
    assert request.universe == []
    assert request.reference_fund_code is None
    assert request.target_fund_code is None
    # 结构化字段留给研究总监从 user_request_text 解析。
    assert request.strategy_template is None
    assert request.investment_scope is None
    assert request.available_capital is None


def test_interactive_autonomous_reprompts_only_for_blank_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_text = (
        "  我想用50万元投资制造业与金融业，偏好低波动、分散，不模仿基金。  "
    )
    prompts = _install_prompt_answers(monkeypatch, ["", "   ", raw_text])
    captured = _capture_execute_research(monkeypatch)

    cli._interactive_autonomous_research()

    # 空输入只重复同一个自然语言问题，不会追加股票代码/资金等逐项提问。
    assert len(prompts) == 3
    assert len(set(prompts)) == 1
    assert "投资需求" in prompts[0]
    assert len(captured) == 1
    assert captured[0].user_request_text == raw_text.strip()
    assert captured[0].universe == []
    assert captured[0].reference_fund_code is None


# ---------------------------------------------------------------------------
# 3. 最终报告附件、默认中证500基准与相对目标基金偏离图
# ---------------------------------------------------------------------------


def test_no_reference_advice_report_has_svg_csv_and_default_csi500(
    tmp_path: Path,
) -> None:
    store, engine = _build_advice_engine(tmp_path, NoReferenceAdviceProvider())
    try:
        run = engine.run_research(
            _no_reference_request(),
            run_id="RUN-EDGE-NO-REF",
        )

        assert run.status == "completed", run.error
        assert run.current_stage == "advice_report"
        snapshot = store.get_snapshot(run.snapshot_id or "")
        assert snapshot.reference_fund_code is None
        assert snapshot.benchmark_index_code == "000905"
        assert snapshot.benchmark_index_name == "中证500"
        assert snapshot.benchmark_index_is_default is True
        assert snapshot.benchmark_index_prices

        reports = store.list_reports(run.run_id)
        assert [item.report_type for item in reports] == ["advice_report"]
        report = reports[0]
        attachments = [Path(path) for path in report.attachments]
        svg_paths = [path for path in attachments if path.suffix == ".svg"]
        csv_paths = [path for path in attachments if path.suffix == ".csv"]
        assert len(svg_paths) == 1
        assert len(csv_paths) == 1
        assert all(path.is_file() for path in attachments)

        svg = svg_paths[0].read_text(encoding="utf-8")
        assert "中证500" in svg
        assert "基准 中证500" in svg
        assert "默认中证500" in svg
        assert "目标基金" not in svg
        assert "相对目标基金累计偏离" not in svg
        assert "默认中证500" in report.markdown
        assert "基准为默认中证500" in report.markdown
        assert svg_paths[0].name in report.markdown

        rows = _read_csv(csv_paths[0])
        assert len(rows) >= 2
        assert list(rows[0]) == [
            "date",
            "portfolio_return",
            "target_fund_return",
            "deviation",
            "benchmark_return",
        ]
        assert [row["date"] for row in rows] == sorted(
            row["date"] for row in rows
        )
        assert all(row["portfolio_return"] != "" for row in rows)
        assert all(row["benchmark_return"] != "" for row in rows)
        assert all(row["target_fund_return"] == "" for row in rows)
        assert all(row["deviation"] == "" for row in rows)
        assert any(float(row["benchmark_return"]) != 0.0 for row in rows)
    finally:
        store.close()


def test_reference_fund_advice_chart_contains_relative_target_deviation(
    tmp_path: Path,
) -> None:
    store, engine = _build_advice_engine(tmp_path, ReferenceAdviceProvider())
    try:
        run = engine.run_research(
            _reference_request(),
            run_id="RUN-EDGE-REF",
        )

        assert run.status == "completed", run.error
        assert run.current_stage == "advice_report"
        snapshot = store.get_snapshot(run.snapshot_id or "")
        assert snapshot.reference_fund_code == "000039"
        assert snapshot.reference_fund_name == "演示参考基金"
        assert snapshot.benchmark_index_code == "000905"
        assert snapshot.benchmark_index_is_default is True

        reports = store.list_reports(run.run_id)
        assert [item.report_type for item in reports] == ["advice_report"]
        report = reports[0]
        attachments = [Path(path) for path in report.attachments]
        svg_paths = [path for path in attachments if path.suffix == ".svg"]
        csv_paths = [path for path in attachments if path.suffix == ".csv"]
        assert len(svg_paths) == 1
        assert len(csv_paths) == 1
        assert all(path.is_file() for path in attachments)

        svg = svg_paths[0].read_text(encoding="utf-8")
        assert "相对目标基金累计偏离" in svg
        assert "相对目标基金累计偏离（组合收益 − 基金收益）" in svg
        assert "累计偏离" in svg
        assert "目标基金 演示参考基金" in svg
        assert "基准 中证500" in svg
        assert svg.count("<polyline") >= 4

        assert "相对目标基金累计偏离" in report.markdown
        assert "演示参考基金" in report.markdown
        assert "默认中证500" in report.markdown

        rows = _read_csv(csv_paths[0])
        assert len(rows) >= 2
        assert all(row["target_fund_return"] != "" for row in rows)
        assert all(row["deviation"] != "" for row in rows)
        assert all(row["benchmark_return"] != "" for row in rows)
        for row in rows:
            portfolio_return = float(row["portfolio_return"])
            target_return = float(row["target_fund_return"])
            deviation = float(row["deviation"])
            assert abs(
                deviation - (portfolio_return - target_return)
            ) < 1e-8
    finally:
        store.close()


def test_advice_chart_legends_do_not_overlap(tmp_path: Path) -> None:
    """图例色块和标签应可读，不能互相覆盖；参考基金图有 3 条曲线。"""

    candidate = _demo_candidate()
    charts = {
        "no_reference": (
            NoReferenceAdviceProvider().build_snapshot(_no_reference_request()),
            tmp_path / "no-reference",
        ),
        "reference": (
            ReferenceAdviceProvider().build_snapshot(_reference_request()),
            tmp_path / "reference",
        ),
    }
    issues: dict[str, list[str]] = {}
    for label, (snapshot, output_dir) in charts.items():
        result = build_advice_visualization(snapshot, candidate, output_dir)
        assert result["ok"] is True, result
        svg = Path(result["chart_path"]).read_text(encoding="utf-8")
        collisions = _legend_collisions(svg)
        if collisions:
            issues[label] = collisions

    assert not issues, (
        "图例布局发生重叠，需修复 visualization._render_svg 的图例排版："
        f"{issues}"
    )


# ---------------------------------------------------------------------------
# 4. 数据层：默认股票池与基准指数缺口
# ---------------------------------------------------------------------------


class _NoConstituentFake:
    """模拟当前 AKShare 版本没有成分股接口。"""


class _FallbackConstituentFake:
    """首选沪深300成分接口失败，备用 index_stock_cons 可用。"""

    def index_stock_cons_csindex(self, **kwargs: Any) -> pd.DataFrame:
        raise RuntimeError("csindex 接口不可用")

    def index_stock_cons(self, **kwargs: Any) -> pd.DataFrame:
        assert kwargs["symbol"] == "000300"
        return pd.DataFrame(
            {
                "股票代码": [
                    "600000.SH",
                    "600036.SH",
                    "600000.SH",
                    "000001",
                ]
            }
        )


class _ExplodingAKShareFake:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"不应调用 AKShare 接口: {name}")


class _MissingIndexFake:
    """默认成分股和个股行情可用，但指数行情接口失败。"""

    def index_stock_cons_csindex(self, **kwargs: Any) -> pd.DataFrame:
        assert kwargs["symbol"] == "000300"
        return pd.DataFrame({"成分券代码": ["600000", "600036", "601166"]})

    def stock_zh_a_hist_em(self, **kwargs: Any) -> pd.DataFrame:
        start = pd.to_datetime(kwargs["start_date"]).date()
        end = pd.to_datetime(kwargs["end_date"]).date()
        days = list(pd.bdate_range(start=start, end=end).date)
        base = {"600000": 10.0, "600036": 20.0, "601166": 15.0}.get(
            str(kwargs["symbol"]),
            10.0,
        )
        return pd.DataFrame(
            {
                "日期": days,
                "收盘": [
                    base * (1.0 + 0.0005 * index)
                    for index in range(len(days))
                ],
            }
        )

    def stock_industry_change_cninfo(self, **kwargs: Any) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "行业门类": ["金融业"],
                "行业大类": ["银行"],
                "行业中类": ["银行"],
                "行业编码": ["J66"],
                "变更日期": [date(2024, 1, 1)],
            }
        )

    def index_zh_a_hist(self, **kwargs: Any) -> pd.DataFrame:
        raise RuntimeError("模拟指数接口不可用")


def _provider(tmp_path: Path, fake: Any) -> AKShareDataProvider:
    provider = AKShareDataProvider(
        tmp_path,
        request_interval_seconds=0,
        enable_baostock=False,
        sleeper=lambda _: None,
    )
    provider._akshare = lambda: fake
    return provider


def _clear_default_universe_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FUND_SHADOW_DEFAULT_UNIVERSE", raising=False)
    monkeypatch.delenv("FUND_SHADOW_DEFAULT_UNIVERSE_SIZE", raising=False)


@pytest.fixture
def missing_index_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Snapshot:
    _clear_default_universe_env(monkeypatch)
    provider = _provider(tmp_path / "missing-index", _MissingIndexFake())
    return provider.build_snapshot(
        _natural_language_only_request(DEFAULT_POOL_TEXT)
    )


def test_missing_default_constituents_raises_actionable_data_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_default_universe_env(monkeypatch)
    provider = _provider(tmp_path / "cache", _NoConstituentFake())
    request = _natural_language_only_request(DEFAULT_POOL_TEXT)

    with pytest.raises(DataUnavailableError) as exc_info:
        provider.build_snapshot(request)

    message = str(exc_info.value)
    assert "无法取得默认沪深300成分股" in message
    assert "FUND_SHADOW_DEFAULT_UNIVERSE" in message


def test_default_universe_falls_back_to_secondary_constituent_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_default_universe_env(monkeypatch)
    provider = _provider(tmp_path / "cache", _FallbackConstituentFake())

    symbols = provider._get_default_universe(AS_OF)

    assert symbols == ["600000", "600036", "000001"]


def test_default_universe_env_override_skips_akshare(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "FUND_SHADOW_DEFAULT_UNIVERSE",
        "600000, 600036,not-a-code, 600000，000001",
    )
    provider = _provider(tmp_path / "cache", _ExplodingAKShareFake())

    symbols = provider._get_default_universe(AS_OF)

    assert symbols == ["600000", "600036", "000001"]


def test_benchmark_index_resolution_mixed_vs_index_funds() -> None:
    code, name, is_default, reason = (
        AKShareDataProvider._resolve_benchmark_index(
            fund_type="混合型-偏股",
            fund_benchmark="75%沪深300指数+25%中债综合指数",
            tracking_index=None,
            fund_name="测试稳健混合基金",
        )
    )
    assert (code, name, is_default) == ("000905", "中证500", True)
    assert "中证500" in reason
    # 没有参考基金时不存在基金画像，不能声称“基金基本信息未显示跟踪指数”。
    assert "基金基本信息" not in reason

    code, name, is_default, reason = (
        AKShareDataProvider._resolve_benchmark_index(
            fund_type="指数型-股票",
            fund_benchmark="中证1000指数收益率",
            tracking_index=None,
            fund_name="测试中证1000ETF",
        )
    )
    assert (code, name, is_default) == ("000852", "中证1000", False)
    assert "中证1000" in reason

    code, name, is_default, reason = (
        AKShareDataProvider._resolve_benchmark_index(
            fund_type="指数型-股票",
            fund_benchmark="某海外指数收益率",
            tracking_index="某海外指数",
            fund_name="测试海外ETF",
        )
    )
    assert (code, name, is_default) == ("000905", "中证500", True)
    assert "中证500" in reason


def test_benchmark_index_defaults_to_csi500_without_reference_fund() -> None:
    code, name, is_default, reason = (
        AKShareDataProvider._resolve_benchmark_index(
            fund_type=None,
            fund_benchmark=None,
            tracking_index=None,
            fund_name=None,
        )
    )

    assert (code, name, is_default) == ("000905", "中证500", True)
    assert "中证500" in reason


def test_missing_benchmark_index_records_warning_and_warn_check(
    missing_index_snapshot: Snapshot,
) -> None:
    snapshot = missing_index_snapshot

    assert snapshot.quality.eligible is True
    assert snapshot.user_universe == ["600000", "600036", "601166"]
    assert snapshot.benchmark_index_code == "000905"
    assert snapshot.benchmark_index_name == "中证500"
    assert snapshot.benchmark_index_is_default is True
    assert snapshot.benchmark_index_prices == []
    assert snapshot.benchmark_index_source is None
    assert "中证500" in (snapshot.benchmark_index_reason or "")
    assert any(
        "基准指数" in warning and "失败" in warning
        for warning in snapshot.quality.warnings
    )
    assert any(
        "股票池" in warning or "默认" in warning
        for warning in snapshot.quality.warnings
    )

    checks = [
        check
        for check in snapshot.quality.checks
        if check.name == "benchmark_index"
    ]
    assert len(checks) == 1
    assert checks[0].status == "warn"
    assert "未取得" in checks[0].detail


def test_visualization_without_benchmark_data_marks_gap_without_fabricating_series(
    missing_index_snapshot: Snapshot,
    tmp_path: Path,
) -> None:
    symbols = list(missing_index_snapshot.user_universe)
    candidate = PortfolioCandidate(
        candidate_id="EDGE-NO-BENCH",
        task_mode="portfolio_build",
        stock_weights={
            symbol: 1.0 / len(symbols) for symbol in symbols
        },
        cash_weight=0.0,
        rationale="缺少基准指数时的可视化边界",
    )

    result = build_advice_visualization(
        missing_index_snapshot,
        candidate,
        tmp_path / "missing-benchmark-chart",
    )

    assert result["ok"] is True
    svg = Path(result["chart_path"]).read_text(encoding="utf-8")
    assert "基准 中证500" not in svg
    assert svg.count("<polyline") == 1
    markdown = result["markdown"]
    assert "基准指数数据未取得" in markdown
    assert "未展示基准比较" in markdown
    rows = _read_csv(Path(result["data_path"]))
    assert rows
    assert all(row["portfolio_return"] != "" for row in rows)
    assert all(row["benchmark_return"] == "" for row in rows)


def test_missing_benchmark_advice_report_does_not_present_none_return(
    tmp_path: Path,
) -> None:
    store, engine = _build_advice_engine(
        tmp_path,
        MissingBenchmarkAdviceProvider(),
    )
    try:
        run = engine.run_research(
            _no_reference_request(),
            run_id="RUN-EDGE-NO-BENCH",
        )

        assert run.status == "completed", run.error
        reports = store.list_reports(run.run_id)
        assert [item.report_type for item in reports] == ["advice_report"]
        markdown = reports[0].markdown

        assert "基准指数数据未取得" in markdown
        assert "未展示基准比较" in markdown
        assert "累计收益率为 None" not in markdown, (
            "基准指数行情缺失时，图表解读仍把 None 当作基准收益率展示；"
            "应明确说明基准数据未取得，而不是输出"
            "“基准 中证500 累计收益率为 None；基准为默认中证500”。"
        )
        assert "基准为默认中证500" not in markdown, (
            "基准行情缺失时不应继续宣称已展示默认中证500基准比较。"
        )
    finally:
        store.close()
