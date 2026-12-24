from __future__ import annotations

from datetime import date
from typing import Any

from fund_shadow.schemas import (
    DailyMonitorMetrics,
    FundNav,
    PortfolioCandidate,
    PortfolioMetrics,
    PortfolioVersion,
    PriceBar,
    Snapshot,
)
from fund_shadow.sandbox import SubprocessSandbox


class QuantDataError(ValueError):
    """行情不足或数据口径不一致，无法可靠计算量化指标。"""


_EVALUATE_SCRIPT = r'''
from datetime import date
import math
import numpy as np


def run(input_data):
    snapshot = input_data["snapshot"]
    candidate = input_data["candidate"]
    if snapshot["task_mode"] != candidate["task_mode"]:
        raise ValueError("快照与候选的 task_mode 不一致")

    def parsed(value):
        return date.fromisoformat(value)

    def levels(rows, date_key, value_key, label):
        result = {}
        for row in rows:
            day = parsed(row[date_key])
            value = float(row[value_key])
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{label}存在非正或非有限数值")
            if day in result:
                raise ValueError(f"{label}存在重复日期 {day}")
            result[day] = value
        if not result:
            raise ValueError(f"{label}为空")
        return result

    weights = {}
    max_stock_weight = 0.0
    for group in ("stock_weights", "proxy_weights"):
        for symbol, raw_weight in candidate[group].items():
            weight = float(raw_weight)
            if symbol in weights:
                raise ValueError(f"股票与代理代码重复: {symbol}")
            if not math.isfinite(weight) or weight < 0:
                raise ValueError(f"权重无效: {symbol}")
            weights[symbol] = weight
            if group == "stock_weights":
                max_stock_weight = max(max_stock_weight, weight)
    cash = float(candidate["cash_weight"])
    if not math.isfinite(cash) or cash < 0:
        raise ValueError("现金权重无效")
    if abs(sum(weights.values()) + cash - 1.0) > 1e-8:
        raise ValueError("资产与现金权重之和不为 1")

    price_rows = {}
    for row in snapshot["stock_prices"]:
        symbol = row["symbol"]
        if not row.get("adjusted", False):
            raise ValueError(f"{symbol} 不是复权行情")
        price_rows.setdefault(symbol, []).append(row)
    assets = {}
    for symbol, weight in weights.items():
        if weight == 0:
            continue
        if symbol not in price_rows:
            raise ValueError(f"缺少加权资产 {symbol} 的行情")
        assets[symbol] = levels(price_rows[symbol], "trade_date", "close", symbol)
    nav = levels(snapshot["fund_nav"], "nav_date", "unit_nav", "基金净值") if snapshot["fund_nav"] else {}

    fit_start = parsed(snapshot["fit_window"]["start"])
    fit_end = parsed(snapshot["fit_window"]["end"])
    validation_start = parsed(snapshot["validation_window"]["start"])
    validation_end = parsed(snapshot["validation_window"]["end"])
    as_of = parsed(snapshot["as_of"])
    lookback = snapshot.get("lookback_window")
    if lookback:
        lookback_start = parsed(lookback["start"])
        lookback_end = parsed(lookback["end"])
        analysis_start = min(fit_start, validation_start, lookback_start)
        analysis_end = max(fit_end, validation_end, lookback_end, as_of)
    else:
        lookback_start = None
        lookback_end = None
        analysis_start = fit_start
        analysis_end = max(fit_end, validation_end)
    if not nav and snapshot["task_mode"] == "fund_shadow":
        raise ValueError("候选评估缺少目标基金单位净值，无法计算 RMSE 和跟踪误差")
    if not nav and not assets:
        raise ValueError("无目标基金的全现金候选没有可用于计算的交易日")

    common = set(nav) if nav else set().union(*(set(asset) for asset in assets.values()))
    for asset in assets.values():
        common.intersection_update(asset)
    common = sorted(
        day for day in common
        if day <= as_of and analysis_start <= day <= analysis_end
    )
    if len(common) < 2:
        raise ValueError("共同交易日不足两日，无法计算日收益")

    symbols = sorted(assets)
    prices = np.array([[assets[symbol][day] for symbol in symbols] for day in common], dtype=np.float64)
    base = prices[0]
    portfolio_nav = np.full(len(common), cash, dtype=np.float64)
    for index, symbol in enumerate(symbols):
        portfolio_nav += weights[symbol] * prices[:, index] / base[index]
    if np.any(portfolio_nav <= 0) or not np.all(np.isfinite(portfolio_nav)):
        raise ValueError("组合净值无效")
    shadow_returns = portfolio_nav[1:] / portfolio_nav[:-1] - 1.0
    if nav:
        fund_levels = np.array([nav[day] for day in common], dtype=np.float64)
        fund_returns = fund_levels[1:] / fund_levels[:-1] - 1.0
    return_dates = common[1:]

    fit_indices = [i for i, day in enumerate(return_dates) if fit_start < day <= fit_end]
    validation_indices = [i for i, day in enumerate(return_dates) if validation_start < day <= validation_end]
    if not fit_indices and lookback is None:
        raise ValueError("拟合窗口没有共同交易日收益")

    reference_days = sorted(nav) if nav else sorted(set().union(*(set(asset) for asset in assets.values())))
    expected = 0
    for previous_day, day in zip(reference_days, reference_days[1:]):
        in_fit = fit_start < day <= fit_end
        in_validation = validation_start < day <= validation_end
        in_lookback = (
            lookback_start is not None
            and lookback_end is not None
            and lookback_start < day <= lookback_end
        )
        if in_fit or in_validation or in_lookback:
            expected += 1
    observed = sum(
        1 for day in return_dates
        if (
            (fit_start < day <= fit_end)
            or (validation_start < day <= validation_end)
            or (
                lookback_start is not None
                and lookback_end is not None
                and lookback_start < day <= lookback_end
            )
        )
    )
    if expected == 0 or observed == 0:
        raise ValueError("没有可用于覆盖率计算的参考收益")

    if nav and fit_indices:
        fit_residual = shadow_returns[fit_indices] - fund_returns[fit_indices]
        fit_rmse = float(np.sqrt(np.mean(np.square(fit_residual))))
        if len(fit_indices) > 1:
            tracking_error = float(np.std(fit_residual, ddof=1) * np.sqrt(252.0))
        else:
            tracking_error = None
        centered = fund_returns[fit_indices] - np.mean(fund_returns[fit_indices])
        denominator = float(np.sum(np.square(centered)))
        r_squared = None if denominator <= 1e-24 else float(1.0 - np.sum(np.square(fit_residual)) / denominator)
    else:
        fit_rmse = None
        tracking_error = None
        r_squared = None

    validation_return = None
    validation_rmse = None
    if validation_indices:
        if nav:
            validation_residual = shadow_returns[validation_indices] - fund_returns[validation_indices]
            validation_rmse = float(np.sqrt(np.mean(np.square(validation_residual))))
        validation_return = float(np.prod(1.0 + shadow_returns[validation_indices]) - 1.0)

    running_max = np.maximum.accumulate(portfolio_nav)
    max_drawdown = float(np.min(portfolio_nav / running_max - 1.0))

    lookback_daily_mse = None
    lookback_total_gap = None
    lookback_shadow_total = None
    lookback_fund_total = None
    lookback_days = 0
    if lookback_start is not None and lookback_end is not None:
        lb_return_indices = [
            i for i, day in enumerate(return_dates)
            if lookback_start < day <= lookback_end
        ]
        lb_level_indices = [
            i for i, day in enumerate(common)
            if lookback_start <= day <= lookback_end
        ]
        lookback_days = len(lb_return_indices)
        if nav and lb_return_indices:
            lb_residual = shadow_returns[lb_return_indices] - fund_returns[lb_return_indices]
            lookback_daily_mse = float(np.mean(np.square(lb_residual)))
        if len(lb_level_indices) >= 2:
            first_index = lb_level_indices[0]
            last_index = lb_level_indices[-1]
            lookback_shadow_total = float(
                portfolio_nav[last_index] / portfolio_nav[first_index] - 1.0
            )
            if nav:
                lookback_fund_total = float(
                    fund_levels[last_index] / fund_levels[first_index] - 1.0
                )
                lookback_total_gap = lookback_shadow_total - lookback_fund_total
            if lookback_days == 0:
                lookback_days = len(lb_level_indices) - 1

    volatility_indices = (
        [
            i
            for i, day in enumerate(return_dates)
            if lookback_start is not None
            and lookback_end is not None
            and lookback_start < day <= lookback_end
        ]
        if lookback_start is not None and lookback_end is not None
        else []
    )
    if len(volatility_indices) < 2:
        volatility_indices = sorted(set(fit_indices) | set(validation_indices))
    annualized_volatility = None
    if len(volatility_indices) > 1:
        annualized_volatility = float(
            np.std(shadow_returns[volatility_indices], ddof=1) * np.sqrt(252.0)
        )

    return {
        "daily_mse": lookback_daily_mse,
        "total_return_gap": lookback_total_gap,
        "shadow_total_return": lookback_shadow_total,
        "fund_total_return": lookback_fund_total,
        "lookback_days": int(lookback_days),
        "fit_rmse": fit_rmse,
        "validation_rmse": validation_rmse,
        "tracking_error": tracking_error,
        "r_squared": r_squared,
        "max_drawdown": max_drawdown,
        "annualized_volatility": annualized_volatility,
        "turnover": 0.0,
        "max_stock_weight": float(max_stock_weight),
        "coverage": float(observed / expected),
        "fit_return": (
            float(np.prod(1.0 + shadow_returns[fit_indices]) - 1.0)
            if fit_indices
            else None
        ),
        "validation_return": validation_return,
        "observation_count": len(fit_indices),
    }
'''


_OPTIMIZE_WEIGHTS_SCRIPT = r'''
from datetime import date
import math
import numpy as np


def run(input_data):
    snapshot = input_data["snapshot"]
    anchor = input_data["anchor"]
    lookback = snapshot.get("lookback_window")
    if not lookback:
        raise ValueError("缺少回看窗口，无法优化权重")
    start = date.fromisoformat(lookback["start"])
    end = date.fromisoformat(lookback["end"])
    as_of = date.fromisoformat(snapshot["as_of"])

    def levels(rows, date_key, value_key, label):
        result = {}
        for row in rows:
            day = date.fromisoformat(row[date_key])
            value = float(row[value_key])
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{label}存在非正或非有限数值")
            if day in result:
                raise ValueError(f"{label}存在重复日期 {day}")
            result[day] = value
        return result

    nav = levels(snapshot["fund_nav"], "nav_date", "unit_nav", "基金净值")
    if not nav:
        raise ValueError("缺少目标基金净值")
    price_rows = {}
    for row in snapshot["stock_prices"]:
        if not row.get("adjusted", False):
            raise ValueError(f"{row['symbol']} 不是复权行情")
        price_rows.setdefault(row["symbol"], []).append(row)
    universe = list(anchor["stock_weights"].keys())
    if not universe:
        raise ValueError("锚定组合没有股票权重")
    assets = {}
    for symbol in universe:
        if symbol not in price_rows:
            raise ValueError(f"缺少 {symbol} 的行情数据")
        assets[symbol] = levels(price_rows[symbol], "trade_date", "close", symbol)

    common = set(nav)
    for asset in assets.values():
        common.intersection_update(asset)
    common = sorted(day for day in common if day <= as_of and start <= day <= end)
    if len(common) < 2:
        raise ValueError("回看窗口共同交易日不足两日")

    returns = np.array([
        [assets[symbol][common[i + 1]] / assets[symbol][common[i]] - 1.0 for symbol in universe]
        for i in range(len(common) - 1)
    ], dtype=np.float64)
    fund_returns = np.array([
        nav[common[i + 1]] / nav[common[i]] - 1.0
        for i in range(len(common) - 1)
    ], dtype=np.float64)
    anchor_weights = np.array(
        [float(anchor["stock_weights"].get(symbol, 0.0)) for symbol in universe],
        dtype=np.float64,
    )
    anchor_stock_total = float(anchor_weights.sum())
    cap = float(input_data.get("max_stock_weight", 1.0))
    if not 0 < cap <= 1:
        raise ValueError("单票权重上限无效")
    anchor_reg = max(0.0, float(input_data.get("anchor_regularization", 0.01)))
    cash_reg = max(0.0, float(input_data.get("cash_regularization", 0.01)))
    iterations = max(1, int(input_data.get("iterations", 3000)))
    count = len(universe)
    observation_count = len(fund_returns)

    def objective(weights):
        residual = returns @ weights - fund_returns
        return float(
            np.mean(np.square(residual))
            + anchor_reg * np.mean(np.square(weights - anchor_weights))
            + cash_reg * (float(weights.sum()) - anchor_stock_total) ** 2
        )

    def gradient(weights):
        residual = returns @ weights - fund_returns
        value = (2.0 / observation_count) * (returns.T @ residual)
        value += (2.0 * anchor_reg / count) * (weights - anchor_weights)
        value += 2.0 * cash_reg * (float(weights.sum()) - anchor_stock_total)
        return value

    def project(weights):
        projected = np.clip(weights, 0.0, cap)
        if float(projected.sum()) <= 1.0 + 1e-12:
            return projected
        low = 0.0
        high = float(projected.max())
        for _ in range(80):
            middle = (low + high) / 2.0
            total = float(np.clip(projected - middle, 0.0, cap).sum())
            if total > 1.0:
                low = middle
            else:
                high = middle
        return np.clip(projected - high, 0.0, cap)

    weights = project(anchor_weights.copy())
    spectral = float(np.linalg.norm(returns, ord=2) ** 2)
    lipschitz = (
        (2.0 / observation_count) * spectral
        + (2.0 * anchor_reg / count)
        + 2.0 * cash_reg * count
    )
    step = 1.0 / max(lipschitz, 1e-12)
    previous = objective(weights)
    for iteration in range(iterations):
        weights = project(weights - step * gradient(weights))
        if iteration % 50 == 0:
            current = objective(weights)
            if abs(previous - current) < 1e-16:
                break
            previous = current

    rounded = {
        symbol: round(float(weights[index]), 12)
        for index, symbol in enumerate(universe)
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
    cash_weight = max(0.0, 1.0 - sum(rounded.values()))
    residual = returns @ np.array([rounded[symbol] for symbol in universe]) - fund_returns
    return {
        "weights": rounded,
        "cash_weight": cash_weight,
        "daily_mse": float(np.mean(np.square(residual))),
        "anchor_stock_total": anchor_stock_total,
        "lookback_days": len(common) - 1,
    }
'''


_DAILY_SCRIPT = r'''
from datetime import date
import math
import numpy as np


def run(input_data):
    version = input_data["version"]
    previous = input_data.get("previous")

    def parsed(value):
        return date.fromisoformat(value)

    def levels(rows, date_key, value_key, label):
        result = {}
        for row in rows:
            day = parsed(row[date_key])
            value = float(row[value_key])
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{label}存在非正或非有限数值")
            if day in result:
                raise ValueError(f"{label}存在重复日期 {day}")
            result[day] = value
        return result

    weights = {}
    for group in ("stock_weights", "proxy_weights"):
        for symbol, raw_weight in version[group].items():
            if symbol in weights:
                raise ValueError(f"股票与代理代码重复: {symbol}")
            weight = float(raw_weight)
            if not math.isfinite(weight) or weight < 0:
                raise ValueError(f"权重无效: {symbol}")
            weights[symbol] = weight
    cash = float(version["cash_weight"])
    if abs(sum(weights.values()) + cash - 1.0) > 1e-8:
        raise ValueError("冻结版本资产与现金权重之和不为 1")

    price_rows = {}
    for row in input_data["prices"]:
        if not row.get("adjusted", False):
            raise ValueError(f"{row['symbol']} 不是复权行情")
        price_rows.setdefault(row["symbol"], []).append(row)
    assets = {}
    for symbol, weight in weights.items():
        if weight == 0:
            continue
        if symbol not in price_rows:
            raise ValueError(f"缺少冻结资产 {symbol} 的监测行情")
        assets[symbol] = levels(price_rows[symbol], "trade_date", "close", symbol)
    nav = levels(input_data["fund_nav"], "nav_date", "unit_nav", "基金净值")
    if len(nav) < 2:
        raise ValueError("基金净值不足两期")

    requested_date = parsed(input_data["monitor_date"]) if input_data.get("monitor_date") else None
    common = set(nav)
    for asset in assets.values():
        common.intersection_update(asset)
    common = sorted(day for day in common if requested_date is None or day <= requested_date)
    if len(common) < 2:
        raise ValueError("基金与冻结资产的共同交易日不足两日")
    current = common[-1]
    if requested_date is not None and current != requested_date:
        raise ValueError(f"monitor_date={requested_date} 缺少基金或加权资产行情")
    previous_day = common[-2]
    baseline_candidates = [day for day in common if day <= parsed(version["as_of"])]
    if not baseline_candidates:
        raise ValueError("缺少冻结买入持有基准日行情，不能用监测前一日重新建仓")
    baseline = baseline_candidates[-1]
    if previous is not None:
        if previous["version_id"] != version["version_id"]:
            raise ValueError("previous 属于其他冻结版本")
        if parsed(previous["monitor_date"]) != previous_day:
            raise ValueError("previous 与当前共同交易日序列不连续")

    def shadow_value(day):
        value = cash
        for symbol, asset in assets.items():
            if baseline not in asset:
                raise ValueError(f"{symbol} 缺少基准日 {baseline} 行情")
            value += weights[symbol] * asset[day] / asset[baseline]
        if not math.isfinite(value) or value <= 0:
            raise ValueError("影子组合净值无效")
        return float(value)

    shadow_nav = shadow_value(current)
    previous_shadow_nav = shadow_value(previous_day)
    if previous is not None:
        if not math.isclose(previous_shadow_nav, float(previous["shadow_nav"]), rel_tol=1e-9, abs_tol=1e-12):
            raise ValueError("previous 的影子净值与冻结基准及行情不一致")
        if not math.isclose(nav[previous_day], float(previous["fund_nav"]), rel_tol=1e-12, abs_tol=1e-12):
            raise ValueError("previous 的基金净值与当前输入行情不一致")
    shadow_return = shadow_nav / previous_shadow_nav - 1.0
    fund_return = nav[current] / nav[previous_day] - 1.0
    residual = shadow_return - fund_return
    cumulative = residual + (float(previous["cumulative_residual"]) if previous is not None else 0.0)
    contributions = {}
    for symbol, asset in assets.items():
        contributions[symbol] = float(
            weights[symbol] * (asset[current] - asset[previous_day]) /
            asset[baseline] / previous_shadow_nav
        )
    contributions["cash"] = 0.0

    residual_limit = float(version["residual_threshold"])
    cumulative_limit = float(version["cumulative_threshold"])
    if abs(cumulative) >= cumulative_limit:
        alert = "escalate"
    elif abs(residual) >= residual_limit:
        alert = "watch"
    else:
        alert = "normal"
    return {
        "version_id": version["version_id"],
        "monitor_date": current.isoformat(),
        "previous_date": previous_day.isoformat(),
        "fund_return": float(fund_return),
        "shadow_return": float(shadow_return),
        "residual": float(residual),
        "cumulative_residual": float(cumulative),
        "contributions": contributions,
        "fund_nav": float(nav[current]),
        "previous_fund_nav": float(nav[previous_day]),
        "shadow_nav": shadow_nav,
        "previous_shadow_nav": previous_shadow_nav,
        "data_quality_ok": True,
        "alert_level": alert,
        "evidence_refs": [version["version_id"], version["snapshot_id"], current.isoformat()],
    }
'''


class DeterministicQuantEngine:
    def __init__(self, sandbox: SubprocessSandbox):
        self.sandbox = sandbox

    def evaluate_candidate(
        self,
        snapshot: Snapshot,
        candidate: PortfolioCandidate,
    ) -> PortfolioMetrics:
        result = self.sandbox.execute(
            _EVALUATE_SCRIPT,
            {
                "snapshot": snapshot.model_dump(mode="json"),
                "candidate": candidate.model_dump(mode="json"),
            },
        )
        return PortfolioMetrics.model_validate(result)

    def optimize_weights(
        self,
        snapshot: Snapshot,
        anchor: PortfolioCandidate,
        *,
        max_stock_weight: float = 1.0,
        anchor_regularization: float = 0.01,
        cash_regularization: float = 0.01,
        iterations: int = 3000,
    ) -> dict[str, Any]:
        return self.sandbox.execute(
            _OPTIMIZE_WEIGHTS_SCRIPT,
            {
                "snapshot": snapshot.model_dump(mode="json"),
                "anchor": anchor.model_dump(mode="json"),
                "max_stock_weight": max_stock_weight,
                "anchor_regularization": anchor_regularization,
                "cash_regularization": cash_regularization,
                "iterations": iterations,
            },
        )

    def calculate_daily_residual(
        self,
        version: PortfolioVersion,
        prices: list[PriceBar],
        fund_nav: list[FundNav],
        previous: DailyMonitorMetrics | None = None,
        monitor_date: date | None = None,
    ) -> DailyMonitorMetrics:
        result = self.sandbox.execute(
            _DAILY_SCRIPT,
            {
                "version": version.model_dump(mode="json"),
                "prices": [item.model_dump(mode="json") for item in prices],
                "fund_nav": [item.model_dump(mode="json") for item in fund_nav],
                "previous": previous.model_dump(mode="json") if previous is not None else None,
                "monitor_date": monitor_date.isoformat() if monitor_date is not None else None,
            },
        )
        return DailyMonitorMetrics.model_validate(result)
