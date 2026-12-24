from __future__ import annotations

import logging
from statistics import pstdev
from typing import Any

from fund_shadow.schemas import (
    PortfolioCandidate,
    PortfolioMetrics,
    Snapshot,
    TaskBrief,
)
from fund_shadow.interfaces import QuantEngine

logger = logging.getLogger(__name__)

CANDIDATE_TOOL_NAME = "runtime_candidate_builder"
METRIC_KEYS = (
    "fit_rmse",
    "validation_rmse",
    "tracking_error",
    "max_drawdown",
    "turnover",
    "max_stock_weight",
    "coverage",
)


def constraint_violations(brief: TaskBrief, candidate: PortfolioCandidate) -> list[str]:
    """校验候选是否满足任务简报的结构化约束。"""
    violations: list[str] = []
    if candidate.task_mode != brief.task_mode:
        violations.append("任务模式不一致")
    outside = set(candidate.stock_weights) - set(brief.universe)
    if outside:
        violations.append("股票池外代码：" + ",".join(sorted(outside)))
    duplicates = set(candidate.stock_weights) & set(candidate.proxy_weights)
    if duplicates:
        violations.append("股票与代理代码重复：" + ",".join(sorted(duplicates)))
    cap = float(brief.constraints.get("max_stock_weight", 0.2))
    if any(weight > cap + 1e-6 for weight in candidate.stock_weights.values()):
        violations.append("超过单票权重上限")
    cash_range = brief.constraints.get("cash_range", [0.0, 1.0])
    low, high = float(cash_range[0]), float(cash_range[1])
    if not low - 1e-6 <= candidate.cash_weight <= high + 1e-6:
        violations.append("现金比例越界")
    total = (
        sum(candidate.stock_weights.values())
        + sum(candidate.proxy_weights.values())
        + candidate.cash_weight
    )
    if abs(total - 1.0) > 1e-6:
        violations.append("总权重不为 1")
    return violations


def build_candidate_tool_result(
    agent: str,
    brief: TaskBrief,
    snapshot: Snapshot,
    quant_engine: QuantEngine,
    run_id: str | None = None,
) -> dict[str, Any]:
    """模拟“候选构建/评估工具”的调用结果。

    运行时先按角色风格确定性构造候选，再用量化沙盒评估，最后把完整结果注入
    TOOL_RESULTS。模型只负责选择和解释，不承担权重计算和指标计算。
    """
    constraints = {
        "max_stock_weight": float(brief.constraints.get("max_stock_weight", 0.2)),
        "cash_range": list(brief.constraints.get("cash_range", [0.0, 1.0])),
        "universe": list(brief.universe),
    }
    try:
        candidates = _build_candidates(agent, brief, snapshot, run_id)
    except Exception as exc:
        logger.warning("候选构建工具失败: %s", exc)
        return {
            "tool": CANDIDATE_TOOL_NAME,
            "ok": False,
            "agent": agent,
            "task_mode": brief.task_mode,
            "constraints": constraints,
            "candidate_pool": [],
            "error": f"{type(exc).__name__}: {exc}",
        }

    pool: list[dict[str, Any]] = []
    errors: list[str] = []
    for candidate in candidates:
        violations = constraint_violations(brief, candidate)
        candidate.constraints_check = {
            "passed": not violations,
            "violations": violations,
        }
        if violations:
            errors.append(f"{candidate.candidate_id}: {'；'.join(violations)}")
            continue
        try:
            metrics = quant_engine.evaluate_candidate(snapshot, candidate)
            candidate.metrics = PortfolioMetrics.model_validate(metrics)
        except Exception as exc:
            errors.append(
                f"{candidate.candidate_id}: 沙盒评估失败 {type(exc).__name__}: {exc}"
            )
            continue
        pool.append(candidate.model_dump(mode="json"))

    if not pool:
        return {
            "tool": CANDIDATE_TOOL_NAME,
            "ok": False,
            "agent": agent,
            "task_mode": brief.task_mode,
            "constraints": constraints,
            "candidate_pool": [],
            "error": "；".join(errors) or "未生成可评估候选",
        }
    return {
        "tool": CANDIDATE_TOOL_NAME,
        "ok": True,
        "agent": agent,
        "task_mode": brief.task_mode,
        "constraints": constraints,
        "allowed_candidate_count": int(brief.candidate_count_per_agent),
        "evaluated_candidate_count": len(pool),
        "metric_keys": list(METRIC_KEYS),
        "candidate_pool": pool,
        "errors": errors,
        "notes": (
            "candidate_pool 由运行时确定性构建工具生成，权重和全部指标已在 Python "
            "子进程沙盒中评估；请直接从中选择不超过 allowed_candidate_count 个候选，"
            "原样保留权重、metrics 和 constraints_check，不要手工修改或自行补算指标。"
        ),
    }


def _build_candidates(
    agent: str,
    brief: TaskBrief,
    snapshot: Snapshot,
    run_id: str | None,
) -> list[PortfolioCandidate]:
    role = agent.rsplit("_", 1)[-1]
    if role not in {"1", "2", "3"}:
        raise ValueError(f"不支持的组合研究员: {agent}")
    count = max(1, min(2, int(brief.candidate_count_per_agent)))
    holdings = {item.symbol: item for item in snapshot.holdings}
    universe = list(dict.fromkeys(brief.universe or list(holdings)))
    if not universe:
        raise ValueError("任务简报股票池为空")
    cap = float(brief.constraints.get("max_stock_weight", 0.2))
    if not 0 < cap <= 1:
        raise ValueError("单票权重上限必须在 (0, 1] 内")
    cash_range = brief.constraints.get("cash_range", [0.0, 1.0])
    cash_low, cash_high = float(cash_range[0]), float(cash_range[1])
    if not 0 <= cash_low <= cash_high <= 1:
        raise ValueError("现金比例范围无效")
    capacity = len(universe) * cap

    disclosed = {
        symbol: max(0.0, float(holdings[symbol].weight))
        if symbol in holdings
        else 0.0
        for symbol in universe
    }
    known_total = sum(disclosed.values())
    if brief.task_mode == "fund_shadow":
        desired_stock_total = min(known_total, capacity)
        desired_cash = 1.0 - desired_stock_total
        cash = min(max(desired_cash, cash_low), cash_high)
        if 1.0 - cash > capacity + 1e-9:
            cash = min(max(1.0 - capacity, cash_low), cash_high)
        if 1.0 - cash > capacity + 1e-9:
            raise ValueError("股票池与单票上限无法容纳披露股票仓位")
        stock_total = 1.0 - cash
    else:
        base_cash = (cash_low + cash_high) / 2.0 if role == "3" else cash_low
        cash = min(max(base_cash, 1.0 - capacity, cash_low), cash_high)
        if 1.0 - cash > capacity + 1e-9:
            raise ValueError("股票池与单票上限无法容纳目标股票仓位")
        stock_total = 1.0 - cash

    growth, volatility = _fit_stats(snapshot, universe)
    equal_raw = {symbol: 1.0 for symbol in universe}

    specs: list[tuple[str, dict[str, float], str, str]] = []
    if role == "1":
        if known_total > 0:
            raw_a = dict(disclosed)
            style_a = "按最新披露持仓权重直接锚定，未披露部分保留为现金"
            blend = {
                symbol: 0.7 * disclosed[symbol] / known_total + 0.3 / len(universe)
                for symbol in universe
            }
            specs.append(("A", raw_a, style_a, "disclosed_anchor"))
            if count >= 2:
                specs.append((
                    "B",
                    blend,
                    "70% 披露权重 + 30% 等权分散的压缩锚定方案",
                    "shrunk_disclosed_anchor",
                ))
        else:
            specs.append(("A", equal_raw, "无可用披露权重时采用等权起点", "equal_weight"))
    elif role == "2":
        momentum = {symbol: max(growth.get(symbol, 1.0), 0.0) for symbol in universe}
        if sum(momentum.values()) <= 0:
            momentum = dict(equal_raw)
        specs.append((
            "A",
            momentum,
            "按拟合窗内价格增长构造轨迹拟合起点",
            "fit_window_momentum",
        ))
        if count >= 2:
            risk_adjusted = {
                symbol: max(growth.get(symbol, 1.0), 0.0)
                / max(volatility.get(symbol) or 0.02, 1e-6)
                for symbol in universe
            }
            if sum(risk_adjusted.values()) <= 0:
                risk_adjusted = {
                    symbol: 1.0 / max(volatility.get(symbol) or 0.02, 1e-6)
                    for symbol in universe
                }
            specs.append((
                "B",
                risk_adjusted,
                "按拟合窗内风险调整动量构造，降低高波动股票权重",
                "fit_window_risk_adjusted_momentum",
            ))
    else:
        specs.append(("A", equal_raw, "等权分散起点", "equal_weight"))
        if count >= 2:
            inverse_vol = {
                symbol: 1.0 / max(volatility.get(symbol) or 0.02, 1e-6)
                for symbol in universe
            }
            specs.append((
                "B",
                inverse_vol,
                "按拟合窗内波动率倒数加权，控制集中度与波动",
                "inverse_volatility",
            ))

    report_ids = sorted({item.report_id for item in snapshot.holdings})
    evidence_refs = [snapshot.snapshot_id, *report_ids]
    results: list[PortfolioCandidate] = []
    for suffix, raw, rationale, style in specs:
        weights = _capped_weights(raw, stock_total, cap)
        cash_weight = 1.0 - sum(weights.values())
        parameters: dict[str, Any] = {
            "tool": CANDIDATE_TOOL_NAME,
            "style": style,
            "role_style": agent,
            "weight_rule": rationale,
            "stock_total": round(stock_total, 12),
            "target_cash": round(cash_weight, 12),
            "fit_window": {
                "start": snapshot.fit_window.start.isoformat(),
                "end": snapshot.fit_window.end.isoformat(),
            },
            "note": (
                "候选由运行时确定性工具生成；前复权行情与指标均由本地沙盒计算，"
                "未使用监测窗或 as_of 之后的数据。"
            ),
        }
        if role == "1":
            parameters.update({
                "anchor_report_id": brief.anchor_report_id,
                "disclosed_weight_total": round(known_total, 12),
                "undisclosed_cash_weight": round(cash_weight, 12),
                "disclosure_policy": "未披露部分以现金保留，不把已披露权重归一化到 100%。",
            })
        elif role == "2":
            parameters.update({
                "fit_objective": "按拟合窗内价格轨迹构造候选，目标是降低与目标基金净值的拟合误差",
                "parameter_count": 0,
                "fit_method": style,
                "validation_note": "拟合与验证指标均由沙盒计算，验证段表现见 metrics.validation_rmse。",
            })
        else:
            parameters.update({
                "risk_method": style,
                "sensitivity_check": "MVP 使用等权或波动率倒数等确定性权重，不进行参数网格搜索；未覆盖事项见 key_risks。",
                "weight_source": style,
            })
        candidate = PortfolioCandidate(
            candidate_id=f"P{role}-{suffix}",
            parent_candidate_id=None,
            run_id=run_id or "",
            owner=agent,
            task_mode=brief.task_mode,
            anchor_report_id=brief.anchor_report_id,
            construction_parameters=parameters,
            stock_weights=weights,
            proxy_weights={},
            cash_weight=cash_weight,
            constraints_check={"passed": False, "violations": []},
            metrics=None,
            rationale=rationale,
            assumptions=[
                "仅使用任务简报允许的股票池与 as_of 前数据。",
                "未披露持仓部分按现金处理，不把已披露权重归一化到 100%。"
                if brief.task_mode == "fund_shadow"
                else "按用户给定股票池与策略约束构造。",
            ],
            key_risks=[
                "拟合窗与验证窗表现可能分化，需结合验证段指标判断。",
                "披露持仓存在滞后性，影子组合不等同于基金真实持仓。",
            ],
            confidence="medium",
            evidence_refs=evidence_refs,
        )
        results.append(candidate)
    return results


def _fit_stats(
    snapshot: Snapshot,
    universe: list[str],
) -> tuple[dict[str, float], dict[str, float | None]]:
    start = snapshot.fit_window.start
    end = snapshot.fit_window.end
    growth: dict[str, float] = {}
    volatility: dict[str, float | None] = {}
    for symbol in universe:
        bars = sorted(
            (
                bar.trade_date,
                bar.close,
            )
            for bar in snapshot.stock_prices
            if bar.symbol == symbol and start <= bar.trade_date <= end
        )
        if len(bars) < 2:
            growth[symbol] = 1.0
            volatility[symbol] = None
            continue
        first = bars[0][1]
        last = bars[-1][1]
        growth[symbol] = last / first if first > 0 else 1.0
        returns = [
            current / previous - 1.0
            for (_, previous), (_, current) in zip(bars, bars[1:])
            if previous > 0
        ]
        volatility[symbol] = pstdev(returns) if len(returns) >= 2 else None
    return growth, volatility


def _capped_weights(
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
    remaining = total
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
        raise ValueError("单票权重上限不足以容纳目标股票仓位")
    rounded = {symbol: round(weight, 12) for symbol, weight in result.items()}
    difference = total - sum(rounded.values())
    if abs(difference) > 1e-12:
        for symbol in sorted(rounded):
            adjusted = rounded[symbol] + difference
            if 0 <= adjusted <= cap + 1e-9:
                rounded[symbol] = round(adjusted, 12)
                break
    if any(weight > cap + 1e-6 for weight in rounded.values()):
        raise ValueError("单票权重上限校验失败")
    if abs(sum(rounded.values()) - total) > 1e-6:
        raise ValueError("股票权重合计与目标仓位不一致")
    return rounded
