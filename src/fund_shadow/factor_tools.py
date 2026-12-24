from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from fund_shadow.interfaces import QuantEngine
from fund_shadow.schemas import (
    DataRequest,
    ParsedIntent,
    PortfolioCandidate,
    Snapshot,
    StockSelectionPlan,
)
from fund_shadow.simulation_tools import evaluate_candidate
from fund_shadow.stock_selection import normalize_industry_name


@dataclass(frozen=True)
class FactorSpec:
    name: str
    label: str
    category: str
    direction: Literal[1, -1]
    source: Literal["price", "metadata"]
    rationale: str


PRICE_FACTORS: tuple[FactorSpec, ...] = (
    FactorSpec("momentum_20d", "20日动量", "momentum", 1, "price", "短期价格趋势延续"),
    FactorSpec("momentum_60d", "60日动量", "momentum", 1, "price", "中期价格趋势延续"),
    FactorSpec(
        "short_term_reversal_5d",
        "5日短期反转",
        "reversal",
        -1,
        "price",
        "短期过度反应后的反向修正",
    ),
    FactorSpec(
        "low_volatility_60d",
        "60日低波动",
        "risk",
        -1,
        "price",
        "低波动异象与防御属性",
    ),
    FactorSpec(
        "max_drawdown_90d",
        "90日最大回撤",
        "risk",
        1,
        "price",
        "回撤较浅代表历史路径更稳健",
    ),
    FactorSpec(
        "sharpe_60d",
        "60日风险调整收益",
        "risk",
        1,
        "price",
        "单位波动获得的收益更高",
    ),
)

METADATA_FACTORS: tuple[FactorSpec, ...] = (
    FactorSpec("value_ep", "价值-盈利收益率", "value", 1, "metadata", "EP 越高估值越低"),
    FactorSpec("value_bp", "价值-账面市值比", "value", 1, "metadata", "BP 越高估值越低"),
    FactorSpec("quality_roe", "质量-ROE", "quality", 1, "metadata", "盈利能力强"),
    FactorSpec(
        "growth_profit",
        "成长-利润增长",
        "growth",
        1,
        "metadata",
        "盈利增长较快",
    ),
    FactorSpec("size_small", "规模-小市值", "size", -1, "metadata", "小市值溢价"),
    FactorSpec("low_beta", "低Beta", "risk", -1, "metadata", "市场敏感度较低"),
)

# stock-selection 的 available_fields 使用 volatility_60d 等名称；这里统一映射到
# 运行时实际计算的因子字段，确保可执行条件不会因为命名差异被静默忽略。
_PRICE_CONDITION_ALIASES: dict[str, str] = {
    "momentum_20d": "momentum_20d",
    "momentum_60d": "momentum_60d",
    "short_term_reversal_5d": "short_term_reversal_5d",
    "low_volatility_60d": "low_volatility_60d",
    "volatility_60d": "low_volatility_60d",
    "max_drawdown_90d": "max_drawdown_90d",
    "sharpe_60d": "sharpe_60d",
    "close": "close",
}
_PRICE_FACTOR_NAMES = frozenset(item.name for item in PRICE_FACTORS)
_METADATA_FACTOR_NAMES = frozenset(item.name for item in METADATA_FACTORS)


def build_factor_research_tool_result(
    snapshot: Snapshot,
    plan: StockSelectionPlan,
    *,
    intent: ParsedIntent | None,
    quant_engine: QuantEngine,
    max_stock_weight: float,
) -> dict[str, Any]:
    """因子挖掘 + 受约束组合构建工具。

    工具只使用快照中 as_of 前确实存在的数据。价格因子始终可用；
    估值/财务/规模因子只有在通过 ask 获得元数据后才启用。无法执行的
    用户条件不会静默通过，而是写入 data_limitations 和 ask。
    """

    all_symbols = list(dict.fromkeys(plan.candidate_universe or snapshot.user_universe))
    if not all_symbols:
        return {
            "tool": "factor.mining",
            "ok": False,
            "candidate_pool": [],
            "recommended_candidate_id": None,
            "selection_plan": plan.model_dump(mode="json"),
            "factor_analysis": {},
            "missing_data": [],
            "ask": [],
            "errors": ["候选股票池为空"],
            "notes": "无法在空股票池上挖掘因子。",
        }

    series = _price_series(snapshot, set(all_symbols))
    if len(series) < 1:
        return {
            "tool": "factor.mining",
            "ok": False,
            "candidate_pool": [],
            "recommended_candidate_id": None,
            "selection_plan": plan.model_dump(mode="json"),
            "factor_analysis": {},
            "missing_data": [],
            "ask": [],
            "errors": ["股票池在回看窗口内没有可用行情"],
            "notes": "无法计算因子。",
        }

    filtered, ignored_conditions, condition_notes, condition_state = _apply_conditions(
        all_symbols, snapshot, plan, series=series
    )
    fallback_applied = False
    if not filtered:
        applied_filters = condition_state.get("applied") or []
        zero_match = condition_state.get("zero_match") or []
        hard_excluded = set(condition_state.get("hard_excluded") or [])
        if zero_match or (applied_filters and not ignored_conditions):
            reason = (
                "筛选/排除条件后没有可用股票："
                + ("、".join(zero_match) if zero_match else "、".join(applied_filters))
            )
            return {
                "tool": "factor.mining",
                "ok": False,
                "candidate_pool": [],
                "recommended_candidate_id": None,
                "selection_plan": plan.model_dump(mode="json"),
                "factor_analysis": {},
                "missing_data": [],
                "ask": [],
                "filtered_universe": [],
                "ignored_conditions": ignored_conditions,
                "condition_notes": condition_notes,
                "fallback_applied": False,
                "errors": [reason],
                "notes": (
                    "可执行筛选条件已产生零匹配；为避免把不符合用户约束的股票"
                    "当作用户条件已满足，不回退到完整股票池。"
                ),
            }
        # 仅当条件因缺少数据被忽略、或基础股票池条件未命中时才回退；回退时
        # 仍保留显式排除的股票，避免把用户明确排除的标的重新纳入。
        fallback_pool = [symbol for symbol in series if symbol not in hard_excluded]
        if not fallback_pool:
            return {
                "tool": "factor.mining",
                "ok": False,
                "candidate_pool": [],
                "recommended_candidate_id": None,
                "selection_plan": plan.model_dump(mode="json"),
                "factor_analysis": {},
                "missing_data": [],
                "ask": [],
                "filtered_universe": [],
                "ignored_conditions": ignored_conditions,
                "condition_notes": condition_notes,
                "fallback_applied": False,
                "errors": ["显式排除条件后没有可用股票"],
                "notes": "不能把用户明确排除的股票重新纳入候选池。",
            }
        fallback_applied = True
        filtered = fallback_pool
        condition_notes.append(
            "筛选条件过滤后没有任何股票，已回退到快照完整股票池并保留限制说明。"
        )
    filtered = [symbol for symbol in filtered if symbol in series]
    if not filtered:
        return {
            "tool": "factor.mining",
            "ok": False,
            "candidate_pool": [],
            "recommended_candidate_id": None,
            "selection_plan": plan.model_dump(mode="json"),
            "factor_analysis": {},
            "missing_data": [],
            "ask": [],
            "filtered_universe": [],
            "ignored_conditions": ignored_conditions,
            "condition_notes": condition_notes,
            "fallback_applied": fallback_applied,
            "errors": ["筛选后没有具备可用行情的股票"],
            "notes": "无法计算因子。",
        }

    filtered_series = {symbol: series[symbol] for symbol in filtered}
    metadata = _metadata_map(snapshot, filtered)
    available_metadata_factors = _available_metadata_factors(metadata)
    lookback_dates = _lookback_dates(snapshot, set(filtered))
    if not lookback_dates:
        lookback_dates = sorted(
            {
                day
                for bars in filtered_series.values()
                for day, _close in bars
            }
        )
    factor_analysis = _mine_factor_ic(
        filtered_series,
        lookback_dates,
        metadata,
        available_metadata_factors,
    )
    requested_factors = _requested_factors(intent, plan, factor_analysis)
    selected_factors = [
        name for name in requested_factors if factor_analysis["available_factors"].get(name)
    ]
    if not selected_factors:
        selected_factors = [
            name for name in ("low_volatility_60d", "momentum_20d", "sharpe_60d")
            if factor_analysis["available_factors"].get(name)
        ] or [
            item.name for item in PRICE_FACTORS
            if factor_analysis["available_factors"].get(item.name)
        ]
    raw_values = _factor_snapshot_values(
        filtered_series, lookback_dates[-1], filtered, metadata
    )
    factor_exposures = _cross_sectional_scores(raw_values, filtered, selected_factors)

    requested_target = max(1, min(30, int(plan.target_holding_count or 8)))
    # 用户目标持有数量写入 target_holding_count；实际选出数量受可用股票池限制。
    target_count = min(requested_target, len(filtered))
    # max_stock_weight 是运行时合并用户约束与 data_researcher 硬规则后的
    # 最终单票上限；选股计划不能反过来放宽它。
    cap = (
        max_stock_weight
        if plan.max_stock_weight is None
        else min(float(plan.max_stock_weight), float(max_stock_weight))
    )
    cap = max(0.001, min(1.0, float(cap)))
    max_stock_weight = cap

    missing_data = _missing_data_requests(
        plan,
        intent,
        filtered,
        snapshot,
        factor_analysis,
    )
    pool: list[dict[str, Any]] = []
    errors: list[str] = []
    method_text = _strategy_text(intent, plan)
    selected = _select_symbols(
        filtered,
        factor_exposures["composites"],
        target_count,
    )
    for candidate_id, weighting, label in (
        ("Q-EQ", "equal", "因子排序后等权"),
        ("Q-SCORE", "score", "因子综合得分加权"),
        ("Q-LV", "inverse_volatility", "因子排序后逆波动率加权"),
    ):
        try:
            raw_weights = _raw_weights(
                weighting,
                selected,
                factor_exposures["composites"],
                factor_exposures["raw_values"],
            )
            weights = _capped_weights(raw_weights, 1.0, cap)
            cash_weight = max(0.0, 1.0 - sum(weights.values()))
            exposures = _portfolio_factor_exposures(
                selected,
                weights,
                factor_exposures["scores"],
                selected_factors,
            )
            candidate = PortfolioCandidate(
                candidate_id=candidate_id,
                task_mode=snapshot.task_mode,
                anchor_report_id=None,
                construction_parameters={
                    "method": "factor_mining_portfolio",
                    "label": label,
                    "weighting": weighting,
                    "strategy": method_text,
                    "factors": selected_factors,
                    "factor_names": selected_factors,
                    "factor_scores": {
                        symbol: {
                            name: factor_exposures["scores"].get(symbol, {}).get(name)
                            for name in selected_factors
                        }
                        for symbol in selected
                    },
                    "factor_exposures": exposures,
                    "selected_symbols": selected,
                    "holding_count": len(selected),
                    "target_holding_count": requested_target,
                    "max_stock_weight": cap,
                    "lookback_window": (
                        snapshot.lookback_window.model_dump(mode="json")
                        if snapshot.lookback_window
                        else None
                    ),
                    "selection_plan": plan.model_dump(mode="json"),
                    "ignored_conditions": ignored_conditions,
                    "condition_notes": condition_notes,
                    "fallback_applied": fallback_applied,
                    "factor_ic": {
                        item["name"]: {
                            "ic_mean": item.get("ic_mean"),
                            "icir": item.get("icir"),
                            "ic_mean_aligned": item.get("ic_mean_aligned"),
                            "icir_aligned": item.get("icir_aligned"),
                            "same_direction_ratio": item.get("same_direction_ratio"),
                            "direction_consistent": item.get("direction_consistent"),
                            "windows": item.get("windows"),
                        }
                        for item in factor_analysis["factors"]
                    },
                    "available_metadata_factors": available_metadata_factors,
                    "factor_source": "price_and_optional_metadata",
                },
                stock_weights=weights,
                proxy_weights={},
                cash_weight=round(cash_weight, 12),
                constraints_check={"passed": False, "violations": []},
                metrics=None,
                rationale=(
                    f"由 quant_research_researcher 通过因子挖掘构建：{label}；"
                    f"从 {len(filtered)} 只可用股票中按 "
                    f"{'、'.join(selected_factors) or '可用因子'} 综合得分选出 "
                    f"{len(selected)} 只，单票上限 {cap:.2%}。"
                ),
                assumptions=[
                    "只使用 as_of 前快照内的前复权行情和已通过 ask 获得的数据。",
                    "现金收益按 0 处理，未计入交易成本、税费和冲击成本。",
                    "因子方向和综合得分由运行时确定性工具计算，LLM 不手改权重。",
                    "未提供可用资金时默认最多 8 只，任何情况下不超过 30 只。",
                ],
                key_risks=[
                    "90 交易日窗口较短，样本内 Rank IC 的统计功效有限，可能过拟合。",
                    "价格因子缺少基本面、估值和流动性数据时只能反映交易行为特征。",
                    "前复权行情不包含未来分红信息，但短窗口动量/反转对交易成本敏感。",
                    "回看窗口表现不代表未来收益，本结果不构成投资建议。",
                ],
                confidence="medium",
                evidence_refs=[
                    snapshot.snapshot_id,
                    *(
                        [snapshot.benchmark_index_code]
                        if snapshot.benchmark_index_code
                        else []
                    ),
                ],
                owner="quant_research_researcher",
            )
            candidate = evaluate_candidate(
                snapshot,
                candidate,
                quant_engine,
                allowed_universe=set(filtered),
                max_stock_weight=cap,
            )
            pool.append(candidate.model_dump(mode="json"))
        except Exception as exc:
            errors.append(f"{candidate_id}: {type(exc).__name__}: {exc}")

    recommended = _recommended_candidate(method_text, pool)
    return {
        "tool": "factor.mining",
        "ok": bool(pool),
        "candidate_pool": pool,
        "recommended_candidate_id": recommended,
        "selection_plan": plan.model_dump(mode="json"),
        "factor_analysis": factor_analysis,
        "missing_data": [item.model_dump(mode="json") for item in missing_data],
        "ask": [item.model_dump(mode="json") for item in missing_data],
        "filtered_universe": filtered,
        "ignored_conditions": ignored_conditions,
        "condition_notes": condition_notes,
        "fallback_applied": fallback_applied,
        "errors": errors,
        "notes": (
            "candidate_pool 由运行时沙盒评估；请从合格候选中选择 1–2 个并给出排序。"
            "如果 missing_data 非空且你判断对策略构建必要，请 status=needs_more_data，"
            "通过 ask 向 data_researcher 请求指定数据；否则在 limitations 中明确说明。"
        ),
    }


def _strategy_text(intent: ParsedIntent | None, plan: StockSelectionPlan) -> str:
    if intent is not None:
        return " ".join(
            item
            for item in (
                intent.selection_method,
                intent.investment_scope,
                intent.volatility_tolerance,
                intent.investment_notes,
                plan.intent_summary,
            )
            if item
        )
    return plan.intent_summary


def _requested_factors(
    intent: ParsedIntent | None,
    plan: StockSelectionPlan,
    factor_analysis: dict[str, Any],
) -> list[str]:
    text = _strategy_text(intent, plan).lower()
    groups: list[str] = []
    if any(
        token in text
        for token in ("低波", "稳健", "保守", "防守", "波动", "回撤")
    ):
        groups.extend(["low_volatility_60d", "max_drawdown_90d", "sharpe_60d"])
    if any(token in text for token in ("动量", "趋势", "强势")):
        groups.extend(["momentum_20d", "momentum_60d", "sharpe_60d"])
    if any(token in text for token in ("价值", "低估", "估值", "市盈率", "市净率")):
        groups.extend(["value_ep", "value_bp"])
    if any(
        token in text
        for token in ("质量", "盈利", "roe", "净资产收益率", "财务")
    ):
        groups.extend(["quality_roe", "sharpe_60d"])
    if any(token in text for token in ("成长", "增长", "利润", "营收")):
        groups.extend(["growth_profit", "momentum_60d"])
    if any(token in text for token in ("小盘", "小市值", "规模", "市值")):
        groups.extend(["size_small"])
    if any(token in text for token in ("beta", "低贝塔")):
        groups.extend(["low_beta"])
    condition_fields = {condition.field for condition in plan.conditions}
    if condition_fields & {"pe", "pe_ttm", "pb", "ep", "bp", "valuation"}:
        groups.extend(["value_ep", "value_bp"])
    if condition_fields & {"roe", "roe_ttm", "fundamentals"}:
        groups.extend(["quality_roe", "sharpe_60d"])
    if condition_fields & {"market_cap", "total_mv"}:
        groups.extend(["size_small"])
    if condition_fields & {"volatility_60d", "low_volatility_60d", "max_drawdown_90d"}:
        groups.extend(["low_volatility_60d", "max_drawdown_90d", "sharpe_60d"])
    if re.search(r"(?<![a-z])(?:pe|pb)(?![a-z])", text):
        groups.extend(["value_ep", "value_bp"])
    if not groups or any(
        token in text for token in ("均衡", "多因子", "分散", "quant", "因子")
    ):
        groups.extend(
            [
                "low_volatility_60d",
                "momentum_20d",
                "sharpe_60d",
                "max_drawdown_90d",
                "short_term_reversal_5d",
                "value_ep",
                "quality_roe",
            ]
        )
    available = factor_analysis.get("available_factors", {})
    result: list[str] = []
    for name in groups:
        if available.get(name) and name not in result:
            result.append(name)
    return result


def _recommended_candidate(method_text: str, pool: list[dict[str, Any]]) -> str | None:
    if not pool:
        return None
    ids = {item["candidate_id"] for item in pool}
    lower = method_text.lower()
    if any(token in lower for token in ("低波", "稳健", "保守", "防守")):
        preferred = "Q-LV"
    elif any(token in lower for token in ("动量", "趋势", "均衡", "多因子", "因子")):
        preferred = "Q-SCORE"
    else:
        preferred = "Q-EQ"
    if preferred in ids:
        return preferred
    return pool[0]["candidate_id"]


def _apply_conditions(
    all_symbols: list[str],
    snapshot: Snapshot,
    plan: StockSelectionPlan,
    *,
    series: dict[str, list[tuple[date, float]]] | None = None,
) -> tuple[list[str], list[dict[str, Any]], list[str], dict[str, Any]]:
    allowed = set(all_symbols)
    ignored: list[dict[str, Any]] = []
    notes: list[str] = []
    applied: list[str] = []
    zero_match: list[str] = []
    hard_excluded: set[str] = set()
    metadata = _metadata_map(snapshot, all_symbols)
    industry_map: dict[str, str] = {}
    for symbol in all_symbols:
        raw_industry = snapshot.stock_industries.get(symbol)
        if not raw_industry:
            raw_industry = metadata.get(symbol, {}).get("industry")
        if raw_industry:
            industry_map[symbol] = normalize_industry_name(raw_industry)
    price_series = (
        series if series is not None else _price_series(snapshot, set(all_symbols))
    )
    at_date = (
        snapshot.lookback_window.end
        if snapshot.lookback_window
        else snapshot.as_of
    )
    price_values: dict[str, dict[str, float]] = {}
    for symbol in all_symbols:
        bars = price_series.get(symbol, [])
        values = _compute_price_factors(bars, at_date)
        if bars:
            last_day, last_close = bars[-1]
            if last_day <= at_date:
                values["close"] = last_close
        price_values[symbol] = {
            key: float(value)
            for key, value in values.items()
            if value is not None and math.isfinite(float(value))
        }
    for condition in plan.conditions:
        if condition.field == "max_stock_weight":
            continue
        if not condition.executable:
            ignored.append(condition.model_dump(mode="json"))
            notes.append(f"未执行条件 {condition.field}: {condition.rationale}")
            continue
        field = condition.field
        operator = condition.operator
        values = condition.value
        if field == "symbol" and operator in {"in", "not_in", "eq", "ne"}:
            target = values if isinstance(values, list) else [values]
            codes = {str(item) for item in target}
            if operator in {"in", "eq"}:
                new_allowed = {symbol for symbol in allowed if symbol in codes}
                if not new_allowed and allowed:
                    notes.append(
                        f"股票池条件 symbol {operator} 未匹配任何快照标的。"
                    )
                allowed = new_allowed
            else:
                new_allowed = {symbol for symbol in allowed if symbol not in codes}
                removed = allowed - new_allowed
                hard_excluded |= removed
                if removed:
                    applied.append("symbol")
                if not new_allowed and allowed:
                    zero_match.append("symbol")
                allowed = new_allowed
            if not allowed:
                break
            continue
        if field == "industry" and operator in {"in", "not_in", "eq", "ne"}:
            target = values if isinstance(values, list) else [values]
            wanted = {normalize_industry_name(item) for item in target}
            if not any(industry_map.get(symbol) for symbol in allowed):
                ignored.append(condition.model_dump(mode="json"))
                notes.append("条件 industry 缺少可用行业分类，未执行。")
                continue
            if operator in {"in", "eq"}:
                new_allowed = {
                    symbol
                    for symbol in allowed
                    if industry_map.get(symbol) in wanted
                }
            else:
                new_allowed = {
                    symbol
                    for symbol in allowed
                    if industry_map.get(symbol) is not None
                    and industry_map.get(symbol) not in wanted
                }
            removed = allowed - new_allowed
            applied.append("industry")
            if operator in {"not_in", "ne"}:
                hard_excluded |= removed
            if not new_allowed and allowed:
                zero_match.append("industry")
            allowed = new_allowed
            if not allowed:
                break
            continue
        present: dict[str, Any] = {}
        for symbol in allowed:
            value = _condition_value(
                symbol,
                field,
                price_values=price_values,
                industry_map=industry_map,
                metadata=metadata,
            )
            if value is not None:
                present[symbol] = value
        if not present:
            ignored.append(condition.model_dump(mode="json"))
            notes.append(f"条件 {field} 没有可用字段数据，未执行。")
            continue
        matched = {
            symbol
            for symbol in allowed
            if _matches(present.get(symbol), operator, values)
        }
        removed = allowed - matched
        applied.append(field)
        if operator in {"not_in", "ne"}:
            hard_excluded |= removed
        if not matched and allowed:
            zero_match.append(field)
        allowed = matched
        if not allowed:
            break
    state = {
        "applied": list(dict.fromkeys(applied)),
        "zero_match": list(dict.fromkeys(zero_match)),
        "hard_excluded": sorted(hard_excluded),
    }
    return sorted(allowed), ignored, notes, state


def _name_looks_st(name: Any) -> bool | None:
    if not isinstance(name, str) or not name.strip():
        return None
    upper = name.strip().upper()
    if upper.startswith(("ST", "*ST", "SST", "S*ST")) or "*ST" in upper:
        return True
    return False


def _coerce_bool(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "yes", "y", "是", "st", "*st"}:
            return True
        if low in {"false", "0", "no", "n", "否", "none", "null", ""}:
            return False
    return value


def _eq_match(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return _coerce_bool(left) == _coerce_bool(right)
    if left == right:
        return True
    try:
        return float(left) == float(right)
    except (TypeError, ValueError):
        return False


def _condition_value(
    symbol: str,
    field: str,
    *,
    price_values: dict[str, dict[str, float]],
    industry_map: dict[str, str],
    metadata: dict[str, dict[str, Any]],
) -> Any:
    if field in _PRICE_CONDITION_ALIASES:
        return price_values.get(symbol, {}).get(
            _PRICE_CONDITION_ALIASES[field]
        )
    if field == "industry":
        return industry_map.get(symbol)
    meta = metadata.get(symbol, {})
    direct = _lookup_metadata_value(meta, field)
    if direct is not None:
        return _normalize_percent_metric(field, direct)
    computed = _metadata_factor_values(meta)
    if field in {"pe", "pe_ttm"}:
        ep = computed.get("value_ep")
        if ep is not None and ep > 0:
            return 1.0 / ep
        return None
    if field == "pb":
        bp = computed.get("value_bp")
        if bp is not None and bp > 0:
            return 1.0 / bp
        return None
    computed_alias = {
        "ep": "value_ep",
        "value_ep": "value_ep",
        "bp": "value_bp",
        "value_bp": "value_bp",
        "roe": "quality_roe",
        "roe_ttm": "quality_roe",
        "quality_roe": "quality_roe",
        "net_profit_growth": "growth_profit",
        "profit_growth": "growth_profit",
        "growth_profit": "growth_profit",
        "revenue_growth": "growth_profit",
        "beta": "low_beta",
        "low_beta": "low_beta",
        "size_small": "size_small",
    }
    key = computed_alias.get(field)
    if key is not None:
        return _normalize_percent_metric(field, computed.get(key))
    return None


def _lookup_metadata_value(meta: dict[str, Any], field: str) -> Any:
    if field in meta and meta[field] is not None:
        return meta[field]
    aliases = {
        "pe": ("pe_ttm", "pe"),
        "pe_ttm": ("pe_ttm", "pe"),
        "pb": ("pb",),
        "ps_ttm": ("ps_ttm",),
        "ep": ("ep",),
        "bp": ("bp",),
        "roe": ("roe", "roe_ttm"),
        "roe_ttm": ("roe_ttm", "roe"),
        "quality_roe": ("roe", "roe_ttm"),
        "market_cap": ("market_cap", "total_mv"),
        "total_mv": ("total_mv", "market_cap"),
        "net_profit_growth": ("net_profit_growth", "profit_growth"),
        "profit_growth": ("profit_growth", "net_profit_growth"),
        "revenue_growth": ("revenue_growth",),
        "debt_ratio": ("debt_ratio",),
        "beta": ("beta",),
    }
    for alias in aliases.get(field, ()):
        if alias in meta and meta[alias] is not None:
            return meta[alias]
    if field == "is_st":
        derived = _name_looks_st(meta.get("name"))
        if derived is not None:
            return derived
    return None


def _matches(value: Any, operator: str, target: Any) -> bool:
    if value is None:
        return False
    try:
        if operator == "exists":
            return True
        if operator in {"in", "not_in"}:
            values = target if isinstance(target, list) else [target]
            if operator == "in":
                return any(_eq_match(value, item) for item in values)
            return not any(_eq_match(value, item) for item in values)
        if operator == "eq":
            return _eq_match(value, target)
        if operator == "ne":
            return not _eq_match(value, target)
        number = float(value)
        if operator == "gt":
            return number > float(target)
        if operator == "gte":
            return number >= float(target)
        if operator == "lt":
            return number < float(target)
        if operator == "lte":
            return number <= float(target)
        if operator == "between" and isinstance(target, list) and len(target) == 2:
            return float(target[0]) <= number <= float(target[1])
    except (TypeError, ValueError):
        return False
    return False


def _metadata_map(snapshot: Snapshot, symbols: list[str]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    additional = snapshot.additional_data or {}
    for symbol in symbols:
        merged: dict[str, Any] = {}
        for section in ("metadata", "valuation", "fundamentals", "market_cap"):
            payload = additional.get(section)
            if isinstance(payload, dict):
                if symbol in payload and isinstance(payload[symbol], dict):
                    merged.update(payload[symbol])
                if section == "metadata" and isinstance(payload.get("symbols"), dict):
                    item = payload["symbols"].get(symbol)
                    if isinstance(item, dict):
                        merged.update(item)
        if symbol in additional and isinstance(additional[symbol], dict):
            merged.update(additional[symbol])
        if symbol in snapshot.stock_metadata:
            merged.update(snapshot.stock_metadata[symbol])
        result[symbol] = merged
    return result


def _available_metadata_factors(metadata: dict[str, dict[str, Any]]) -> dict[str, bool]:
    availability: dict[str, int] = {item.name: 0 for item in METADATA_FACTORS}
    for values in metadata.values():
        raw = _metadata_factor_values(values)
        for name, value in raw.items():
            if value is not None:
                availability[name] = availability.get(name, 0) + 1
    return {
        name: count >= 2
        for name, count in availability.items()
    }


_PERCENT_METRIC_FIELDS = frozenset(
    {
        "roe",
        "roe_ttm",
        "quality_roe",
        "net_profit_growth",
        "profit_growth",
        "growth_profit",
        "revenue_growth",
        "debt_ratio",
    }
)


def _normalize_percent_metric(field: str, value: Any) -> Any:
    """把财务指标的百分数（如 ROE=15.2）统一为小数（0.152）。

    与 data.py 的 AKShareDataProvider 对齐：`stock_financial_analysis_indicator`
    的净资产收益率、净利润/营收增速、资产负债率均为百分数口径（0.9 表示
    0.9%，16 表示 16%，150 表示 150%），且适配器在 ask 结果中显式记录
    `unit/units=percent`。因此这里对元数据财务字段一律 /100，不再按数值
    大小猜测单位；用户自然语言“ROE>15%”在抽取时已转为小数 0.15。
    z-score 对统一缩放不敏感，因此不改变因子排序。
    """

    if field not in _PERCENT_METRIC_FIELDS or value is None:
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return value
    return number / 100.0


def _metadata_factor_values(values: dict[str, Any]) -> dict[str, float | None]:
    def number(*keys: str) -> float | None:
        for key in keys:
            value = values.get(key)
            if value is None:
                continue
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(parsed):
                return parsed
        return None

    ep = number("ep")
    if ep is None:
        pe = number("pe_ttm", "pe")
        ep = 1.0 / pe if pe is not None and pe > 0 else None
    bp = number("bp")
    if bp is None:
        pb = number("pb")
        bp = 1.0 / pb if pb is not None and pb > 0 else None
    # 这里保留适配器原始百分数口径；z-score 对统一缩放不敏感，条件比较在
    # `_condition_value` 中统一转成小数，避免重复缩放。
    roe = number("roe", "roe_ttm")
    growth = number("net_profit_growth", "profit_growth", "revenue_growth")
    market_cap = number("market_cap", "total_mv")
    size = math.log(market_cap) if market_cap is not None and market_cap > 0 else None
    beta = number("beta")
    return {
        "value_ep": ep,
        "value_bp": bp,
        "quality_roe": roe,
        "growth_profit": growth,
        "size_small": size,
        "low_beta": beta,
    }


def _price_series(
    snapshot: Snapshot,
    symbols: set[str],
) -> dict[str, list[tuple[date, float]]]:
    start = snapshot.lookback_window.start if snapshot.lookback_window else None
    end = snapshot.lookback_window.end if snapshot.lookback_window else snapshot.as_of
    series: dict[str, list[tuple[date, float]]] = {}
    for bar in snapshot.stock_prices:
        if bar.symbol not in symbols:
            continue
        if start is not None and bar.trade_date < start:
            continue
        if bar.trade_date > end or bar.close <= 0:
            continue
        series.setdefault(bar.symbol, []).append((bar.trade_date, float(bar.close)))
    for symbol in list(series):
        series[symbol].sort(key=lambda item: item[0])
        if len(series[symbol]) < 2:
            series.pop(symbol)
    return series


def _lookback_dates(snapshot: Snapshot, symbols: set[str]) -> list[date]:
    start = snapshot.lookback_window.start if snapshot.lookback_window else snapshot.fit_window.start
    end = snapshot.lookback_window.end if snapshot.lookback_window else snapshot.as_of
    dates = {
        bar.trade_date
        for bar in snapshot.stock_prices
        if bar.symbol in symbols and start <= bar.trade_date <= end
    }
    return sorted(dates)


def _compute_price_factors(
    bars: list[tuple[date, float]],
    at_date: date,
) -> dict[str, float | None]:
    history = [(day, close) for day, close in bars if day <= at_date]
    if len(history) < 2:
        return {item.name: None for item in PRICE_FACTORS}
    closes = [close for _, close in history]
    returns = [closes[index] / closes[index - 1] - 1.0 for index in range(1, len(closes))]

    def trailing_return(window: int) -> float | None:
        if len(closes) <= window or closes[-1 - window] <= 0:
            return None
        return closes[-1] / closes[-1 - window] - 1.0

    def window_returns(window: int) -> list[float]:
        return returns[-window:]

    volatility = None
    window = window_returns(60)
    if len(window) >= 20:
        mean = sum(window) / len(window)
        variance = sum((value - mean) ** 2 for value in window) / (len(window) - 1)
        volatility = math.sqrt(max(variance, 0.0) * 252.0)
    sharpe = None
    if len(window) >= 20:
        mean = sum(window) / len(window)
        if volatility and volatility > 1e-12:
            sharpe = mean * 252.0 / volatility
        else:
            sharpe = 0.0
    window_closes = closes[-91:] if len(closes) >= 91 else closes
    peak = window_closes[0]
    max_drawdown = 0.0
    for close in window_closes:
        peak = max(peak, close)
        max_drawdown = min(max_drawdown, close / peak - 1.0)
    return {
        "momentum_20d": trailing_return(20),
        "momentum_60d": trailing_return(60),
        "short_term_reversal_5d": trailing_return(5),
        "low_volatility_60d": volatility,
        "max_drawdown_90d": max_drawdown if len(window_closes) >= 2 else None,
        "sharpe_60d": sharpe,
    }


def _factor_snapshot_values(
    series: dict[str, list[tuple[date, float]]],
    at_date: date,
    symbols: list[str],
    metadata: dict[str, dict[str, Any]],
) -> dict[str, dict[str, float]]:
    result: dict[str, dict[str, float]] = {}
    for symbol in symbols:
        bars = series.get(symbol, [])
        values = _compute_price_factors(bars, at_date)
        values.update(_metadata_factor_values(metadata.get(symbol, {})))
        result[symbol] = {
            key: float(value)
            for key, value in values.items()
            if value is not None and math.isfinite(float(value))
        }
    return result


def _mine_factor_ic(
    series: dict[str, list[tuple[date, float]]],
    lookback_dates: list[date],
    metadata: dict[str, dict[str, Any]],
    available_metadata_factors: dict[str, bool],
) -> dict[str, Any]:
    factors: list[FactorSpec] = [
        *PRICE_FACTORS,
        *(item for item in METADATA_FACTORS if available_metadata_factors.get(item.name)),
    ]
    all_factors = list(factors)
    # 元数据因子（估值/财务/规模/Beta）只有 as_of 截面值，没有历史 PIT 序列；
    # 用 as_of 值回填历史调仓日会产生前视偏差，因此历史 IC 只计算价格因子。
    ic_factors: list[FactorSpec] = list(PRICE_FACTORS)
    ic_series: dict[str, list[float]] = {item.name: [] for item in ic_factors}
    coverage: dict[str, int] = {item.name: 0 for item in ic_factors}
    sample_dates = _rebalance_dates(lookback_dates)
    price_factor_names = {item.name for item in PRICE_FACTORS}
    date_index = {day: index for index, day in enumerate(lookback_dates)}
    actual_windows = 0
    for at_date in sample_dates:
        base_index = date_index.get(at_date)
        if base_index is None:
            continue
        future_index = base_index + 5
        if future_index >= len(lookback_dates):
            continue
        actual_windows += 1
        future_date = lookback_dates[future_index]
        factor_values: dict[str, dict[str, float]] = {}
        forward_returns: dict[str, float] = {}
        for symbol, bars in series.items():
            values = _compute_price_factors(bars, at_date)
            factor_values[symbol] = {
                key: float(value)
                for key, value in values.items()
                if value is not None and math.isfinite(float(value))
            }
            start_close = _close_on_or_before(bars, at_date)
            end_close = _close_on_or_before(bars, future_date)
            if start_close and end_close and start_close > 0:
                forward_returns[symbol] = end_close / start_close - 1.0
        if len(forward_returns) < 3:
            continue
        for spec in ic_factors:
            pairs = [
                (factor_values[symbol][spec.name], forward_returns[symbol])
                for symbol in forward_returns
                if spec.name in factor_values.get(symbol, {})
            ]
            if len(pairs) < 3:
                continue
            ic = _spearman(
                [item[0] for item in pairs],
                [item[1] for item in pairs],
            )
            if ic is None:
                continue
            ic_series[spec.name].append(ic)
            coverage[spec.name] += 1

    analysis_items: list[dict[str, Any]] = []
    available_factors: dict[str, bool] = {}
    for spec in all_factors:
        values = ic_series.get(spec.name, [])
        is_metadata = spec.source == "metadata"
        mean = sum(values) / len(values) if values else None
        std = None
        icir = None
        t_stat = None
        positive_ratio = None
        aligned_mean = None
        aligned_icir = None
        aligned_t_stat = None
        same_direction_ratio = None
        direction_consistent = None
        if len(values) > 1:
            std = math.sqrt(
                sum((value - mean) ** 2 for value in values) / (len(values) - 1)
            )
            if std > 1e-12:
                icir = mean / std
                t_stat = icir * math.sqrt(len(values))
            positive_ratio = sum(value > 0 for value in values) / len(values)
        elif len(values) == 1:
            positive_ratio = 1.0 if values[0] > 0 else 0.0
        if values:
            aligned_mean = mean * spec.direction if mean is not None else None
            aligned_icir = (
                icir * spec.direction if icir is not None else None
            )
            aligned_t_stat = (
                t_stat * spec.direction if t_stat is not None else None
            )
            same_direction_ratio = sum(
                value * spec.direction > 0 for value in values
            ) / len(values)
            if aligned_mean is not None:
                direction_consistent = bool(
                    aligned_mean > 0
                    and (
                        aligned_icir is None
                        or aligned_icir > 0
                    )
                )
        # 价格因子只要有共同横截面数据就可用；元数据因子由数据可得性决定。
        is_available = (
            spec.name in price_factor_names
        ) or (
            spec.source == "metadata" and available_metadata_factors.get(spec.name, False)
        )
        available_factors[spec.name] = bool(is_available)
        analysis_items.append(
            {
                "name": spec.name,
                "label": spec.label,
                "category": spec.category,
                "direction": spec.direction,
                "source": spec.source,
                "rationale": spec.rationale,
                "available": bool(is_available),
                "ic_mean": mean,
                "ic_std": std,
                "icir": icir,
                "t_stat": t_stat,
                "positive_ratio": positive_ratio,
                "ic_mean_aligned": aligned_mean,
                "icir_aligned": aligned_icir,
                "t_stat_aligned": aligned_t_stat,
                "same_direction_ratio": same_direction_ratio,
                "direction_consistent": direction_consistent,
                "windows": len(values),
                "coverage": coverage.get(spec.name, 0),
                "ic_history_available": not is_metadata,
                "ic_status": "as_of_only" if is_metadata else "historical",
            }
        )
    return {
        "factors": analysis_items,
        "available_factors": available_factors,
        "ic_method": (
            "仅价格因子计算 Spearman Rank IC；5个交易日远期收益；周期间隔5个交易日，"
            "重叠窗口仅用于描述性统计。元数据因子只有 as_of 截面值，不计算历史 IC。"
        ),
        "preprocessing": [
            "截面 MAD（k=5）缩尾",
            "Z-score 标准化（分数未做行业/市值中性化时仅作为相对排序）；缺失因子按中性 0 处理",
            "因子方向按经济学先验统一对齐（score = direction × z-score）；IC 同时给出原始值与方向对齐值",
        ],
        "sample_windows": actual_windows,
        "limitations": [
            "默认回看窗口约90个交易日，IC/ICIR 的统计功效有限。",
            "样本窗口重叠，未做 Newey-West 调整、多重检验校正或独立样本外验证；结果只能作为候选构建依据。",
            "估值/财务/规模/Beta 等元数据因子只有 as_of 截面值，没有历史 PIT 序列；"
            "为避免前视偏差，其历史 Rank IC/ICIR 置空，仅用于 as_of 截面评分与暴露。",
            "正负方向按经济学先验固定，不按样本内 IC 自动翻转；若方向对齐 IC 为负，说明短窗口内因子与先验方向不一致。",
            "缺少成交量、财务、估值和行业更细分类时，相关因子不可用。",
            "未获取历史 ST、停牌、涨跌停封板与次新股标记，未执行实盘可交易性硬过滤。",
            "未做行业/市值中性化和交易成本/换手约束，因子暴露不代表实盘归因。",
        ],
    }


def _rebalance_dates(dates: list[date]) -> list[date]:
    if not dates:
        return []
    if len(dates) < 26:
        # 短窗口下从后往前取可用调仓日，保证至少留出 5 个交易日远期收益。
        last = len(dates) - 6
        if last < 1:
            return []
        indices = list(range(last, 4, -5))[:4]
        return [dates[index] for index in reversed(indices)]
    result: list[date] = []
    index = 20
    while index < len(dates) - 5:
        result.append(dates[index])
        index += 5
    return result


def _close_on_or_before(
    bars: list[tuple[date, float]],
    target: date,
) -> float | None:
    result = None
    for day, close in bars:
        if day > target:
            break
        result = close
    return result


def _spearman(left: list[float], right: list[float]) -> float | None:
    if len(left) != len(right) or len(left) < 3:
        return None
    left_rank = _ranks(left)
    right_rank = _ranks(right)
    mean_left = sum(left_rank) / len(left_rank)
    mean_right = sum(right_rank) / len(right_rank)
    numerator = sum(
        (a - mean_left) * (b - mean_right)
        for a, b in zip(left_rank, right_rank)
    )
    denominator_left = math.sqrt(
        sum((a - mean_left) ** 2 for a in left_rank)
    )
    denominator_right = math.sqrt(
        sum((b - mean_right) ** 2 for b in right_rank)
    )
    if denominator_left <= 1e-15 or denominator_right <= 1e-15:
        return None
    return numerator / (denominator_left * denominator_right)


def _ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda index: values[index])
    ranks = [0.0] * len(values)
    index = 0
    while index < len(order):
        end = index + 1
        while end < len(order) and values[order[end]] == values[order[index]]:
            end += 1
        average = (index + 1 + end) / 2.0
        for position in range(index, end):
            ranks[order[position]] = average
        index = end
    return ranks


def _cross_sectional_scores(
    raw_values: dict[str, dict[str, float]],
    symbols: list[str],
    selected_factors: list[str],
) -> dict[str, Any]:
    specs = {item.name: item for item in (*PRICE_FACTORS, *METADATA_FACTORS)}
    scores: dict[str, dict[str, float]] = {symbol: {} for symbol in symbols}
    scored_factors: list[str] = []
    for name in selected_factors:
        spec = specs.get(name)
        if spec is None:
            continue
        pairs = [
            (symbol, raw_values.get(symbol, {}).get(name))
            for symbol in symbols
        ]
        numeric = [(symbol, float(value)) for symbol, value in pairs if value is not None]
        if len(numeric) < 2:
            continue
        scored_factors.append(name)
        numeric = _winsorize_mad(numeric)
        mean = sum(value for _, value in numeric) / len(numeric)
        variance = (
            sum((value - mean) ** 2 for _, value in numeric) / (len(numeric) - 1)
        )
        std = math.sqrt(max(variance, 0.0))
        if std <= 1e-15:
            for symbol, _ in numeric:
                scores[symbol][name] = 0.0
            continue
        for symbol, value in numeric:
            z_score = (value - mean) / std
            scores[symbol][name] = round(z_score * spec.direction, 10)
    factor_count = len(scored_factors)
    composites: dict[str, float] = {}
    for symbol in symbols:
        # 按全部已评分因子数取平均：缺失因子按中性 0 处理，避免因缺失值而
        # 只对剩余因子重新归一化、扭曲个股排序。
        values = list(scores.get(symbol, {}).values())
        composites[symbol] = sum(values) / factor_count if factor_count else 0.0
    return {
        "scores": scores,
        "composites": composites,
        "raw_values": raw_values,
        "factor_count": factor_count,
        "scored_factors": scored_factors,
    }


def _winsorize_mad(
    numeric: list[tuple[str, float]],
    k: float = 5.0,
) -> list[tuple[str, float]]:
    values = sorted(value for _, value in numeric)
    count = len(values)
    if count < 3:
        return numeric
    median = (
        values[count // 2]
        if count % 2
        else (values[count // 2 - 1] + values[count // 2]) / 2.0
    )
    deviations = sorted(abs(value - median) for value in values)
    mad = (
        deviations[count // 2]
        if count % 2
        else (deviations[count // 2 - 1] + deviations[count // 2]) / 2.0
    )
    if mad <= 1e-15:
        return numeric
    low = median - k * mad
    high = median + k * mad
    return [
        (symbol, min(high, max(low, value)))
        for symbol, value in numeric
    ]


def _select_symbols(
    symbols: list[str],
    composites: dict[str, float],
    count: int,
) -> list[str]:
    return sorted(
        symbols,
        key=lambda symbol: (-composites.get(symbol, 0.0), symbol),
    )[:count]


def _raw_weights(
    weighting: str,
    selected: list[str],
    composites: dict[str, float],
    raw_values: dict[str, dict[str, float]],
) -> dict[str, float]:
    if weighting == "equal":
        return {symbol: 1.0 for symbol in selected}
    if weighting == "inverse_volatility":
        raw: dict[str, float] = {}
        for symbol in selected:
            volatility = raw_values.get(symbol, {}).get("low_volatility_60d")
            raw[symbol] = 1.0 / max(float(volatility), 1e-6) if volatility else 1.0
        return raw
    selected_composites = {
        symbol: composites.get(symbol, 0.0) for symbol in selected
    }
    floor = min(selected_composites.values()) if selected_composites else 0.0
    return {
        symbol: max(0.1, value - floor + 1.0)
        for symbol, value in selected_composites.items()
    }


def _capped_weights(
    raw_weights: dict[str, float],
    total: float,
    cap: float,
) -> dict[str, float]:
    if not raw_weights:
        return {}
    target_total = min(total, cap * len(raw_weights))
    result = {symbol: 0.0 for symbol in raw_weights}
    active = {symbol for symbol, value in raw_weights.items() if value > 0}
    if not active:
        active = set(raw_weights)
        raw_weights = {symbol: 1.0 for symbol in raw_weights}
    remaining = target_total
    while active and remaining > 1e-15:
        raw_sum = sum(max(0.0, raw_weights[symbol]) for symbol in active)
        if raw_sum <= 0:
            shares = {symbol: remaining / len(active) for symbol in active}
        else:
            shares = {
                symbol: remaining * max(0.0, raw_weights[symbol]) / raw_sum
                for symbol in active
            }
        over = {
            symbol for symbol, weight in shares.items() if weight > cap + 1e-12
        }
        if not over:
            for symbol, weight in shares.items():
                result[symbol] += weight
            remaining = 0.0
            break
        for symbol in over:
            room = cap - result[symbol]
            if room > 0:
                result[symbol] += room
                remaining -= room
        active -= over
    if remaining > 1e-9:
        for symbol in sorted(result):
            room = cap - result[symbol]
            if room > 1e-12:
                addition = min(room, remaining)
                result[symbol] += addition
                remaining -= addition
                if remaining <= 1e-9:
                    break
    rounded = {symbol: round(weight, 12) for symbol, weight in result.items()}
    if sum(rounded.values()) > 1.0:
        excess = sum(rounded.values()) - 1.0
        for symbol in sorted(rounded, key=lambda key: rounded[key], reverse=True):
            reduction = min(rounded[symbol], excess)
            rounded[symbol] = round(rounded[symbol] - reduction, 12)
            excess -= reduction
            if excess <= 1e-12:
                break
    return rounded


def _portfolio_factor_exposures(
    selected: list[str],
    weights: dict[str, float],
    scores: dict[str, dict[str, float]],
    factor_names: list[str],
) -> dict[str, float]:
    exposures: dict[str, float] = {}
    for name in factor_names:
        value = 0.0
        for symbol in selected:
            weight = weights.get(symbol, 0.0)
            value += weight * scores.get(symbol, {}).get(name, 0.0)
        exposures[name] = round(value, 10)
    return exposures


def _missing_data_requests(
    plan: StockSelectionPlan,
    intent: ParsedIntent | None,
    symbols: list[str],
    snapshot: Snapshot,
    factor_analysis: dict[str, Any],
) -> list[DataRequest]:
    requests: list[DataRequest] = []
    unavailable = [
        condition for condition in plan.conditions if not condition.executable
    ]
    text = _strategy_text(intent, plan)
    lower_text = text.lower()
    need_valuation = any(
        condition.field
        in {"valuation", "pe", "pe_ttm", "pb", "ps_ttm", "ep", "bp"}
        for condition in unavailable
    ) or any(
        token in text
        for token in ("价值", "低估", "估值", "市盈率", "市净率")
    ) or bool(re.search(r"(?<![a-z])(?:pe|pb)(?![a-z])", lower_text))
    need_market_cap = any(
        condition.field in {"market_cap", "total_mv"} for condition in unavailable
    ) or any(
        token in text
        for token in ("小盘", "小市值", "大盘", "大市值", "流通市值", "总市值", "市值")
    )
    need_fundamentals = any(
        condition.field
        in {
            "fundamentals",
            "roe",
            "roe_ttm",
            "quality",
            "growth",
            "net_profit_growth",
            "profit_growth",
            "revenue_growth",
            "debt_ratio",
        }
        for condition in unavailable
    ) or any(
        token in text
        for token in (
            "质量",
            "成长",
            "盈利",
            "roe",
            "利润增长",
            "净利润",
            "营收",
            "毛利率",
            "负债率",
            "净资产收益率",
        )
    )
    # 仅在 ST/名称/行业条件确实不可执行（或行业映射缺失）时才请求元数据；
    # 若 is_st 条件已可执行（例如已通过元数据剔除 *ST），不得仅凭原文再次 ask。
    need_metadata = any(
        condition.field in {"is_st", "name", "industry", "listing_date"}
        for condition in unavailable
    )
    available = factor_analysis.get("available_factors", {})
    metadata_map = _metadata_map(snapshot, symbols)
    has_market_cap = any(
        "market_cap" in values or "total_mv" in values
        for values in metadata_map.values()
    )
    need_value_data = (need_valuation and not available.get("value_ep")) or (
        need_market_cap and not has_market_cap
    )
    if need_value_data:
        fields = ["pe_ttm", "pb", "ps_ttm", "total_mv"]
        if need_market_cap:
            fields = ["total_mv", "ps_ttm", *fields]
        reasons = []
        if need_valuation and not available.get("value_ep"):
            reasons.append("用户要求价值/估值筛选或明确给出 PE/PB 条件，当前快照缺少 as_of 前估值数据。")
        if need_market_cap and not has_market_cap:
            reasons.append("用户要求规模/市值偏好，当前快照缺少 as_of 前总市值或流通市值。")
        requests.append(
            DataRequest(
                requester="quant_research_researcher",
                dataset="valuation",
                symbols=symbols,
                fields=list(dict.fromkeys(fields)),
                reason="".join(reasons),
            )
        )
    if need_fundamentals and not available.get("quality_roe"):
        requests.append(
            DataRequest(
                requester="quant_research_researcher",
                dataset="fundamentals",
                symbols=symbols,
                fields=[
                    "roe",
                    "net_profit_growth",
                    "revenue_growth",
                    "debt_ratio",
                ],
                reason="用户要求质量/成长选股或明确给出 ROE 等阈值，当前快照缺少 as_of 前财务指标。",
            )
        )
    metadata_symbols: set[str] = set()
    metadata_reasons: list[str] = []
    if need_metadata:
        metadata_symbols.update(symbols)
        metadata_reasons.append("筛选条件需要股票名称、行业或 ST 状态元数据")
    missing_industry = [
        symbol
        for symbol in symbols
        if not snapshot.stock_industries.get(symbol)
        and not metadata_map.get(symbol, {}).get("industry")
    ]
    if missing_industry and any(
        condition.field == "industry" for condition in plan.conditions
    ):
        metadata_symbols.update(missing_industry)
        metadata_reasons.append(
            "部分股票缺少行业分类（" + "、".join(sorted(missing_industry)) + "）"
        )
    if metadata_reasons:
        required = need_metadata
        requests.append(
            DataRequest(
                requester="quant_research_researcher",
                dataset="stock_metadata",
                symbols=sorted(metadata_symbols or set(symbols)),
                fields=["name", "industry", "listing_date", "is_st"],
                reason="；".join(dict.fromkeys(metadata_reasons)) + "。",
                required=required,
            )
        )
    return requests


def compute_factor_exposures(
    snapshot: Snapshot,
    weights: dict[str, float],
    factor_names: list[str],
) -> dict[str, Any]:
    """基于快照原始价格/元数据独立重算组合因子暴露。

    供 risk.analyze 在候选缺少因子暴露或需要独立复核时使用。返回的暴露以
    候选权重加权（现金暴露为 0），与因子工具的组合暴露口径一致。
    """

    names = [str(name) for name in dict.fromkeys(factor_names) if str(name).strip()]
    symbols = list(
        dict.fromkeys(
            [
                *snapshot.user_universe,
                *[str(symbol) for symbol in weights if str(symbol).strip()],
            ]
        )
    )
    if not names or not symbols:
        return {
            "factor_exposures": {},
            "missing_factors": list(names),
            "missing_symbols": {},
            "at_date": (
                snapshot.lookback_window.end
                if snapshot.lookback_window
                else snapshot.as_of
            ).isoformat(),
        }
    series = _price_series(snapshot, set(symbols))
    metadata = _metadata_map(snapshot, symbols)
    at_date = (
        snapshot.lookback_window.end
        if snapshot.lookback_window
        else snapshot.as_of
    )
    raw_values = _factor_snapshot_values(series, at_date, symbols, metadata)
    cross = _cross_sectional_scores(raw_values, symbols, names)
    weighted_symbols = [
        str(symbol) for symbol in weights if str(symbol) in set(symbols)
    ]
    exposures: dict[str, float] = {}
    missing: list[str] = []
    missing_symbols: dict[str, list[str]] = {}
    for name in names:
        scored = {
            symbol for symbol in symbols if name in cross["scores"].get(symbol, {})
        }
        if not scored:
            missing.append(name)
            continue
        exposures[name] = _portfolio_factor_exposures(
            weighted_symbols,
            weights,
            cross["scores"],
            [name],
        )[name]
        absent = [symbol for symbol in weighted_symbols if symbol not in scored]
        if absent:
            missing_symbols[name] = sorted(absent)
    return {
        "factor_exposures": exposures,
        "missing_factors": missing,
        "missing_symbols": missing_symbols,
        "at_date": at_date.isoformat(),
    }
