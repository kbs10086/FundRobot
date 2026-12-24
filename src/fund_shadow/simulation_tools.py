from __future__ import annotations

import logging
import math
from typing import Any

from fund_shadow.interfaces import QuantEngine
from fund_shadow.schemas import (
    PortfolioCandidate,
    PortfolioMetrics,
    Snapshot,
    TaskRequest,
)

logger = logging.getLogger(__name__)

DEFAULT_INTENT_HOLDING_COUNT = 8
MAX_INTENT_HOLDING_COUNT = 30


def anchor_candidate(snapshot: Snapshot) -> PortfolioCandidate:
    """按最近一期披露的完整持仓构建研究员 1 的锚定组合。"""
    holdings = snapshot.holdings
    if not holdings:
        raise ValueError("快照没有可用披露持仓")
    weights: dict[str, float] = {}
    for item in holdings:
        weights[item.symbol] = weights.get(item.symbol, 0.0) + float(item.weight)
    total = sum(weights.values())
    if total > 1.0:
        weights = {symbol: weight / total for symbol, weight in weights.items()}
        cash_weight = 0.0
    else:
        cash_weight = 1.0 - total
    rounding = round(sum(weights.values()) + cash_weight, 12)
    if abs(rounding - 1.0) > 1e-9:
        cash_weight = max(0.0, 1.0 - sum(weights.values()))
    report_id = snapshot.complete_report_id or holdings[0].report_id
    return PortfolioCandidate(
        candidate_id="P1-A",
        task_mode=snapshot.task_mode,
        anchor_report_id=report_id,
        construction_parameters={
            "method": "latest_complete_disclosed_holdings",
            "complete_report_kind": snapshot.complete_report_kind,
            "complete_report_id": report_id,
            "complete_report_availability_date": (
                snapshot.complete_report_availability_date.isoformat()
                if snapshot.complete_report_availability_date
                else None
            ),
            "disclosed_stock_weight_total": round(total, 12),
            "cash_or_other_weight": round(cash_weight, 12),
            "rule": "未披露部分按现金处理，不归一化到 100%",
        },
        stock_weights={symbol: round(weight, 12) for symbol, weight in weights.items()},
        proxy_weights={},
        cash_weight=round(cash_weight, 12),
        constraints_check={"passed": False, "violations": []},
        metrics=None,
        rationale=(
            "以最新可得的中报/年报完整股票持仓直接锚定，未披露或非股票部分保留为现金。"
        ),
        assumptions=[
            "持仓权重来自公开披露的完整股票持仓。",
            "非股票资产在本次模拟中按现金处理。",
            "不使用 as_of 之后的数据。",
        ],
        key_risks=[
            "完整披露持仓存在时滞，基金经理可能已经调仓。",
            "债券、现金等非股票部分未按真实收益建模。",
        ],
        confidence="medium",
        evidence_refs=[snapshot.snapshot_id, report_id],
        owner="portfolio_researcher_1",
    )


def evaluate_candidate(
    snapshot: Snapshot,
    candidate: PortfolioCandidate,
    quant_engine: QuantEngine,
    *,
    allowed_universe: set[str] | None = None,
    max_stock_weight: float | None = None,
) -> PortfolioCandidate:
    candidate = candidate.model_copy(deep=True)
    violations = constraint_violations(
        candidate,
        allowed_universe=allowed_universe,
        max_stock_weight=max_stock_weight,
    )
    candidate.constraints_check = {"passed": not violations, "violations": violations}
    if violations:
        raise ValueError(f"候选 {candidate.candidate_id} 约束失败：{'；'.join(violations)}")
    metrics = quant_engine.evaluate_candidate(snapshot, candidate)
    candidate.metrics = PortfolioMetrics.model_validate(metrics)
    return candidate


def constraint_violations(
    candidate: PortfolioCandidate,
    *,
    allowed_universe: set[str] | None = None,
    max_stock_weight: float | None = None,
) -> list[str]:
    violations: list[str] = []
    if any(weight < 0 for weight in candidate.stock_weights.values()):
        violations.append("存在负权重")
    if any(weight < 0 for weight in candidate.proxy_weights.values()):
        violations.append("存在负代理权重")
    if candidate.cash_weight < 0:
        violations.append("现金权重为负")
    if allowed_universe is not None:
        outside = set(candidate.stock_weights) - allowed_universe
        if outside:
            violations.append("股票池外代码：" + ",".join(sorted(outside)))
    if max_stock_weight is not None:
        if any(
            weight > max_stock_weight + 1e-6
            for weight in candidate.stock_weights.values()
        ):
            violations.append("超过单票权重上限")
    total = (
        sum(candidate.stock_weights.values())
        + sum(candidate.proxy_weights.values())
        + candidate.cash_weight
    )
    if abs(total - 1.0) > 1e-6:
        violations.append("总权重不为 1")
    return violations


def build_anchor_tool_result(
    snapshot: Snapshot,
    quant_engine: QuantEngine,
    *,
    daily_mse_threshold: float,
    total_return_gap_threshold: float,
) -> dict[str, Any]:
    try:
        candidate = anchor_candidate(snapshot)
        candidate = evaluate_candidate(
            snapshot,
            candidate,
            quant_engine,
            allowed_universe={item.symbol for item in snapshot.holdings},
        )
    except Exception as exc:
        return {
            "tool": "anchor_simulation_tool",
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "candidate_pool": [],
        }
    metrics = candidate.metrics
    assert metrics is not None
    daily_mse = metrics.daily_mse
    total_gap = metrics.total_return_gap
    within_threshold = bool(
        daily_mse is not None
        and total_gap is not None
        and daily_mse <= daily_mse_threshold
        and abs(total_gap) <= total_return_gap_threshold
    )
    return {
        "tool": "anchor_simulation_tool",
        "ok": True,
        "anchor_candidate": candidate.model_dump(mode="json"),
        "anchor_metrics": metrics.model_dump(mode="json"),
        "lookback_window": (
            snapshot.lookback_window.model_dump(mode="json")
            if snapshot.lookback_window
            else None
        ),
        "thresholds": {
            "daily_mse": daily_mse_threshold,
            "abs_total_return_gap": total_return_gap_threshold,
        },
        "within_threshold": within_threshold,
        "notes": (
            "以上为最近一期完整披露持仓组合在回看窗口内的沙盒评估结果；"
            "daily_mse 为日收益差平方均值，total_return_gap=影子组合总收益-基金总收益。"
            "threshold 判定规则为：daily_mse ≤ 阈值 且 |total_return_gap| ≤ 阈值。"
        ),
    }


def build_r2_tool_result(
    snapshot: Snapshot,
    anchor: PortfolioCandidate,
    quant_engine: QuantEngine,
    *,
    max_stock_weight: float,
    daily_mse_threshold: float,
) -> dict[str, Any]:
    variants = [
        {
            "suffix": "A",
            "label": "稳健锚定优化",
            "anchor_regularization": 0.05,
            "cash_regularization": 0.05,
        },
        {
            "suffix": "B",
            "label": "贴近基金收益优化",
            "anchor_regularization": 0.005,
            "cash_regularization": 0.01,
        },
    ]
    pool: list[dict[str, Any]] = []
    errors: list[str] = []
    allowed_universe = set(anchor.stock_weights)
    for variant in variants:
        try:
            optimized = quant_engine.optimize_weights(
                snapshot,
                anchor,
                max_stock_weight=max_stock_weight,
                anchor_regularization=variant["anchor_regularization"],
                cash_regularization=variant["cash_regularization"],
                iterations=3000,
            )
            weights = _finalize_weights(optimized["weights"])
            cash_weight = max(0.0, 1.0 - sum(weights.values()))
            candidate = PortfolioCandidate(
                candidate_id=f"P2-{variant['suffix']}",
                task_mode=snapshot.task_mode,
                anchor_report_id=anchor.anchor_report_id,
                construction_parameters={
                    "method": "anchor_constrained_weight_optimization",
                    "label": variant["label"],
                    "base_candidate_id": anchor.candidate_id,
                    "optimizer": "projected_gradient_descent",
                    "anchor_regularization": variant["anchor_regularization"],
                    "cash_regularization": variant["cash_regularization"],
                    "max_stock_weight": max_stock_weight,
                    "lookback_window": (
                        snapshot.lookback_window.model_dump(mode="json")
                        if snapshot.lookback_window
                        else None
                    ),
                    "optimizer_daily_mse": optimized.get("daily_mse"),
                    "optimizer_lookback_days": optimized.get("lookback_days"),
                },
                stock_weights=weights,
                proxy_weights={},
                cash_weight=round(cash_weight, 12),
                constraints_check={"passed": False, "violations": []},
                metrics=None,
                rationale=(
                    f"{variant['label']}：以完整披露持仓为起点，在回看窗口内最小化组合与基金"
                    "日收益的 MSE，并保留与披露权重的正则约束。"
                ),
                assumptions=[
                    "股票池限定为最近一期完整披露持仓。",
                    "非股票部分沿用现金收益为 0 的假设。",
                ],
                key_risks=[
                    "在短窗口内优化权重可能过拟合基金历史净值。",
                    "权重偏离披露持仓的幅度需要在报告中明确。",
                ],
                confidence="medium",
                evidence_refs=[snapshot.snapshot_id, anchor.anchor_report_id or ""],
                owner="portfolio_researcher_2",
            )
            candidate = evaluate_candidate(
                snapshot,
                candidate,
                quant_engine,
                allowed_universe=allowed_universe,
                max_stock_weight=max_stock_weight,
            )
            pool.append(candidate.model_dump(mode="json"))
        except Exception as exc:
            errors.append(f"{variant['suffix']}: {type(exc).__name__}: {exc}")
    best_id = None
    if pool:
        best = min(
            pool,
            key=lambda item: (
                (item.get("metrics") or {}).get("daily_mse")
                if (item.get("metrics") or {}).get("daily_mse") is not None
                else float("inf")
            ),
        )
        best_id = best["candidate_id"]
    return {
        "tool": "r2_weight_optimizer",
        "ok": bool(pool),
        "candidate_pool": pool,
        "recommended_candidate_id": best_id,
        "thresholds": {"daily_mse": daily_mse_threshold},
        "errors": errors,
        "notes": (
            "candidate_pool 由运行时沙盒中的投影梯度优化器生成，权重仅在最近一期完整持仓"
            "股票范围内调整；请选择与基金实际收益最接近且偏离合理的一个候选。"
        ),
    }


def build_r3_tool_result(
    snapshot: Snapshot,
    anchor: PortfolioCandidate,
    quant_engine: QuantEngine,
    *,
    max_stock_weight: float,
    daily_mse_threshold: float,
    universe: list[str] | None = None,
) -> dict[str, Any]:
    price_symbols = {bar.symbol for bar in snapshot.stock_prices}
    if universe is not None:
        universe = [symbol for symbol in dict.fromkeys(universe) if symbol in price_symbols]
        universe_source = "user_universe"
    else:
        universe = [symbol for symbol in anchor.stock_weights]
        universe_source = "fund_holdings"
    if not universe:
        return {
            "tool": "r3_industry_strategy_builder",
            "ok": False,
            "candidate_pool": [],
            "recommended_candidate_id": None,
            "thresholds": {"daily_mse": daily_mse_threshold},
            "errors": ["研究员3的候选股票池为空"],
            "notes": "没有可用于构造行业贴合候选的股票池。",
        }
    industries = {
        symbol: snapshot.stock_industries.get(symbol)
        for symbol in universe
    }
    industry_map = {
        item.industry.strip(): float(item.weight)
        for item in snapshot.industry_allocation
        if item.industry.strip()
    }
    total_industry_weight = min(1.0, sum(industry_map.values()))
    groups: dict[str, list[str]] = {}
    for symbol in universe:
        industry = industries.get(symbol) or "未分类"
        groups.setdefault(industry, []).append(symbol)
    if not industry_map:
        industry_map = {"全部持仓": 1.0}
        groups = {"全部持仓": universe}
        total_industry_weight = sum(anchor.stock_weights.values())
    elif not any(industry in industry_map for industry in groups):
        # 行业名称无法匹配时退回完整持仓等权/动量候选，并在参数中说明。
        industry_map = {"全部持仓": sum(anchor.stock_weights.values())}
        groups = {"全部持仓": universe}
        total_industry_weight = sum(anchor.stock_weights.values())

    lookback_growth = _lookback_growth(snapshot, universe)
    equal_raw = {symbol: 1.0 for symbol in universe}
    anchor_raw = {symbol: max(0.0, anchor.stock_weights.get(symbol, 0.0)) for symbol in universe}
    momentum_raw = {
        symbol: max(lookback_growth.get(symbol, 0.0), 0.0) for symbol in universe
    }
    if sum(momentum_raw.values()) <= 0:
        momentum_raw = dict(equal_raw)

    variant_specs = [
        ("A", anchor_raw, "按行业目标分配、行业内沿用完整披露权重"),
        ("B", equal_raw, "按行业目标分配、行业内等权"),
        ("C", momentum_raw, "按行业目标分配、行业内按回看窗口动量倾斜"),
    ]
    pool: list[dict[str, Any]] = []
    errors: list[str] = []
    for suffix, raw_weights, label in variant_specs:
        try:
            weights: dict[str, float] = {symbol: 0.0 for symbol in universe}
            missing_industries: list[str] = []
            for industry, target_weight in industry_map.items():
                group = groups.get(industry)
                if not group:
                    if target_weight > 0:
                        missing_industries.append(industry)
                    continue
                raw_group = {
                    symbol: max(0.0, raw_weights.get(symbol, 0.0))
                    for symbol in group
                }
                if sum(raw_group.values()) <= 0:
                    raw_group = {symbol: 1.0 for symbol in group}
                try:
                    allocated = _allocate_with_cap(raw_group, target_weight, max_stock_weight)
                except ValueError:
                    allocated = {
                        symbol: min(max_stock_weight, max(0.0, raw_group[symbol]))
                        for symbol in group
                    }
                    allocated = _normalize_if_needed(allocated, target_weight)
                for symbol, weight in allocated.items():
                    weights[symbol] = round(weight, 12)
            weights = _finalize_weights(weights)
            cash_weight = max(0.0, 1.0 - sum(weights.values()))
            candidate = PortfolioCandidate(
                candidate_id=f"P3-{suffix}",
                task_mode=snapshot.task_mode,
                anchor_report_id=anchor.anchor_report_id,
                construction_parameters={
                    "method": "industry_allocation_guided_portfolio",
                    "label": label,
                    "industry_allocation": industry_map,
                    "industry_allocation_total": round(total_industry_weight, 12),
                    "industry_groups": {
                        industry: group for industry, group in groups.items()
                    },
                    "stock_industries": industries,
                    "max_stock_weight": max_stock_weight,
                    "universe_source": universe_source,
                    "missing_industries": missing_industries,
                    "lookback_window": (
                        snapshot.lookback_window.model_dump(mode="json")
                        if snapshot.lookback_window
                        else None
                    ),
                },
                stock_weights=weights,
                proxy_weights={},
                cash_weight=round(cash_weight, 12),
                constraints_check={"passed": False, "violations": []},
                metrics=None,
                rationale=(
                    f"{label}：以基金公开行业配置为目标，以最近一期完整披露持仓股票"
                    "为可选股票池，构造行业贴合型候选。"
                ),
                assumptions=[
                    "行业分类使用公开股票行业门类数据。",
                    "行业配置来自 as_of 前最近一期可得基金报告。",
                ],
                key_risks=[
                    "行业目标可能滞后于基金经理最新观点。",
                    "若某行业没有可用的完整持仓股票，该行业目标暂留为现金。",
                ],
                confidence="medium",
                evidence_refs=[snapshot.snapshot_id, anchor.anchor_report_id or ""],
                owner="portfolio_researcher_3",
            )
            candidate = evaluate_candidate(
                snapshot,
                candidate,
                quant_engine,
                allowed_universe=set(universe),
                max_stock_weight=max_stock_weight,
            )
            pool.append(candidate.model_dump(mode="json"))
        except Exception as exc:
            errors.append(f"{suffix}: {type(exc).__name__}: {exc}")
    best_id = None
    if pool:
        best = min(
            pool,
            key=lambda item: (
                (item.get("metrics") or {}).get("daily_mse")
                if (item.get("metrics") or {}).get("daily_mse") is not None
                else float("inf")
            ),
        )
        best_id = best["candidate_id"]
    return {
        "tool": "r3_industry_strategy_builder",
        "ok": bool(pool),
        "candidate_pool": pool,
        "recommended_candidate_id": best_id,
        "thresholds": {"daily_mse": daily_mse_threshold},
        "universe_source": universe_source,
        "errors": errors,
        "notes": (
            "candidate_pool 按基金行业配置目标构造，行业内分别采用披露权重、等权和"
            "回看窗口动量三种分配；请选择与基金实际收益最接近且符合投资策略说明的候选。"
        ),
    }


def build_intent_tool_result(
    snapshot: Snapshot,
    request: TaskRequest,
    quant_engine: QuantEngine,
    *,
    max_stock_weight: float,
) -> dict[str, Any]:
    """研究员 3 在没有模仿基金时，按投资意向从用户股票池构建候选组合。"""
    price_symbols = {bar.symbol for bar in snapshot.stock_prices}
    raw_universe = snapshot.user_universe or list(request.universe)
    universe = [
        symbol
        for symbol in dict.fromkeys(raw_universe)
        if symbol in price_symbols
    ]
    if not universe:
        return {
            "tool": "r3_intent_portfolio_builder",
            "ok": False,
            "candidate_pool": [],
            "recommended_candidate_id": None,
            "holding_count_policy": {},
            "errors": ["用户股票池为空或没有可用行情"],
            "notes": "无法从投资意向构建组合。",
        }
    if snapshot.lookback_window is None:
        return {
            "tool": "r3_intent_portfolio_builder",
            "ok": False,
            "candidate_pool": [],
            "recommended_candidate_id": None,
            "holding_count_policy": {},
            "errors": ["快照缺少可用于价格统计的回看窗口"],
            "notes": "无法从投资意向构建组合。",
        }

    stats = _intent_price_stats(snapshot, universe)
    valid = [symbol for symbol in universe if symbol in stats]
    if not valid:
        return {
            "tool": "r3_intent_portfolio_builder",
            "ok": False,
            "candidate_pool": [],
            "recommended_candidate_id": None,
            "holding_count_policy": {},
            "errors": ["股票池在回看窗口内没有足够的共同价格数据"],
            "notes": "无法从投资意向构建组合。",
        }

    counts = _intent_holding_counts(len(valid), request.available_capital)
    if not counts:
        return {
            "tool": "r3_intent_portfolio_builder",
            "ok": False,
            "candidate_pool": [],
            "recommended_candidate_id": None,
            "holding_count_policy": {},
            "errors": ["没有可用的持有数量候选"],
            "notes": "无法从投资意向构建组合。",
        }
    policy = {
        "mode": (
            "default_holding_count"
            if request.available_capital is None
            else "capital_guided"
        ),
        "available_capital": request.available_capital,
        "default_holding_count": DEFAULT_INTENT_HOLDING_COUNT,
        "max_holding_count": MAX_INTENT_HOLDING_COUNT,
        "candidate_holding_counts": counts,
        "universe_size": len(valid),
        "rule": (
            "未提供可用资金时默认 8 只（股票池不足 8 只则使用全部）；"
            "提供可用资金时由研究员 3 从候选持有数量中选择；任何情况下不超过 30 只。"
            if request.available_capital is not None
            else "未提供可用资金，按默认 8 只构建（股票池不足 8 只则使用全部）；"
            "任何情况下不超过 30 只。"
        ),
    }

    method_specs = (
        (
            "equal",
            "EQ",
            "均衡分散",
            "按行业尽量分散后等权配置",
        ),
        (
            "low_volatility",
            "LV",
            "低波动",
            "选择低波动股票并按逆波动率分配权重",
        ),
        (
            "momentum",
            "MO",
            "动量",
            "选择回看窗口收益较高的股票并等权配置",
        ),
    )
    pool: list[dict[str, Any]] = []
    errors: list[str] = []
    for count in counts:
        for method, code, label, selection_label in method_specs:
            try:
                selected = _select_intent_symbols(
                    method,
                    valid,
                    stats,
                    snapshot.stock_industries,
                    count,
                )
                if not selected:
                    continue
                if method == "low_volatility":
                    raw = {
                        symbol: (
                            1.0 / float(stats[symbol]["annualized_volatility"])
                            if stats[symbol].get("annualized_volatility")
                            else 1.0
                        )
                        for symbol in selected
                    }
                else:
                    raw = {symbol: 1.0 for symbol in selected}
                weights = _allocate_with_cap(raw, 1.0, max_stock_weight)
                weights = _finalize_weights(weights)
                cash_weight = max(0.0, 1.0 - sum(weights.values()))
                candidate = PortfolioCandidate(
                    candidate_id=f"P3-{code}-{count}",
                    task_mode=snapshot.task_mode,
                    anchor_report_id=None,
                    construction_parameters={
                        "method": "intent_driven_portfolio",
                        "method_code": method,
                        "label": label,
                        "selection_rule": selection_label,
                        "holding_count": len(selected),
                        "requested_holding_count": count,
                        "universe_size": len(valid),
                        "selected_symbols": selected,
                        "available_capital": request.available_capital,
                        "available_capital_policy": policy["mode"],
                        "max_stock_weight": max_stock_weight,
                        "lookback_window": (
                            snapshot.lookback_window.model_dump(mode="json")
                            if snapshot.lookback_window
                            else None
                        ),
                        "volatility_tolerance": request.volatility_tolerance,
                        "strategy_template": request.strategy_template,
                        "investment_scope": request.investment_scope,
                        "investment_notes": request.investment_notes,
                    },
                    stock_weights=weights,
                    proxy_weights={},
                    cash_weight=round(cash_weight, 12),
                    constraints_check={"passed": False, "violations": []},
                    metrics=None,
                    rationale=(
                        f"{label}：根据投资意向从用户股票池中{selection_label}，"
                        f"实际选择 {len(selected)} 只（目标数量 {count} 只），"
                        "权重和流动性假设由运行时约束检验。"
                    ),
                    assumptions=[
                        "只使用 as_of 前回看窗口内的历史行情，不使用未来数据。",
                        "现金收益按 0 处理，未计入交易成本和税费。",
                        "可用资金只用于持有数量档位判断，不代表实际下单金额。",
                    ],
                    key_risks=[
                        "候选构建只使用价格历史与有限的行业分类，未纳入基本面、估值、流动性和交易成本。",
                        "持有数量基于可用资金档位和研究员3判断，不等于最优分散度。",
                        "回看窗口表现不代表未来收益，本结果不构成投资建议。",
                    ],
                    confidence="medium",
                    evidence_refs=[snapshot.snapshot_id],
                    owner="portfolio_researcher_3",
                )
                candidate = evaluate_candidate(
                    snapshot,
                    candidate,
                    quant_engine,
                    allowed_universe=set(valid),
                    max_stock_weight=max_stock_weight,
                )
                pool.append(candidate.model_dump(mode="json"))
            except Exception as exc:
                errors.append(
                    f"{method}/{count}: {type(exc).__name__}: {exc}"
                )

    preferred_method = _preferred_intent_method(request)
    preferred_count = _preferred_intent_count(
        request.available_capital,
        len(valid),
    )
    best_id = None
    if pool:
        best = min(
            pool,
            key=lambda item: (
                0
                if item["construction_parameters"].get("method_code")
                == preferred_method
                else 1,
                abs(
                    int(item["construction_parameters"].get("holding_count", 0))
                    - preferred_count
                ),
                int(item["construction_parameters"].get("holding_count", 0)),
                str(item["candidate_id"]),
            ),
        )
        best_id = best["candidate_id"]
    return {
        "tool": "r3_intent_portfolio_builder",
        "ok": bool(pool),
        "candidate_pool": pool,
        "recommended_candidate_id": best_id,
        "holding_count_policy": policy,
        "user_intent": {
            "investment_scope": request.investment_scope,
            "selection_method": request.strategy_template,
            "available_capital": request.available_capital,
            "volatility_tolerance": request.volatility_tolerance,
            "investment_notes": request.investment_notes,
            "universe": valid,
            "reference_fund_code": request.reference_fund_code,
        },
        "selection_methods": [
            {"method_code": method, "label": label, "rule": selection_label}
            for method, _, label, selection_label in method_specs
        ],
        "errors": errors,
        "notes": (
            "研究员3请在 candidate_pool 中选择一个候选并输出为 proposals；"
            "若可用资金存在，请结合资金规模、可接受波动和选股方式判断持有数量与权重方法，"
            "但不得选择超过 30 只股票的候选或违反单票上限。"
        ),
    }


def _intent_price_stats(
    snapshot: Snapshot,
    universe: list[str],
) -> dict[str, dict[str, float | None]]:
    if snapshot.lookback_window is None:
        return {}
    start = snapshot.lookback_window.start
    end = snapshot.lookback_window.end
    bars_by_symbol: dict[str, list[tuple[Any, float]]] = {}
    for bar in snapshot.stock_prices:
        if bar.symbol in universe and start <= bar.trade_date <= end:
            bars_by_symbol.setdefault(bar.symbol, []).append(
                (bar.trade_date, float(bar.close))
            )
    result: dict[str, dict[str, float | None]] = {}
    for symbol, bars in bars_by_symbol.items():
        bars.sort(key=lambda item: item[0])
        closes = [close for _, close in bars if close > 0]
        if len(closes) < 2:
            continue
        returns = [
            closes[index] / closes[index - 1] - 1.0
            for index in range(1, len(closes))
        ]
        annualized_volatility = None
        if len(returns) > 1:
            mean = sum(returns) / len(returns)
            variance = sum((value - mean) ** 2 for value in returns) / (
                len(returns) - 1
            )
            annualized_volatility = math.sqrt(max(variance, 0.0) * 252.0)
        result[symbol] = {
            "lookback_return": closes[-1] / closes[0] - 1.0,
            "annualized_volatility": annualized_volatility,
            "observations": len(returns),
        }
    return result


def _intent_holding_counts(
    universe_size: int,
    available_capital: float | None,
) -> list[int]:
    max_count = min(MAX_INTENT_HOLDING_COUNT, universe_size)
    if max_count <= 0:
        return []
    if available_capital is None:
        return [min(DEFAULT_INTENT_HOLDING_COUNT, max_count)]
    if available_capital < 100_000:
        base_counts = [5, 8]
    elif available_capital < 500_000:
        base_counts = [5, 8, 12]
    elif available_capital < 2_000_000:
        base_counts = [8, 12, 20]
    else:
        base_counts = [10, 15, 20, 30]
    return sorted({min(count, max_count) for count in base_counts})


def _preferred_intent_count(
    available_capital: float | None,
    universe_size: int,
) -> int:
    max_count = min(MAX_INTENT_HOLDING_COUNT, universe_size)
    if max_count <= 0:
        return 0
    if available_capital is None:
        target = DEFAULT_INTENT_HOLDING_COUNT
    elif available_capital < 100_000:
        target = 5
    elif available_capital < 500_000:
        target = 8
    elif available_capital < 2_000_000:
        target = 12
    else:
        target = 20
    return min(target, max_count)


def _preferred_intent_method(request: TaskRequest) -> str:
    text = " ".join(
        str(item)
        for item in (
            request.strategy_template,
            request.investment_scope,
            request.volatility_tolerance,
            request.investment_notes,
        )
        if item
    ).lower()
    if any(
        token in text
        for token in ("低波", "稳健", "保守", "防守", "低风险", "low vol", "defensive")
    ):
        return "low_volatility"
    if any(
        token in text
        for token in ("动量", "趋势", "成长", "进取", "momentum", "growth")
    ):
        return "momentum"
    return "equal"


def _select_intent_symbols(
    method: str,
    symbols: list[str],
    stats: dict[str, dict[str, Any]],
    industries: dict[str, str],
    count: int,
) -> list[str]:
    if count <= 0:
        return []
    if method == "momentum":
        ordered = sorted(
            symbols,
            key=lambda symbol: (
                -float(stats[symbol].get("lookback_return") or 0.0),
                _volatility_value(stats[symbol]),
                symbol,
            ),
        )
        return ordered[:count]
    if method == "low_volatility":
        ordered = sorted(
            symbols,
            key=lambda symbol: (
                _volatility_value(stats[symbol]),
                -float(stats[symbol].get("lookback_return") or 0.0),
                symbol,
            ),
        )
        return ordered[:count]
    groups: dict[str, list[str]] = {}
    for symbol in symbols:
        industry = industries.get(symbol) or "未分类"
        groups.setdefault(industry, []).append(symbol)
    for group in groups.values():
        group.sort(
            key=lambda symbol: (
                _volatility_value(stats[symbol]),
                -float(stats[symbol].get("lookback_return") or 0.0),
                symbol,
            )
        )
    selected: list[str] = []
    pointers = {industry: 0 for industry in groups}
    industry_order = sorted(groups)
    while len(selected) < min(count, len(symbols)):
        progressed = False
        for industry in industry_order:
            pointer = pointers[industry]
            if pointer >= len(groups[industry]):
                continue
            selected.append(groups[industry][pointer])
            pointers[industry] = pointer + 1
            progressed = True
            if len(selected) >= count:
                break
        if not progressed:
            break
    return selected[:count]


def _volatility_value(stats: dict[str, Any]) -> float:
    value = stats.get("annualized_volatility")
    return float(value) if value is not None else float("inf")


def _finalize_weights(weights: dict[str, float]) -> dict[str, float]:
    rounded = {
        symbol: round(max(0.0, float(weight)), 12)
        for symbol, weight in weights.items()
    }
    total = sum(rounded.values())
    if total > 1.0:
        excess = total - 1.0
        for symbol in sorted(rounded, key=lambda item: rounded[item], reverse=True):
            reduction = min(rounded[symbol], excess)
            rounded[symbol] = round(rounded[symbol] - reduction, 12)
            excess -= reduction
            if excess <= 1e-12:
                break
    return rounded


def _allocate_with_cap(
    raw: dict[str, float],
    total: float,
    cap: float,
) -> dict[str, float]:
    if total <= 0:
        return {symbol: 0.0 for symbol in raw}
    active = {symbol for symbol, value in raw.items() if value > 0}
    if not active:
        active = set(raw)
        raw = {symbol: 1.0 for symbol in raw}
    result = {symbol: 0.0 for symbol in raw}
    remaining = min(total, cap * len(active))
    unallocated = total - remaining
    while active and remaining > 1e-15:
        raw_sum = sum(max(0.0, raw[symbol]) for symbol in active)
        if raw_sum <= 0:
            shares = {symbol: remaining / len(active) for symbol in active}
        else:
            shares = {
                symbol: remaining * max(0.0, raw[symbol]) / raw_sum
                for symbol in active
            }
        over_cap = {
            symbol for symbol, weight in shares.items() if weight > cap + 1e-9
        }
        if not over_cap:
            for symbol, weight in shares.items():
                result[symbol] += weight
            remaining = 0.0
            break
        for symbol in over_cap:
            room = cap - result[symbol]
            if room > 0:
                result[symbol] += room
                remaining -= room
        active -= over_cap
    if remaining > 1e-9:
        for symbol in sorted(result):
            room = cap - result[symbol]
            if room > 1e-12:
                addition = min(room, remaining)
                result[symbol] += addition
                remaining -= addition
                if remaining <= 1e-9:
                    break
    if remaining > 1e-6:
        raise ValueError("单票权重上限不足以容纳行业目标仓位")
    return {symbol: round(weight, 12) for symbol, weight in result.items()}


def _normalize_if_needed(
    weights: dict[str, float],
    target: float,
) -> dict[str, float]:
    total = sum(weights.values())
    if total <= 0 or target <= 0:
        return weights
    factor = min(1.0, target / total)
    return {symbol: round(weight * factor, 12) for symbol, weight in weights.items()}


def _lookback_growth(
    snapshot: Snapshot,
    symbols: list[str],
) -> dict[str, float]:
    if snapshot.lookback_window is None:
        return {}
    start = snapshot.lookback_window.start
    end = snapshot.lookback_window.end
    result: dict[str, float] = {}
    for symbol in symbols:
        bars = sorted(
            (
                (bar.trade_date, bar.close)
                for bar in snapshot.stock_prices
                if bar.symbol == symbol and start <= bar.trade_date <= end
            ),
            key=lambda item: item[0],
        )
        if len(bars) >= 2 and bars[0][1] > 0:
            result[symbol] = bars[-1][1] / bars[0][1] - 1.0
    return result
