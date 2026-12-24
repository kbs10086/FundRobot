from __future__ import annotations

import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from fund_shadow.data import AKShareDataProvider
from fund_shadow.demo import DEMO_SYMBOLS, DemoFixtureDataProvider
from fund_shadow.ledger import VirtualPortfolioLedger
from fund_shadow.mock_llm import MockLLM
from fund_shadow.orchestrator import WorkflowEngine
from fund_shadow.prompting import PromptRepository
from fund_shadow.quant import DeterministicQuantEngine
from fund_shadow.reporting import MarkdownReportWriter
from fund_shadow.sandbox import SubprocessSandbox
from fund_shadow.schemas import (
    DataQuality,
    DataRequest,
    DateWindow,
    IndexBar,
    PortfolioMetrics,
    PriceBar,
    Snapshot,
    TaskRequest,
)
from fund_shadow.stock_selection import (
    build_stock_selection_plan,
    parse_intent_heuristic,
)
from fund_shadow.storage import SQLiteStore
from fund_shadow.factor_tools import build_factor_research_tool_result
from fund_shadow.risk_tools import analyze_risk


AS_OF = date(2026, 12, 18)


class PortfolioDemoProvider(DemoFixtureDataProvider):
    def build_snapshot(self, request: TaskRequest) -> Snapshot:
        snapshot = super().build_snapshot(request)
        return snapshot.model_copy(
            update={
                "user_universe": list(request.universe),
                "reference_fund_code": request.reference_fund_code,
            }
        )


def portfolio_request(
    *,
    text: str,
    universe: tuple[str, ...] = DEMO_SYMBOLS,
) -> TaskRequest:
    return TaskRequest(
        task_mode="portfolio_build",
        universe=list(universe),
        user_request_text=text,
        as_of=AS_OF,
        fit_window=DateWindow(start=date(2026, 9, 20), end=date(2026, 11, 18)),
        validation_window=DateWindow(start=date(2026, 11, 19), end=AS_OF),
        lookback_trading_days=90,
        available_capital=500_000,
    )


def test_intent_heuristic_extracts_conditions_and_flags_ambiguity():
    intent = parse_intent_heuristic(
        "我想用50万元投资银行和消费行业，偏好低波动、分散，"
        "最多10只，单票不超过15%，不模仿基金，截至2026-12-18。",
        default_as_of=AS_OF,
    )

    assert intent.available_capital == 500_000
    assert intent.investment_scope and "金融业" in intent.investment_scope
    assert intent.selection_method == "低波动"
    assert intent.reference_fund_code is None
    assert intent.constraints["target_holding_count"] == 10
    assert intent.constraints["max_stock_weight"] == 0.15
    assert intent.constraints["no_reference_fund"] is True
    assert intent.as_of == date(2026, 12, 18)
    assert any("未给出具体股票代码" in item for item in intent.ambiguities)
    assert any("消费" in item or "主题" in item for item in intent.ambiguities)


def test_stock_selection_plan_marks_theme_and_valuation_limits():
    provider = PortfolioDemoProvider()
    request = portfolio_request(
        text="我想用50万元投资银行和消费行业，价值选股，最多8只，不模仿基金。",
    )
    snapshot = provider.build_snapshot(request)
    intent = parse_intent_heuristic(request.user_request_text or "", default_as_of=AS_OF)
    plan = build_stock_selection_plan(intent, snapshot, request)

    assert plan.target_holding_count == 8
    assert "value_ep" not in plan.available_fields
    assert any("消费" in item for item in plan.data_limitations)
    assert any(
        condition.field == "valuation" and not condition.executable
        for condition in plan.conditions
    )
    assert any("估值" in item or "价值" in item for item in plan.data_limitations)


def test_quant_role_prompt_loads_stock_selection_and_factor_skills():
    prompt = PromptRepository("prompts/mvp").system_prompt(
        "quant_research_researcher"
    )

    assert "意图到可执行股票筛选条件" in prompt
    assert "因子经济学逻辑设计与 A 股实务因子库" in prompt
    assert "因子显著性、IC 与 ICIR 核心检验规范" in prompt
    assert "因子策略实际选股与调仓执行规范" in prompt
    assert "多因子组合构建、业绩归因与实盘风控实操" in prompt


class FactorStubEngine:
    def evaluate_candidate(self, snapshot, candidate):
        return PortfolioMetrics(
            shadow_total_return=0.05,
            annualized_volatility=0.18,
            max_drawdown=-0.08,
            max_stock_weight=max(candidate.stock_weights.values(), default=0.0),
            coverage=1.0,
            observation_count=60,
        )


def synthetic_factor_snapshot() -> Snapshot:
    days = list(pd.bdate_range(end=AS_OF, periods=90).date)
    prices = []
    for symbol_index in range(8):
        symbol = f"600{symbol_index:03d}"
        level = 10.0 + symbol_index
        for day_index, day in enumerate(days):
            if day_index:
                level *= 1.0 + (
                    0.004 * math.sin(day_index * 0.3 + symbol_index * 0.6)
                    + 0.0004 * symbol_index
                )
            prices.append(
                PriceBar(
                    symbol=symbol,
                    trade_date=day,
                    close=level,
                    adjusted=True,
                    source="test.fixture",
                )
            )
    index_prices = []
    level = 100.0
    for day_index, day in enumerate(days):
        if day_index:
            level *= 1.0 + 0.0003 * math.sin(day_index * 0.2)
        index_prices.append(
            IndexBar(
                index_code="000905",
                index_name="中证500",
                trade_date=day,
                close=level,
                source="test.fixture",
            )
        )
    return Snapshot(
        task_mode="portfolio_build",
        user_universe=[f"600{index:03d}" for index in range(8)],
        as_of=AS_OF,
        fit_window=DateWindow(start=days[0], end=days[45]),
        validation_window=DateWindow(start=days[46], end=AS_OF),
        stock_prices=prices,
        stock_industries={
            f"600{index:03d}": ("制造业" if index % 2 == 0 else "金融业")
            for index in range(8)
        },
        lookback_window=DateWindow(start=days[0], end=AS_OF),
        benchmark_index_code="000905",
        benchmark_index_name="中证500",
        benchmark_index_source="test.fixture",
        benchmark_index_is_default=True,
        benchmark_index_prices=index_prices,
        quality=DataQuality(eligible=True, coverage=1.0),
    )


def test_factor_tool_computes_ic_exposures_candidates_and_requests_valuation():
    snapshot = synthetic_factor_snapshot()
    request = TaskRequest(
        task_mode="portfolio_build",
        universe=list(snapshot.user_universe),
        user_request_text="我想投资制造业，价值选股，不模仿基金。",
        as_of=AS_OF,
        fit_window=snapshot.fit_window,
    )
    intent = parse_intent_heuristic(request.user_request_text or "", default_as_of=AS_OF)
    plan = build_stock_selection_plan(intent, snapshot, request)
    tool = build_factor_research_tool_result(
        snapshot,
        plan,
        intent=intent,
        quant_engine=FactorStubEngine(),
        max_stock_weight=0.3,
    )

    assert tool["ok"] is True
    assert len(tool["candidate_pool"]) == 3
    assert tool["factor_analysis"]["sample_windows"] > 0
    assert tool["factor_analysis"]["factors"]
    assert any(
        item["name"] == "momentum_20d" and item["windows"] > 0
        for item in tool["factor_analysis"]["factors"]
    )
    candidate = tool["candidate_pool"][0]
    params = candidate["construction_parameters"]
    assert params["method"] == "factor_mining_portfolio"
    assert params["factor_exposures"]
    assert abs(
        sum(candidate["stock_weights"].values())
        + candidate["cash_weight"]
        - 1.0
    ) < 1e-6
    assert any(
        item["dataset"] == "valuation" for item in tool["missing_data"]
    )


def test_risk_analyze_reports_concentration_exposures_and_benchmark():
    snapshot = synthetic_factor_snapshot()
    from fund_shadow.schemas import PortfolioCandidate

    candidate = PortfolioCandidate(
        candidate_id="Q-A",
        task_mode="portfolio_build",
        construction_parameters={
            "method": "factor_mining_portfolio",
            "factor_exposures": {"momentum_20d": 0.5, "low_volatility_60d": 0.2},
        },
        stock_weights={"600000": 0.3, "600001": 0.3, "600002": 0.2},
        cash_weight=0.2,
        rationale="test",
    )
    result = analyze_risk(snapshot, candidate, quant_engine=FactorStubEngine())

    assert result["tool"] == "risk.analyze"
    assert result["ok"] is True
    metrics = result["metrics"]
    assert metrics["annualized_volatility"] == 0.18
    assert metrics["max_drawdown"] == -0.08
    assert metrics["concentration"]["max_stock_weight"] == 0.3
    assert metrics["concentration"]["top5_weight"] == 0.8
    assert metrics["factor_exposures"]["momentum_20d"] == 0.5
    assert metrics["benchmark"]["index_code"] == "000905"
    assert metrics["benchmark"]["total_return"] is not None
    assert metrics["relative_to_target"] is None


class IndexFake:
    def index_zh_a_hist(self, **kwargs):
        days = list(pd.bdate_range(end=AS_OF, periods=40).date)
        return pd.DataFrame(
            {
                "日期": days,
                "收盘": [100.0 + index for index in range(len(days))],
            }
        )


def test_index_fetch_uses_cache_and_records_source(tmp_path: Path):
    fake = IndexFake()
    provider = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        enable_baostock=False,
    )
    provider._akshare = lambda: fake
    bars = provider._get_index_prices(
        "000905",
        "中证500",
        date(2026, 11, 1),
        AS_OF,
    )
    again = provider._get_index_prices(
        "000905",
        "中证500",
        date(2026, 11, 1),
        AS_OF,
    )

    assert len(bars) >= 2
    assert bars == again
    assert bars[0].source == "akshare.eastmoney"
    assert all(bar.trade_date <= AS_OF for bar in bars)


def test_benchmark_index_defaults_to_csi500_only_for_non_index_funds():
    default = AKShareDataProvider._resolve_benchmark_index(
        fund_type="混合型-偏股",
        fund_benchmark="75%沪深300指数+25%中债综合指数",
        tracking_index=None,
        fund_name="测试混合基金",
    )
    tracked = AKShareDataProvider._resolve_benchmark_index(
        fund_type="指数型-股票",
        fund_benchmark="沪深300指数收益率",
        tracking_index=None,
        fund_name="测试沪深300ETF",
    )
    explicit = AKShareDataProvider._resolve_benchmark_index(
        fund_type="指数型-股票",
        fund_benchmark="中证1000指数收益率",
        tracking_index="中证1000",
        fund_name="测试中证1000ETF",
    )

    assert default[:3] == ("000905", "中证500", True)
    assert tracked[:3] == ("000300", "沪深300", False)
    assert explicit[:2] == ("000852", "中证1000")


class DefaultUniverseFake:
    def index_stock_cons_csindex(self, **kwargs):
        assert kwargs["symbol"] == "000300"
        return pd.DataFrame(
            {
                "成分券代码": [
                    "600000",
                    "600036",
                    "000001",
                    "300750",
                    "688981",
                ]
            }
        )


def test_default_universe_can_be_loaded_from_csi300_constituents(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.setenv("FUND_SHADOW_DEFAULT_UNIVERSE_SIZE", "3")
    provider = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        enable_baostock=False,
    )
    provider._akshare = lambda: DefaultUniverseFake()

    assert provider._get_default_universe(AS_OF) == ["600000", "600036", "000001"]


class EnrichingProvider(PortfolioDemoProvider):
    def __init__(self, *, with_benchmark: bool = True) -> None:
        super().__init__()
        self.with_benchmark = with_benchmark
        self.enrich_calls: list[list[dict[str, Any]]] = []

    def build_snapshot(self, request: TaskRequest) -> Snapshot:
        snapshot = super().build_snapshot(request)
        if not self.with_benchmark:
            snapshot = snapshot.model_copy(
                update={"benchmark_index_prices": []}
            )
        return snapshot

    def enrich_snapshot(
        self,
        snapshot: Snapshot,
        requests: list[dict[str, Any]],
    ) -> dict[str, Any]:
        self.enrich_calls.append(requests)
        results: list[dict[str, Any]] = []
        additional = dict(snapshot.additional_data)
        for request in requests:
            dataset = request.get("dataset")
            symbols = list(request.get("symbols") or [])
            if dataset == "valuation":
                section = dict(additional.get("valuation") or {})
                for index, symbol in enumerate(symbols):
                    section[symbol] = {
                        "pe_ttm": 10.0 + index,
                        "pb": 1.2,
                        "ps_ttm": 2.0,
                        "total_mv": 100_000_000_000.0,
                        "available_date": snapshot.as_of.isoformat(),
                        "source": "TEST_ASK_FIXTURE",
                    }
                additional["valuation"] = section
                results.append(
                    {
                        "request": request,
                        "dataset": dataset,
                        "supported": True,
                        "symbols": symbols,
                        "fields": ["pe_ttm", "pb", "ps_ttm", "total_mv"],
                        "observation_count": len(symbols),
                        "notes": "测试数据：已补充 as_of 前估值。",
                        "required": request.get("required", True),
                    }
                )
            elif dataset == "benchmark_index":
                days = list(
                    pd.bdate_range(
                        end=snapshot.lookback_window.end if snapshot.lookback_window else snapshot.as_of,
                        periods=90,
                    ).date
                )
                start = snapshot.lookback_window.start if snapshot.lookback_window else days[0]
                bars = []
                level = 100.0
                for day in [item for item in days if item >= start]:
                    level *= 1.0 + 0.0004 * math.sin(len(bars) * 0.2)
                    bars.append(
                        IndexBar(
                            index_code="000905",
                            index_name="中证500",
                            trade_date=day,
                            close=level,
                            source="TEST_ASK_FIXTURE",
                        )
                    )
                snapshot = snapshot.model_copy(
                    update={
                        "benchmark_index_code": "000905",
                        "benchmark_index_name": "中证500",
                        "benchmark_index_source": "TEST_ASK_FIXTURE",
                        "benchmark_index_is_default": True,
                        "benchmark_index_prices": bars,
                    }
                )
                results.append(
                    {
                        "request": request,
                        "dataset": dataset,
                        "supported": True,
                        "symbols": ["000905"],
                        "fields": ["trade_date", "close"],
                        "observation_count": len(bars),
                        "notes": "测试数据：已补充基准指数。",
                        "required": request.get("required", True),
                    }
                )
            elif dataset == "stock_metadata":
                metadata = dict(snapshot.stock_metadata)
                for index, symbol in enumerate(symbols):
                    metadata[symbol] = {
                        "name": "*ST演示" if index == 0 else f"测试股票{index}",
                        "industry": snapshot.stock_industries.get(symbol, "制造业"),
                        "listing_date": "2010-01-01",
                        "source": "TEST_ASK_FIXTURE",
                    }
                snapshot = snapshot.model_copy(update={"stock_metadata": metadata})
                results.append(
                    {
                        "request": request,
                        "dataset": dataset,
                        "supported": True,
                        "symbols": symbols,
                        "fields": ["name", "industry", "listing_date"],
                        "observation_count": len(symbols),
                        "notes": "测试数据：已补充股票元数据（含 *ST 名称样本）。",
                        "required": request.get("required", True),
                    }
                )
        snapshot.additional_data = additional
        validated = Snapshot.model_validate(snapshot.model_dump(mode="json"))
        return {
            "ok": bool(results),
            "snapshot": validated,
            "results": results,
            "errors": [],
            "summary": "测试用数据补充完成。",
        }


def build_engine_with(
    tmp_path: Path,
    llm: MockLLM,
    provider: DemoFixtureDataProvider,
) -> tuple[SQLiteStore, WorkflowEngine]:
    store = SQLiteStore(tmp_path / "study.db")
    engine = WorkflowEngine(
        store,
        llm,
        provider,
        DeterministicQuantEngine(SubprocessSandbox(tmp_path / "sandbox")),
        VirtualPortfolioLedger(store),
        MarkdownReportWriter(store),
        prompt_root=Path("prompts/mvp"),
    )
    engine.report_dir = tmp_path / "reports"
    return store, engine


class AskingQuantLLM(MockLLM):
    def call_json(self, **kwargs: object):
        user_prompt = str(kwargs["user_prompt"])
        if (
            kwargs.get("agent") == "quant_research_researcher"
            and kwargs.get("stage") == "factor_research"
            and "<ASK_RESULTS>" not in user_prompt
        ):
            snapshot = self._section(user_prompt, "DATA_SNAPSHOT")
            symbols = list(snapshot["user_universe"])
            return kwargs["output_model"].model_validate(  # type: ignore[union-attr]
                {
                    "agent": "quant_research_researcher",
                    "stage": "factor_research",
                    "status": "needs_more_data",
                    "summary": "用户要求价值选股，需要估值数据。",
                    "ask": [
                        DataRequest(
                            requester="quant_research_researcher",
                            dataset="valuation",
                            symbols=symbols,
                            fields=["pe_ttm", "pb", "ps_ttm", "total_mv"],
                            reason="价值因子需要 as_of 前估值数据。",
                        ).model_dump(mode="json")
                    ],
                    "proposals": [],
                    "ranking": [],
                    "factor_analysis": {},
                    "selection_plan": None,
                }
            )
        return super().call_json(**kwargs)  # type: ignore[arg-type]


def test_quant_role_can_ask_data_researcher_and_continue(tmp_path: Path):
    provider = EnrichingProvider()
    llm = AskingQuantLLM()
    store, engine = build_engine_with(tmp_path, llm, provider)
    try:
        run = engine.run_research(
            portfolio_request(
                text="我想用50万元投资金融和制造业，价值选股，最多8只，不模仿基金。"
            ),
            run_id="RUN-ASK-QUANT",
        )
        assert run.status == "completed", run.error
        snapshot = store.get_snapshot(run.snapshot_id or "")
        assert snapshot.additional_data["valuation"]
        assert snapshot.additional_data["ask_history"]
        assert snapshot.additional_data["ask_history"][0]["requester_stage"] == "factor_research"
        assert provider.enrich_calls
        audits = store.list_audits(run.run_id)
        assert any(
            item.agent == "data_researcher" and item.stage == "data_request"
            for item in audits
        )
        factor_calls = [
            item
            for item in audits
            if item.agent == "quant_research_researcher"
            and item.stage == "factor_research"
        ]
        assert len(factor_calls) == 2
        candidates = store.list_candidates(run.run_id)
        assert any(
            "value_ep" in candidate.construction_parameters.get("factors", [])
            or "value_bp" in candidate.construction_parameters.get("factors", [])
            for candidate in candidates
        )
        reports = store.list_reports(run.run_id)
        assert reports and reports[0].attachments
    finally:
        store.close()


class AskingRiskLLM(MockLLM):
    def call_json(self, **kwargs: object):
        user_prompt = str(kwargs["user_prompt"])
        if (
            kwargs.get("agent") == "risk_researcher"
            and kwargs.get("stage") == "pre_selection"
            and "<ASK_RESULTS>" not in user_prompt
        ):
            return kwargs["output_model"].model_validate(  # type: ignore[union-attr]
                {
                    "agent": "risk_researcher",
                    "stage": "pre_selection",
                    "status": "needs_more_data",
                    "summary": "基准指数数据缺失，需要补充后做风险判断。",
                    "ask": [
                        DataRequest(
                            requester="risk_researcher",
                            dataset="benchmark_index",
                            symbols=["000905"],
                            fields=["trade_date", "close"],
                            reason="risk.analyze 报告 benchmark_index_missing。",
                        ).model_dump(mode="json")
                    ],
                }
            )
        return super().call_json(**kwargs)  # type: ignore[arg-type]


class AskingSelectionLLM(MockLLM):
    def call_json(self, **kwargs: object):
        user_prompt = str(kwargs["user_prompt"])
        if (
            kwargs.get("agent") == "quant_research_researcher"
            and kwargs.get("stage") == "stock_selection"
            and "<ASK_RESULTS>" not in user_prompt
        ):
            snapshot = self._section(user_prompt, "DATA_SNAPSHOT")
            return kwargs["output_model"].model_validate(  # type: ignore[union-attr]
                {
                    "agent": "quant_research_researcher",
                    "stage": "stock_selection",
                    "status": "needs_more_data",
                    "summary": "选股条件需要估值数据才能执行。",
                    "ask": [
                        DataRequest(
                            requester="quant_research_researcher",
                            dataset="valuation",
                            symbols=list(snapshot["user_universe"]),
                            fields=["pe_ttm", "pb", "total_mv"],
                            reason="价值筛选需要 as_of 前估值数据。",
                        ).model_dump(mode="json")
                    ],
                    "selection_plan": None,
                    "proposals": [],
                    "ranking": [],
                    "factor_analysis": {},
                }
            )
        return super().call_json(**kwargs)  # type: ignore[arg-type]


def test_quant_role_can_ask_at_stock_selection_and_continue(tmp_path: Path):
    provider = EnrichingProvider()
    llm = AskingSelectionLLM()
    store, engine = build_engine_with(tmp_path, llm, provider)
    try:
        run = engine.run_research(
            portfolio_request(
                text="我想用50万元投资金融和制造业，价值选股，最多8只，不模仿基金。"
            ),
            run_id="RUN-ASK-SELECTION",
        )
        assert run.status == "completed", run.error
        snapshot = store.get_snapshot(run.snapshot_id or "")
        assert snapshot.additional_data["valuation"]
        assert snapshot.additional_data["ask_history"][0]["requester_stage"] == "stock_selection"
        audits = store.list_audits(run.run_id)
        selection_calls = [
            item
            for item in audits
            if item.agent == "quant_research_researcher"
            and item.stage == "stock_selection"
        ]
        assert len(selection_calls) == 2
        assert any(
            item.agent == "data_researcher" and item.stage == "data_request"
            for item in audits
        )
        assert store.list_reports(run.run_id)
    finally:
        store.close()


class AskingSTMetadataLLM(MockLLM):
    def call_json(self, **kwargs: object):
        user_prompt = str(kwargs["user_prompt"])
        if (
            kwargs.get("agent") == "quant_research_researcher"
            and kwargs.get("stage") == "factor_research"
            and "<ASK_RESULTS>" not in user_prompt
        ):
            snapshot = self._section(user_prompt, "DATA_SNAPSHOT")
            return kwargs["output_model"].model_validate(  # type: ignore[union-attr]
                {
                    "agent": "quant_research_researcher",
                    "stage": "factor_research",
                    "status": "needs_more_data",
                    "summary": "用户要求排除 ST，但没有股票名称/ST 元数据。",
                    "ask": [
                        DataRequest(
                            requester="quant_research_researcher",
                            dataset="stock_metadata",
                            symbols=list(snapshot["user_universe"]),
                            fields=["name", "industry", "is_st"],
                            reason="排除 ST 需要股票名称或历史 ST 状态。",
                        ).model_dump(mode="json")
                    ],
                    "proposals": [],
                    "ranking": [],
                    "factor_analysis": {},
                    "selection_plan": None,
                }
            )
        return super().call_json(**kwargs)  # type: ignore[arg-type]


def test_factor_stage_ask_refreshes_st_condition_and_excludes_st_stock(
    tmp_path: Path,
):
    provider = EnrichingProvider()
    store, engine = build_engine_with(
        tmp_path,
        AskingSTMetadataLLM(),
        provider,
    )
    try:
        run = engine.run_research(
            portfolio_request(
                text=(
                    "我想用50万元投资制造业，排除 ST，低波动，"
                    "不模仿基金。"
                )
            ),
            run_id="RUN-ASK-ST-FACTOR",
        )
        assert run.status == "completed", run.error
        snapshot = store.get_snapshot(run.snapshot_id or "")
        metadata = snapshot.stock_metadata
        st_symbols = {
            symbol
            for symbol, item in metadata.items()
            if "*ST" in str(item.get("name", ""))
        }
        assert st_symbols
        candidates = store.list_candidates(run.run_id)
        assert candidates
        for candidate in candidates:
            assert not (set(candidate.stock_weights) & st_symbols)
        assert any(
            item["requester_stage"] == "factor_research"
            for item in snapshot.additional_data.get("ask_history", [])
        )
    finally:
        store.close()


class MisparsedConstraintsLLM(MockLLM):
    def call_json(self, **kwargs: object):
        output = super().call_json(**kwargs)  # type: ignore[arg-type]
        if (
            kwargs.get("agent") == "research_director"
            and kwargs.get("stage") == "intake"
            and getattr(output, "parsed_intent", None) is not None
        ):
            parsed = output.parsed_intent
            wrong = parsed.model_copy(
                update={
                    "constraints": {
                        **(parsed.constraints or {}),
                        "target_holding_count": 20,
                        "max_stock_weight": 0.3,
                    }
                }
            )
            output = output.model_copy(update={"parsed_intent": wrong})
        return output


def test_director_constraints_cannot_override_explicit_text_constraints(
    tmp_path: Path,
):
    provider = PortfolioDemoProvider()
    store, engine = build_engine_with(tmp_path, MisparsedConstraintsLLM(), provider)
    try:
        run = engine.run_research(
            portfolio_request(
                text=(
                    "我想用50万元投资金融和制造业，低波动，"
                    "最多10只，单票不超过15%，不模仿基金。"
                )
            ),
            run_id="RUN-CONSTRAINT-PRECEDENCE",
        )
        assert run.status == "completed", run.error
        assert run.parsed_intent is not None
        assert run.parsed_intent.constraints["target_holding_count"] == 10
        assert run.parsed_intent.constraints["max_stock_weight"] == 0.15
        assert run.request.max_stock_weight == 0.15
        assert any(
            "不一致" in item for item in run.parsed_intent.ambiguities
        )
        candidates = store.list_candidates(run.run_id)
        assert candidates
        assert all(
            candidate.construction_parameters.get("target_holding_count") == 10
            and candidate.construction_parameters.get("holding_count")
            == min(10, len(DEMO_SYMBOLS))
            for candidate in candidates
        )
    finally:
        store.close()


class PartialIntentLLM(MockLLM):
    def call_json(self, **kwargs: object):
        output = super().call_json(**kwargs)  # type: ignore[arg-type]
        if (
            kwargs.get("agent") == "research_director"
            and kwargs.get("stage") == "intake"
            and getattr(output, "parsed_intent", None) is not None
        ):
            partial = output.parsed_intent.model_copy(
                update={
                    "available_capital": None,
                    "universe": [],
                    "investment_scope": None,
                    "selection_method": None,
                    "volatility_tolerance": None,
                    "investment_notes": None,
                    "as_of": None,
                    "core_conditions": [],
                    "constraints": {},
                    "ambiguities": [],
                    "assumptions": [],
                }
            )
            output = output.model_copy(update={"parsed_intent": partial})
        return output


def test_partial_director_intent_is_enriched_from_raw_text(tmp_path: Path):
    provider = PortfolioDemoProvider()
    store, engine = build_engine_with(tmp_path, PartialIntentLLM(), provider)
    try:
        run = engine.run_research(
            portfolio_request(
                text=(
                    "我想用50万元投资金融和制造业，低波动，"
                    "最多10只，单票不超过15%，不模仿基金。"
                )
            ),
            run_id="RUN-PARTIAL-INTENT",
        )
        assert run.status == "completed", run.error
        parsed = run.parsed_intent
        assert parsed is not None
        assert parsed.available_capital == 500_000
        assert parsed.selection_method == "低波动"
        assert parsed.constraints["target_holding_count"] == 10
        assert parsed.constraints["max_stock_weight"] == 0.15
        assert parsed.investment_scope and "金融业" in parsed.investment_scope
        assert parsed.core_conditions
    finally:
        store.close()


class TightenedCapLLM(MockLLM):
    def call_json(self, **kwargs: object):
        output = super().call_json(**kwargs)  # type: ignore[arg-type]
        if (
            kwargs.get("agent") == "data_researcher"
            and kwargs.get("stage") == "snapshot"
        ):
            constraints = dict(output.simulation_constraints or {})
            constraints["max_single_stock_weight"] = 0.1
            output = output.model_copy(
                update={"simulation_constraints": constraints}
            )
        return output


def test_data_researcher_tighter_stock_cap_applies_to_factor_candidates(
    tmp_path: Path,
):
    provider = PortfolioDemoProvider()
    store, engine = build_engine_with(tmp_path, TightenedCapLLM(), provider)
    try:
        run = engine.run_research(
            portfolio_request(
                text=(
                    "我想用50万元投资金融业，低波动，"
                    "不模仿基金。"
                )
            ),
            run_id="RUN-TIGHT-CAP",
        )
        assert run.status == "completed", run.error
        candidates = store.list_candidates(run.run_id)
        assert candidates
        for candidate in candidates:
            assert max(candidate.stock_weights.values(), default=0.0) <= 0.1 + 1e-9
            assert candidate.construction_parameters.get("max_stock_weight") == 0.1
    finally:
        store.close()


def test_structured_request_without_text_synthesizes_parsed_intent(tmp_path: Path):
    provider = PortfolioDemoProvider()
    store, engine = build_engine_with(tmp_path, MockLLM(), provider)
    request = TaskRequest(
        task_mode="portfolio_build",
        universe=list(DEMO_SYMBOLS),
        strategy_template="低波动",
        investment_scope="金融和制造业",
        available_capital=500_000,
        volatility_tolerance="低",
        as_of=AS_OF,
        fit_window=DateWindow(start=date(2026, 9, 20), end=date(2026, 11, 18)),
        validation_window=DateWindow(start=date(2026, 11, 19), end=AS_OF),
        lookback_trading_days=90,
    )
    try:
        run = engine.run_research(
            request,
            run_id="RUN-STRUCTURED-COMPAT",
        )
        assert run.status == "completed", run.error
        assert run.parsed_intent is not None
        assert run.parsed_intent.selection_method == "低波动"
        assert run.parsed_intent.available_capital == 500_000
        assert run.selected_candidate_id == "Q-LV"
        assert any(
            item.report_type == "advice_report"
            for item in store.list_reports(run.run_id)
        )
    finally:
        store.close()


def test_risk_researcher_can_ask_for_missing_benchmark_and_continue(
    tmp_path: Path,
):
    provider = EnrichingProvider(with_benchmark=False)
    llm = AskingRiskLLM()
    store, engine = build_engine_with(tmp_path, llm, provider)
    try:
        run = engine.run_research(
            portfolio_request(
                text="我想用50万元投资金融和制造业，低波动，最多8只，不模仿基金。"
            ),
            run_id="RUN-ASK-RISK",
        )
        assert run.status == "completed", run.error
        snapshot = store.get_snapshot(run.snapshot_id or "")
        assert snapshot.benchmark_index_prices
        assert snapshot.additional_data["ask_history"]
        assert any(
            item["requester_stage"] == "risk_researcher"
            for item in snapshot.additional_data["ask_history"]
        )
        assert any(
            item["dataset"] == "benchmark_index"
            for call in provider.enrich_calls
            for item in call
        )
        reports = store.list_reports(run.run_id)
        assert reports and reports[0].attachments
        svg = next(
            Path(path)
            for path in reports[0].attachments
            if path.endswith(".svg")
        )
        assert "中证500" in svg.read_text(encoding="utf-8")
    finally:
        store.close()


class DefaultPortfolioFake:
    def index_stock_cons_csindex(self, **kwargs):
        return pd.DataFrame({"成分券代码": ["600000", "600036"]})

    def stock_zh_a_hist_em(self, **kwargs):
        start = pd.to_datetime(kwargs["start_date"]).date()
        end = pd.to_datetime(kwargs["end_date"]).date()
        days = list(pd.bdate_range(start=start, end=end).date)
        base = 10.0 if kwargs["symbol"] == "600000" else 20.0
        return pd.DataFrame(
            {
                "日期": days,
                "收盘": [base * (1 + index * 0.0005) for index in range(len(days))],
            }
        )

    def stock_industry_change_cninfo(self, **kwargs):
        return pd.DataFrame(
            {
                "行业门类": ["金融业"],
                "行业大类": ["银行"],
                "行业中类": ["银行"],
                "行业编码": ["J66"],
                "变更日期": [date(2024, 1, 1)],
            }
        )

    def index_zh_a_hist(self, **kwargs):
        start = pd.to_datetime(kwargs["start_date"]).date()
        end = pd.to_datetime(kwargs["end_date"]).date()
        days = list(pd.bdate_range(start=start, end=end).date)
        return pd.DataFrame(
            {
                "日期": days,
                "收盘": [3000.0 + index for index in range(len(days))],
            }
        )

    def stock_a_indicator_lg(self, **kwargs):
        days = list(pd.bdate_range(end=AS_OF, periods=10).date)
        return pd.DataFrame(
            {
                "trade_date": days,
                "pe_ttm": [11.0 + index for index in range(len(days))],
                "pb": [1.1 + index * 0.01 for index in range(len(days))],
                "ps_ttm": [2.0 for _ in days],
                "total_mv": [100_000_000_000.0 for _ in days],
            }
        )


def test_default_universe_and_csi500_index_are_built_for_natural_language(
    tmp_path: Path,
    monkeypatch,
):
    monkeypatch.delenv("FUND_SHADOW_DEFAULT_UNIVERSE", raising=False)
    fake = DefaultPortfolioFake()
    provider = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        enable_baostock=False,
    )
    provider._akshare = lambda: fake
    request = TaskRequest(
        task_mode="portfolio_build",
        user_request_text="我想用50万元投资银行，偏好低波动，不模仿基金。",
        as_of=AS_OF,
        fit_window=DateWindow(start=date(2026, 9, 20), end=date(2026, 11, 18)),
        validation_window=DateWindow(start=date(2026, 11, 19), end=AS_OF),
        lookback_trading_days=90,
    )

    snapshot = provider.build_snapshot(request)

    assert snapshot.quality.eligible
    assert snapshot.user_universe == ["600000", "600036"]
    assert snapshot.benchmark_index_code == "000905"
    assert snapshot.benchmark_index_name == "中证500"
    assert snapshot.benchmark_index_is_default is True
    assert snapshot.benchmark_index_prices
    assert snapshot.benchmark_index_source == "akshare.eastmoney"
    assert snapshot.stock_industries["600000"] == "金融业"

    enriched = provider.enrich_snapshot(
        snapshot,
        [
            DataRequest(
                requester="quant_research_researcher",
                dataset="valuation",
                symbols=["600000", "600036"],
                fields=["pe_ttm", "pb", "total_mv"],
                reason="测试 ask 数据补充。",
            )
        ],
    )
    assert enriched["ok"] is True
    updated = enriched["snapshot"]
    assert updated.additional_data["valuation"]["600000"]["pe_ttm"] > 0
    assert updated.additional_data["valuation"]["600036"]["pb"] > 0
    assert any(
        item["dataset"] == "valuation" and item["supported"]
        for item in enriched["results"]
    )
