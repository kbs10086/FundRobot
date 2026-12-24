"""因子/选股/风控工具的边界测试（task-5 审计修复）。

只依赖公开接口与轻量 fixture；不访问网络，不修改既有测试数据。
"""

from __future__ import annotations

import math
from datetime import date

import pandas as pd

from fund_shadow.factor_tools import build_factor_research_tool_result
from fund_shadow.risk_tools import analyze_risk
from fund_shadow.schemas import (
    DataQuality,
    DateWindow,
    IndexBar,
    ParsedIntent,
    PortfolioCandidate,
    PortfolioMetrics,
    PriceBar,
    ScreeningCondition,
    Snapshot,
    TaskRequest,
)
from fund_shadow.stock_selection import (
    build_stock_selection_plan,
    parse_intent_heuristic,
)

AS_OF = date(2026, 12, 18)
SYMBOLS = tuple(f"600{i:03d}" for i in range(8))
SUPPORTED_DATASETS = {
    "stock_metadata",
    "valuation",
    "fundamentals",
    "price_history",
    "benchmark_index",
    "fund_nav",
    "extra_symbols",
}


class StubEngine:
    def __init__(self, metrics: PortfolioMetrics | None = None) -> None:
        self.metrics = metrics or PortfolioMetrics(
            shadow_total_return=0.05,
            annualized_volatility=0.18,
            max_drawdown=-0.08,
            coverage=1.0,
            observation_count=60,
            lookback_days=90,
        )

    def evaluate_candidate(self, snapshot, candidate):
        return self.metrics


def _snapshot(
    *,
    metadata: dict | None = None,
    industries: dict | None = None,
    benchmark_code: str | None = "000905",
    benchmark_bars_code: str = "000905",
    reference_fund: str | None = None,
) -> Snapshot:
    days = list(pd.bdate_range(end=AS_OF, periods=90).date)
    prices = []
    for index, symbol in enumerate(SYMBOLS):
        level = 10.0 + index
        for day_index, day in enumerate(days):
            if day_index:
                level *= 1.0 + (
                    0.004 * math.sin(day_index * 0.3 + index * 0.6)
                    + 0.0004 * index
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
    if benchmark_code:
        level = 100.0
        for day_index, day in enumerate(days):
            if day_index:
                level *= 1.0 + 0.0003 * math.sin(day_index * 0.2)
            index_prices.append(
                IndexBar(
                    index_code=benchmark_bars_code,
                    index_name="中证500",
                    trade_date=day,
                    close=level,
                    source="test.fixture",
                )
            )
    if industries is None:
        industries = {
            symbol: ("制造业" if index % 2 == 0 else "金融业")
            for index, symbol in enumerate(SYMBOLS)
        }
    return Snapshot(
        task_mode="portfolio_build",
        reference_fund_code=reference_fund,
        reference_fund_name="测试参考基金" if reference_fund else None,
        user_universe=list(SYMBOLS),
        as_of=AS_OF,
        fit_window=DateWindow(start=days[0], end=days[45]),
        validation_window=DateWindow(start=days[46], end=AS_OF),
        stock_prices=prices,
        stock_industries=industries,
        stock_metadata=metadata or {},
        lookback_window=DateWindow(start=days[0], end=AS_OF),
        benchmark_index_code=benchmark_code,
        benchmark_index_name="中证500" if benchmark_code else None,
        benchmark_index_source="test.fixture" if benchmark_code else None,
        benchmark_index_is_default=bool(benchmark_code),
        benchmark_index_prices=index_prices,
        quality=DataQuality(eligible=True, coverage=1.0),
    )


def _request(snapshot: Snapshot, text: str, universe: list[str] | None = None) -> TaskRequest:
    return TaskRequest(
        task_mode="portfolio_build",
        universe=list(universe if universe is not None else snapshot.user_universe),
        user_request_text=text,
        as_of=AS_OF,
        fit_window=snapshot.fit_window,
    )


def _plan_and_tool(
    snapshot: Snapshot,
    text: str,
    *,
    cap: float = 0.3,
    engine: StubEngine | None = None,
    plan_conditions: list[ScreeningCondition] | None = None,
):
    request = _request(snapshot, text)
    intent = parse_intent_heuristic(text, default_as_of=AS_OF)
    plan = build_stock_selection_plan(intent, snapshot, request)
    if plan_conditions:
        plan = plan.model_copy(
            update={"conditions": [*plan.conditions, *plan_conditions]}
        )
    tool = build_factor_research_tool_result(
        snapshot,
        plan,
        intent=intent,
        quant_engine=engine or StubEngine(),
        max_stock_weight=cap,
    )
    return request, intent, plan, tool


# ---------------------------------------------------------------------------
# 1. 财务指标单位：百分数口径统一，0.9 表示 0.9% 不通过 ROE>15%
# ---------------------------------------------------------------------------


def test_roe_percent_units_are_consistent_and_metadata_ic_is_as_of_only():
    roe_values = [0.9, 16.0, 150.0, 5.0, 20.0, -12.0, 8.0, 30.0]
    metadata = {
        symbol: {
            "name": f"测试{index}",
            "industry": "制造业" if index % 2 == 0 else "金融业",
            "is_st": False,
            "roe": roe_values[index],
            "unit": "percent",
            "units": {"roe": "percent"},
        }
        for index, symbol in enumerate(SYMBOLS)
    }
    snapshot = _snapshot(metadata=metadata)
    _, _, plan, tool = _plan_and_tool(
        snapshot, "ROE大于15%，最多5只，不模仿基金。"
    )

    roe_condition = next(c for c in plan.conditions if c.field == "roe")
    assert roe_condition.operator == "gt"
    assert roe_condition.value == 0.15
    assert roe_condition.executable is True
    assert "unit" not in plan.available_fields
    assert "units" not in plan.available_fields

    assert tool["ok"] is True
    filtered = set(tool["filtered_universe"])
    # 0.9 表示 0.9%，不得通过 ROE>15%；16、150、20、30 通过。
    assert "600000" not in filtered
    assert "600001" in filtered
    assert "600002" in filtered
    assert "600004" in filtered
    assert "600007" in filtered
    assert "600003" not in filtered
    assert "600005" not in filtered
    assert tool["missing_data"] == []

    factors = {
        item["name"]: item for item in tool["factor_analysis"]["factors"]
    }
    quality = factors["quality_roe"]
    assert quality["available"] is True
    assert quality["ic_mean"] is None
    assert quality["icir"] is None
    assert quality["windows"] == 0
    assert quality["ic_history_available"] is False
    assert quality["ic_status"] == "as_of_only"
    momentum = factors["momentum_20d"]
    assert momentum["windows"] > 0
    assert momentum["ic_history_available"] is True
    assert any(
        "前视" in item or "as_of 截面" in item
        for item in tool["factor_analysis"]["limitations"]
    )


# ---------------------------------------------------------------------------
# 2. 排除 ST：可执行时不再重复 ask；缺元数据时显式不可执行并请求
# ---------------------------------------------------------------------------


def test_st_exclusion_executable_does_not_reask_stock_metadata():
    metadata = {
        symbol: {
            "name": "ST测试" if index == 2 else f"测试{index}",
            "industry": "制造业" if index % 2 == 0 else "金融业",
            "is_st": index == 2,
        }
        for index, symbol in enumerate(SYMBOLS)
    }
    snapshot = _snapshot(metadata=metadata)
    _, _, plan, tool = _plan_and_tool(
        snapshot, "排除ST，投资制造业，最多5只，不模仿基金。"
    )

    st_condition = next(c for c in plan.conditions if c.field == "is_st")
    assert st_condition.executable is True
    assert set(tool["filtered_universe"]) == {"600000", "600004", "600006"}
    assert all(
        item["dataset"] != "stock_metadata" for item in tool["missing_data"]
    )
    assert all(
        condition["field"] != "is_st"
        for condition in tool["ignored_conditions"]
    )


def test_st_exclusion_without_metadata_is_marked_and_requested():
    snapshot = _snapshot()
    _, _, plan, tool = _plan_and_tool(
        snapshot, "排除ST，投资制造业，最多5只，不模仿基金。"
    )

    st_condition = next(c for c in plan.conditions if c.field == "is_st")
    assert st_condition.executable is False
    assert set(tool["filtered_universe"]) == {
        "600000",
        "600002",
        "600004",
        "600006",
    }
    assert any(
        item["dataset"] == "stock_metadata" for item in tool["missing_data"]
    )
    assert any(
        condition["field"] == "is_st" for condition in tool["ignored_conditions"]
    )


# ---------------------------------------------------------------------------
# 3. not_in 条件、显式股票池、否定基金代码与意图转换
# ---------------------------------------------------------------------------


def test_not_in_symbol_and_industry_conditions_are_executed():
    snapshot = _snapshot()
    _, _, _, tool = _plan_and_tool(
        snapshot,
        "低波动，最多5只，不模仿基金。",
        cap=0.2,
        plan_conditions=[
            ScreeningCondition(
                field="symbol",
                operator="not_in",
                value=["600000"],
                executable=True,
            ),
            ScreeningCondition(
                field="industry",
                operator="not_in",
                value=["制造业"],
                executable=True,
            ),
        ],
    )

    assert tool["ok"] is True
    assert tool["ignored_conditions"] == []
    filtered = set(tool["filtered_universe"])
    assert "600000" not in filtered
    assert filtered == {"600001", "600003", "600005", "600007"}
    for candidate in tool["candidate_pool"]:
        assert max(candidate["stock_weights"].values()) <= 0.2 + 1e-9
        assert (
            abs(
                sum(candidate["stock_weights"].values())
                + candidate["cash_weight"]
                - 1.0
            )
            < 1e-6
        )
        assert candidate["cash_weight"] >= 0.0


def test_intent_exclusions_codes_and_negated_reference_fund():
    negated_fund = parse_intent_heuristic(
        "不模仿基金000039，投资600000和600036，最多8只。",
        default_as_of=AS_OF,
    )
    assert negated_fund.reference_fund_code is None
    assert negated_fund.constraints["no_reference_fund"] is True
    assert negated_fund.universe == ["600000", "600036"]

    excluded = parse_intent_heuristic(
        "不买600000，选600002，最多8只。",
        default_as_of=AS_OF,
    )
    assert excluded.universe == ["600002"]
    assert excluded.constraints["exclude_symbols"] == ["600000"]

    excluded_industry = parse_intent_heuristic(
        "不要银行，选制造业，最多8只。",
        default_as_of=AS_OF,
    )
    assert "金融业" not in (excluded_industry.investment_scope or "")
    assert excluded_industry.constraints["exclude_industries"] == ["金融业"]
    assert "制造业" in excluded_industry.constraints["industries"]

    snapshot = _snapshot()
    request = _request(snapshot, "不买600000，选600002，最多8只。")
    intent = parse_intent_heuristic(
        request.user_request_text or "", default_as_of=AS_OF
    )
    plan = build_stock_selection_plan(intent, snapshot, request)
    assert plan.candidate_universe == ["600002"]
    assert any(
        c.field == "symbol" and c.operator == "not_in" and c.value == ["600000"]
        for c in plan.conditions
    )


def test_selection_plan_handles_theme_exclusion_conflict_and_metric_conditions():
    snapshot = _snapshot()

    theme_intent = parse_intent_heuristic(
        "看好消费但不要白酒，最多8只。", default_as_of=AS_OF
    )
    assert theme_intent.constraints["themes"] == ["消费"]
    assert theme_intent.constraints["excluded_themes"] == ["白酒"]
    theme_plan = build_stock_selection_plan(theme_intent, snapshot, None)
    assert any("消费" in item for item in theme_plan.data_limitations)
    assert any("白酒" in item for item in theme_plan.ambiguities)
    assert any(
        "stock_metadata" in item or "extra_symbols" in item
        for item in theme_plan.fallback_actions
    )

    conflict_intent = parse_intent_heuristic(
        "投资金融业但不要银行，最多8只。", default_as_of=AS_OF
    )
    conflict_plan = build_stock_selection_plan(conflict_intent, snapshot, None)
    assert any(
        c.field == "industry"
        and c.operator == "in"
        and "金融业" in c.value
        and c.executable
        for c in conflict_plan.conditions
    )
    assert not any(
        c.field == "industry"
        and c.operator == "not_in"
        and "金融业" in c.value
        for c in conflict_plan.conditions
    )
    assert any("同时被纳入和排除" in item for item in conflict_plan.ambiguities)

    full_sector = parse_intent_heuristic(
        "投资卫生和社会工作，最多5只。", default_as_of=AS_OF
    )
    assert full_sector.investment_scope == "卫生和社会工作"

    metric_intent = parse_intent_heuristic(
        "PE低于20，ROE大于15%，最多5只，不模仿基金。",
        default_as_of=AS_OF,
    )
    metric_plan = build_stock_selection_plan(metric_intent, snapshot, None)
    assert any(
        c.field == "pe_ttm" and c.operator == "lt" and not c.executable
        for c in metric_plan.conditions
    )
    assert any(
        c.field == "roe" and c.operator == "gt" and c.value == 0.15
        and not c.executable
        for c in metric_plan.conditions
    )
    assert any("dataset=valuation" in item for item in metric_plan.fallback_actions)
    assert any(
        "dataset=fundamentals" in item for item in metric_plan.fallback_actions
    )


# ---------------------------------------------------------------------------
# 4. risk.analyze：ask 数据集必须受支持，因子暴露独立复核，缺口可行动
# ---------------------------------------------------------------------------


def _risk_candidate(**overrides) -> PortfolioCandidate:
    payload = {
        "candidate_id": "Q-TEST",
        "task_mode": "portfolio_build",
        "construction_parameters": {},
        "stock_weights": {"600000": 0.3, "600001": 0.3, "600002": 0.2},
        "cash_weight": 0.2,
        "rationale": "test",
    }
    payload.update(overrides)
    return PortfolioCandidate(**payload)


def test_risk_ask_never_requests_unsupported_factor_model():
    snapshot = _snapshot()
    candidate = _risk_candidate(
        construction_parameters={
            "method": "factor_mining_portfolio",
            "factors": ["value_ep", "quality_roe", "low_beta"],
        }
    )
    result = analyze_risk(snapshot, candidate, quant_engine=StubEngine())

    assert result["ok"] is True
    assert result["metrics"]["factor_exposures"] is None
    assert any(
        gap["code"] == "factor_exposures_missing" for gap in result["data_gaps"]
    )
    datasets = {item["dataset"] for item in result["data_requests"]}
    assert "factor_model" not in datasets
    assert datasets <= SUPPORTED_DATASETS
    assert {"valuation", "fundamentals"} <= datasets
    assert all(item["required"] is False for item in result["data_requests"])


def test_risk_recomputes_missing_exposures_and_flags_mismatch():
    snapshot = _snapshot()

    recomputed = _risk_candidate(
        candidate_id="Q-RECALC",
        construction_parameters={
            "method": "factor_mining_portfolio",
            "factors": ["momentum_20d"],
        },
    )
    result = analyze_risk(snapshot, recomputed, quant_engine=StubEngine())
    assert result["metrics"]["factor_exposures_source"] == "recomputed_from_snapshot"
    assert "momentum_20d" in (result["metrics"]["factor_exposures"] or {})
    assert not any(
        gap["code"] == "factor_exposures_missing"
        for gap in result["data_gaps"]
    )
    assert not any(
        item["dataset"] == "factor_model" for item in result["data_requests"]
    )

    mismatched = _risk_candidate(
        candidate_id="Q-MISMATCH",
        construction_parameters={
            "method": "factor_mining_portfolio",
            "factors": ["momentum_20d"],
            "factor_scores": {
                "600000": {"momentum_20d": 1.0},
                "600001": {"momentum_20d": -1.0},
                "600002": {"momentum_20d": 0.0},
            },
            "factor_exposures": {"momentum_20d": 0.9},
        },
    )
    result2 = analyze_risk(snapshot, mismatched, quant_engine=StubEngine())
    assert any(
        gap["code"] == "factor_exposure_mismatch" for gap in result2["data_gaps"]
    )
    assert result2["metrics"]["factor_exposures"] == {"momentum_20d": 0.9}

    unverified = _risk_candidate(
        candidate_id="Q-UNVERIFIED",
        construction_parameters={
            "method": "factor_mining_portfolio",
            "factor_exposures": {"momentum_20d": 0.5},
        },
    )
    result3 = analyze_risk(snapshot, unverified, quant_engine=StubEngine())
    assert any(
        gap["code"] == "factor_exposures_unverified"
        for gap in result3["data_gaps"]
    )


def test_risk_uses_metadata_industry_and_filters_benchmark_by_code():
    metadata = {
        "600000": {"name": "测试0", "industry": "银行"},
        "600001": {"name": "测试1", "industry": "制造业"},
    }
    snapshot = _snapshot(industries={}, metadata=metadata)
    candidate = _risk_candidate(
        stock_weights={"600000": 0.5, "600001": 0.5}, cash_weight=0.0
    )
    result = analyze_risk(snapshot, candidate, quant_engine=StubEngine())

    assert result["metrics"]["industry_concentration"] == {
        "制造业": 0.5,
        "金融业": 0.5,
    }
    assert not any(
        gap["code"].startswith("industry_map") for gap in result["data_gaps"]
    )

    mismatch_snapshot = _snapshot(
        benchmark_code="000300", benchmark_bars_code="000905"
    )
    result2 = analyze_risk(
        mismatch_snapshot, candidate, quant_engine=StubEngine()
    )
    assert result2["metrics"]["benchmark"]["observations"] == 0
    assert result2["metrics"]["benchmark"]["total_return"] is None
    assert any(
        gap["code"] == "benchmark_index_missing"
        for gap in result2["data_gaps"]
    )
    assert any(
        item["dataset"] == "benchmark_index" and item["symbols"] == ["000300"]
        for item in result2["data_requests"]
    )


def test_benchmark_return_aligns_with_candidate_holding_common_dates():
    snapshot = _snapshot()
    days = sorted({bar.trade_date for bar in snapshot.stock_prices})
    # 持仓股票 600000 首日缺行情；基准指数在持仓窗口中间缺失一日。
    missing_index_day = days[10]
    prices = [
        bar
        for bar in snapshot.stock_prices
        if not (bar.symbol == "600000" and bar.trade_date == days[0])
    ]
    index_prices = [
        bar
        for bar in snapshot.benchmark_index_prices
        if bar.trade_date != missing_index_day
    ]
    aligned_snapshot = snapshot.model_copy(
        update={
            "stock_prices": prices,
            "benchmark_index_prices": index_prices,
        }
    )
    candidate = _risk_candidate(
        stock_weights={"600000": 0.6, "600001": 0.4}, cash_weight=0.0
    )
    result = analyze_risk(
        aligned_snapshot, candidate, quant_engine=StubEngine()
    )

    benchmark = result["metrics"]["benchmark"]
    index_by_day = {
        bar.trade_date: bar.close
        for bar in aligned_snapshot.benchmark_index_prices
    }
    holding_dates = [
        day for day in days[1:] if day in index_by_day
    ]
    expected = round(
        index_by_day[holding_dates[-1]] / index_by_day[holding_dates[0]] - 1.0,
        10,
    )
    old_full_window = round(
        index_by_day[days[-1]] / index_by_day[days[0]] - 1.0,
        10,
    )
    assert expected != old_full_window
    assert benchmark["total_return"] == expected
    assert benchmark["total_return"] != old_full_window
    assert benchmark["alignment_basis"] == "holding_common_dates"
    assert benchmark["holding_common_dates"] == len(days) - 1
    assert benchmark["observations"] == len(holding_dates)
    assert benchmark["alignment_start"] == days[1].isoformat()
    assert benchmark["alignment_end"] == days[-1].isoformat()
    assert benchmark["missing_dates"] == [missing_index_day.isoformat()]

    alignment_gap = next(
        gap
        for gap in result["data_gaps"]
        if gap["code"] == "benchmark_alignment_missing"
    )
    assert alignment_gap["missing_dates"] == [missing_index_day.isoformat()]
    assert missing_index_day.isoformat() in alignment_gap["message"]

    # 已有基准指数代码时只请求同代码，不切换到其他指数。
    empty_index_snapshot = snapshot.model_copy(
        update={"benchmark_index_prices": []}
    )
    result2 = analyze_risk(
        empty_index_snapshot, candidate, quant_engine=StubEngine()
    )
    assert result2["metrics"]["benchmark"]["total_return"] is None
    benchmark_requests = [
        item
        for item in result2["data_requests"]
        if item["dataset"] == "benchmark_index"
    ]
    assert benchmark_requests
    assert all(item["symbols"] == ["000905"] for item in benchmark_requests)


def test_risk_reports_target_nav_and_coverage_gaps():
    snapshot = _snapshot(reference_fund="000039")
    candidate = _risk_candidate()

    result = analyze_risk(snapshot, candidate, quant_engine=StubEngine())
    assert result["metrics"]["relative_to_target"]["target_type"] == "reference_fund"
    assert result["metrics"]["relative_to_target"]["fund_code"] == "000039"
    assert any(
        gap["code"] == "target_fund_nav_missing"
        for gap in result["data_gaps"]
    )
    assert any(
        item["dataset"] == "fund_nav" and item["symbols"] == ["000039"]
        for item in result["data_requests"]
    )

    low_coverage = PortfolioMetrics(
        shadow_total_return=0.05,
        annualized_volatility=0.18,
        max_drawdown=-0.08,
        coverage=0.8,
        observation_count=60,
        lookback_days=90,
    )
    result2 = analyze_risk(
        _snapshot(), candidate, quant_engine=StubEngine(low_coverage)
    )
    assert any(
        gap["code"] == "coverage_incomplete" for gap in result2["data_gaps"]
    )
    assert any(
        item["dataset"] == "price_history" and item["required"] is False
        for item in result2["data_requests"]
    )
