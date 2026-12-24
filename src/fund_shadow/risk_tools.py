from __future__ import annotations

import math
from datetime import date
from typing import Any

from fund_shadow.factor_tools import compute_factor_exposures
from fund_shadow.interfaces import QuantEngine
from fund_shadow.schemas import DataRequest, PortfolioCandidate, PortfolioMetrics, Snapshot
from fund_shadow.stock_selection import normalize_industry_name


_PRICE_FACTOR_NAMES = frozenset(
    {
        "momentum_20d",
        "momentum_60d",
        "short_term_reversal_5d",
        "low_volatility_60d",
        "max_drawdown_90d",
        "sharpe_60d",
    }
)
_VALUE_FACTOR_NAMES = frozenset({"value_ep", "value_bp", "size_small"})
_FUNDAMENTAL_FACTOR_NAMES = frozenset({"quality_roe", "growth_profit"})


def analyze_risk(
    snapshot: Snapshot,
    candidate: PortfolioCandidate,
    *,
    quant_engine: QuantEngine | None = None,
) -> dict[str, Any]:
    """risk.analyze：计算波动、回撤、集中度、因子暴露和相对基金/基准偏离。

    所有数值都来自候选权重、快照行情/净值和运行时沙盒复算结果。
    缺失的输入不会被填造，而是进入 data_gaps 并生成可交给
    data_researcher 的 DataRequest 建议；所有建议数据集都必须在数据适配器
    支持的范围内，不请求不存在的 factor_model 等数据集。
    """

    data_gaps: list[dict[str, Any]] = []
    requests: list[DataRequest] = []
    metrics: PortfolioMetrics | None = candidate.metrics
    if quant_engine is not None:
        try:
            metrics = quant_engine.evaluate_candidate(snapshot, candidate)
        except Exception as exc:
            return {
                "tool": "risk.analyze",
                "ok": False,
                "candidate_id": candidate.candidate_id,
                "error": f"{type(exc).__name__}: {exc}",
                "metrics": None,
                "data_gaps": [
                    {
                        "code": "risk_metrics_unavailable",
                        "severity": "high",
                        "message": "候选风险指标无法在运行时复算，需先修复行情或权重数据。",
                    }
                ],
                "data_requests": [
                    DataRequest(
                        requester="risk_researcher",
                        dataset="price_history",
                        symbols=sorted(
                            set(candidate.stock_weights) | set(candidate.proxy_weights)
                        ),
                        fields=["trade_date", "close", "adjusted"],
                        reason=f"复算风险指标失败：{type(exc).__name__}: {exc}",
                    ).model_dump(mode="json")
                ],
                "notes": "风险工具未能完成独立复算，不允许静默判定通过。",
            }
    if metrics is None:
        return {
            "tool": "risk.analyze",
            "ok": False,
            "candidate_id": candidate.candidate_id,
            "error": "候选缺少运行时指标",
            "metrics": None,
            "data_gaps": [
                {
                    "code": "risk_metrics_unavailable",
                    "severity": "high",
                    "message": "候选没有运行时指标。",
                }
            ],
            "data_requests": [],
            "notes": "风险工具需要运行时沙盒结果。",
        }

    # 股票与代理权重若出现同一代码，按合计权重计算集中度，避免字典覆盖导致
    # 权重被静默吞掉；同时记录数据缺口，提示候选权重存在重复资产口径。
    weights: dict[str, float] = {}
    duplicate_symbols: set[str] = set()
    for group in (candidate.stock_weights, candidate.proxy_weights):
        for symbol, raw_weight in group.items():
            weight = float(raw_weight)
            if weight <= 0:
                continue
            if symbol in weights:
                duplicate_symbols.add(symbol)
            weights[symbol] = weights.get(symbol, 0.0) + weight
    if duplicate_symbols:
        data_gaps.append(
            {
                "code": "duplicate_asset_symbols",
                "severity": "high",
                "message": "股票与代理权重存在重复代码："
                + ",".join(sorted(duplicate_symbols))
                + "；集中度按合计权重计算。",
            }
        )
    stock_total = sum(weights.values())
    cash = float(candidate.cash_weight)
    hhi = sum(weight * weight for weight in weights.values()) + cash * cash
    stock_hhi = (
        sum((weight / stock_total) ** 2 for weight in weights.values())
        if stock_total > 0
        else 0.0
    )
    ordered_weights = sorted(weights.values(), reverse=True)
    concentration = {
        "hhi": round(hhi, 10),
        "stock_hhi": round(stock_hhi, 10),
        "effective_holdings": round(1.0 / hhi, 4) if hhi > 0 else None,
        "effective_stock_holdings": (
            round(1.0 / stock_hhi, 4) if stock_hhi > 0 else None
        ),
        "top5_weight": round(sum(ordered_weights[:5]), 10),
        "top10_weight": round(sum(ordered_weights[:10]), 10),
        "max_stock_weight": round(max(weights.values(), default=0.0), 10),
        "cash_weight": round(cash, 10),
        "holding_count": len(weights),
    }

    # 行业集中度：优先快照 stock_industries，缺失时回退到 ask 得到的
    # stock_metadata.industry；否则请求 stock_metadata 才真正能补齐缺口。
    symbols = list(weights)
    industry_map = _industry_map(snapshot, symbols)
    industry_concentration: dict[str, float] | None = None
    if weights and industry_map:
        totals: dict[str, float] = {}
        missing_industry: list[str] = []
        for symbol, weight in weights.items():
            industry = industry_map.get(symbol)
            if not industry:
                missing_industry.append(symbol)
                industry = "未分类"
            totals[industry] = totals.get(industry, 0.0) + weight
        industry_concentration = {
            industry: round(weight, 10)
            for industry, weight in sorted(totals.items())
        }
        if missing_industry:
            data_gaps.append(
                {
                    "code": "industry_map_incomplete",
                    "severity": "medium",
                    "message": "部分持仓缺少行业分类：" + ",".join(sorted(missing_industry)),
                }
            )
            requests.append(
                DataRequest(
                    requester="risk_researcher",
                    dataset="stock_metadata",
                    symbols=sorted(missing_industry),
                    fields=["name", "industry"],
                    reason="集中度审查需要缺失股票的行业分类。",
                )
            )
    elif weights:
        data_gaps.append(
            {
                "code": "industry_map_missing",
                "severity": "medium",
                "message": "快照缺少股票行业映射，无法计算行业集中度。",
            }
        )
        requests.append(
            DataRequest(
                requester="risk_researcher",
                dataset="stock_metadata",
                symbols=sorted(weights),
                fields=["name", "industry"],
                reason="行业集中度审查需要股票行业分类。",
            )
        )

    # 因子暴露：优先采用候选自述并尽量用 factor_scores 复算；缺失时按
    # factor_scores → 快照原始数据独立重算，仍缺失才记录 data_gap 并请求
    # 适配器支持的价格/估值/财务数据。
    params = candidate.construction_parameters or {}
    factor_based = params.get("method") == "factor_mining_portfolio"
    factor_names = [
        str(name).strip()
        for name in (params.get("factors") or params.get("factor_names") or [])
        if str(name).strip()
    ]
    factor_names = list(dict.fromkeys(factor_names))
    factor_scores = params.get("factor_scores")
    if isinstance(factor_scores, dict) and factor_scores and not factor_names:
        for scores in factor_scores.values():
            if isinstance(scores, dict):
                factor_names = [
                    str(name) for name in scores if str(name).strip()
                ]
                break
    provided_exposures = _clean_exposures(params.get("factor_exposures"))
    cleaned_exposures = provided_exposures
    exposure_source = "candidate" if provided_exposures is not None else None
    if (
        provided_exposures is not None
        and isinstance(factor_scores, dict)
        and factor_scores
    ):
        derived = _exposures_from_factor_scores(
            weights, factor_scores, factor_names
        )
        mismatches = _exposure_mismatches(
            provided_exposures, derived, factor_names
        )
        if mismatches:
            details = "；".join(
                f"{name}: 候选 {item['candidate']} vs 复算 {item['recomputed']}"
                for name, item in sorted(mismatches.items())
            )
            data_gaps.append(
                {
                    "code": "factor_exposure_mismatch",
                    "severity": "medium",
                    "message": "候选因子暴露与 factor_scores×权重 复算不一致："
                    + details,
                }
            )
        else:
            unverifiable = [
                name
                for name in (factor_names or list(provided_exposures))
                if name in provided_exposures and name not in derived
            ]
            if unverifiable:
                data_gaps.append(
                    {
                        "code": "factor_exposures_unverified",
                        "severity": "low",
                        "message": "factor_scores 缺少以下因子在加权股票上的取值，"
                        "无法独立复核，当前按候选自述展示："
                        + "、".join(unverifiable),
                    }
                )
    elif provided_exposures is not None and factor_based:
        data_gaps.append(
            {
                "code": "factor_exposures_unverified",
                "severity": "low",
                "message": "候选提供了因子暴露但缺少 factor_scores，风险工具无法独立复核；"
                "当前按候选自述展示，建议由量化工具重新生成带因子得分的候选。",
            }
        )

    if cleaned_exposures is None and factor_based:
        missing_factors = list(factor_names)
        partial_missing: dict[str, list[str]] = {}
        if isinstance(factor_scores, dict) and factor_scores:
            derived = _exposures_from_factor_scores(
                weights, factor_scores, factor_names
            )
            if derived:
                cleaned_exposures = derived
                exposure_source = "derived_from_factor_scores"
                missing_factors = [
                    name for name in factor_names if name not in derived
                ]
        if cleaned_exposures is None:
            if factor_names:
                recomputed = compute_factor_exposures(
                    snapshot, weights, factor_names
                )
                recomputed_exposures = (
                    recomputed.get("factor_exposures") or {}
                )
                missing_factors = list(
                    recomputed.get("missing_factors") or []
                )
                partial_missing = dict(
                    recomputed.get("missing_symbols") or {}
                )
                if recomputed_exposures:
                    cleaned_exposures = recomputed_exposures
                    exposure_source = "recomputed_from_snapshot"
            else:
                missing_factors = []
        if missing_factors or cleaned_exposures is None:
            message = "因子组合缺少完整的因子暴露，风险工具无法独立检查风格暴露。"
            if missing_factors:
                message += "无法复算的因子：" + "、".join(missing_factors) + "。"
            elif not factor_names:
                message += "候选未提供因子清单（factors/factor_names）。"
            if "low_beta" in missing_factors:
                message += " low_beta 当前没有受支持的数据源可补充 beta。"
            data_gaps.append(
                {
                    "code": "factor_exposures_missing",
                    "severity": "medium",
                    "message": message,
                }
            )
            _append_factor_requests(
                requests,
                weights,
                missing_factors,
                factor_names,
            )
        partial_factors = sorted(
            name for name, symbols_ in partial_missing.items() if symbols_
        )
        if partial_factors:
            details = "；".join(
                f"{name}: {','.join(partial_missing[name])}"
                for name in partial_factors
            )
            data_gaps.append(
                {
                    "code": "factor_exposures_partial",
                    "severity": "medium",
                    "message": "部分加权股票缺少因子值，相关因子暴露按中性 0 计入："
                    + details,
                }
            )
            _append_factor_requests(
                requests,
                weights,
                partial_factors,
                factor_names,
            )

    target_code = snapshot.target_fund_code or snapshot.reference_fund_code
    target_name = snapshot.target_fund_name or snapshot.reference_fund_name
    relative_to_target: dict[str, Any] | None = None
    if target_code:
        relative_to_target = {
            "target_type": "target_fund" if snapshot.target_fund_code else "reference_fund",
            "fund_code": target_code,
            "fund_name": target_name,
            "daily_mse": metrics.daily_mse,
            "total_return_gap": metrics.total_return_gap,
            "tracking_error": metrics.tracking_error,
            "r_squared": metrics.r_squared,
            "shadow_total_return": metrics.shadow_total_return,
            "fund_total_return": metrics.fund_total_return,
            "lookback_days": metrics.lookback_days,
        }
        if metrics.daily_mse is None or metrics.total_return_gap is None:
            data_gaps.append(
                {
                    "code": "target_fund_nav_missing",
                    "severity": "high",
                    "message": "目标/参考基金净值不足，无法计算相对偏离。",
                }
            )
            requests.append(
                DataRequest(
                    requester="risk_researcher",
                    dataset="fund_nav",
                    symbols=[target_code],
                    fields=["nav_date", "unit_nav"],
                    reason="需要目标/参考基金净值计算偏离和跟踪误差。",
                )
            )

    benchmark_bars = _benchmark_bars(snapshot)
    benchmark: dict[str, Any] | None = None
    if snapshot.benchmark_index_code:
        # 与可视化口径一致：基准收益按候选持仓共同交易日对齐；持仓窗口首日
        # 缺行情、新股或指数缺失日不再用 lookback 全窗口首末指数点位硬算。
        alignment = _benchmark_alignment(snapshot, weights)
        benchmark_return = alignment["total_return"]
        missing_dates = list(alignment["missing_dates"])
        benchmark = {
            "index_code": snapshot.benchmark_index_code,
            "index_name": snapshot.benchmark_index_name,
            "is_default": snapshot.benchmark_index_is_default,
            "source": snapshot.benchmark_index_source,
            "observations": alignment["observations"],
            "total_return": benchmark_return,
            "portfolio_excess_return": (
                metrics.shadow_total_return - benchmark_return
                if benchmark_return is not None
                and metrics.shadow_total_return is not None
                else None
            ),
            "alignment_basis": alignment["alignment_basis"],
            "holding_common_dates": alignment["holding_common_dates"],
            "alignment_start": alignment["window_start"],
            "alignment_end": alignment["window_end"],
            "missing_dates": [day.isoformat() for day in missing_dates],
        }
        if weights and alignment["holding_common_dates"] < 2:
            data_gaps.append(
                {
                    "code": "benchmark_alignment_unavailable",
                    "severity": "medium",
                    "message": "候选持仓与快照价格的共同交易日不足两日，"
                    "无法按持仓窗口对齐基准收益；已退回指数/净值日期口径。",
                }
            )
        if alignment["index_available"] and missing_dates:
            preview = "、".join(day.isoformat() for day in missing_dates[:10])
            if len(missing_dates) > 10:
                preview += f" 等共 {len(missing_dates)} 个交易日"
            data_gaps.append(
                {
                    "code": "benchmark_alignment_missing",
                    "severity": "medium",
                    "message": "基准指数在候选持仓共同交易日缺失行情："
                    + preview
                    + "；基准收益已按有行情的共同交易日对齐。",
                    "missing_dates": [
                        day.isoformat() for day in missing_dates
                    ],
                }
            )
        if benchmark_return is None:
            message = "基准指数行情不足，无法比较相对基准收益。"
            if (
                benchmark_bars
                and alignment["holding_common_dates"] >= 2
                and alignment["index_available"]
            ):
                message = (
                    "基准指数与候选持仓的共同交易日不足两日，"
                    "无法计算对齐后的相对基准收益。"
                )
            data_gaps.append(
                {
                    "code": "benchmark_index_missing",
                    "severity": "medium",
                    "message": message,
                }
            )
            requests.append(
                DataRequest(
                    requester="risk_researcher",
                    dataset="benchmark_index",
                    symbols=[snapshot.benchmark_index_code],
                    fields=["trade_date", "close"],
                    reason="需要基准指数收盘序列评估相对基准收益和波动。",
                )
            )
    else:
        data_gaps.append(
            {
                "code": "benchmark_index_unresolved",
                "severity": "medium",
                "message": "未确定基准指数（应有基金跟踪指数或默认中证500）。",
            }
        )
        requests.append(
            DataRequest(
                requester="risk_researcher",
                dataset="benchmark_index",
                symbols=["000905"],
                fields=["trade_date", "close"],
                reason="默认基准中证500数据缺失。",
            )
        )

    if weights and (
        metrics.annualized_volatility is None or metrics.max_drawdown is None
    ):
        data_gaps.append(
            {
                "code": "risk_metrics_incomplete",
                "severity": "medium",
                "message": "候选年化波动率或最大回撤缺失，无法完整评估组合风险。",
            }
        )
        requests.append(
            DataRequest(
                requester="risk_researcher",
                dataset="price_history",
                symbols=sorted(weights),
                fields=["trade_date", "close", "adjusted"],
                reason="重算年化波动率与最大回撤需要完整的加权资产前复权行情。",
                required=False,
            )
        )
    if (
        weights
        and metrics.coverage is not None
        and metrics.coverage < 1.0 - 1e-9
    ):
        data_gaps.append(
            {
                "code": "coverage_incomplete",
                "severity": "medium",
                "message": f"回看窗口共同交易日覆盖率仅 {metrics.coverage:.2%}，"
                "波动、回撤和相对基准指标基于不完整共同交易日。",
            }
        )
        requests.append(
            DataRequest(
                requester="risk_researcher",
                dataset="price_history",
                symbols=sorted(weights),
                fields=["trade_date", "close", "adjusted"],
                reason="补齐加权资产行情，提高共同交易日覆盖率。",
                required=False,
            )
        )
        if target_code:
            requests.append(
                DataRequest(
                    requester="risk_researcher",
                    dataset="fund_nav",
                    symbols=[target_code],
                    fields=["nav_date", "unit_nav"],
                    reason="补齐目标/参考基金净值，提高共同交易日覆盖率。",
                    required=False,
                )
            )
    if metrics.lookback_days > 0 and metrics.lookback_days < 60:
        data_gaps.append(
            {
                "code": "short_lookback",
                "severity": "medium",
                "message": f"回看窗口仅 {metrics.lookback_days} 个交易日，风险估计不稳定。",
            }
        )

    deduped_requests = _dedupe_requests(requests)
    return {
        "tool": "risk.analyze",
        "ok": True,
        "candidate_id": candidate.candidate_id,
        "metrics": {
            "annualized_volatility": metrics.annualized_volatility,
            "max_drawdown": metrics.max_drawdown,
            "shadow_total_return": metrics.shadow_total_return,
            "lookback_days": metrics.lookback_days,
            "coverage": metrics.coverage,
            "concentration": concentration,
            "industry_concentration": industry_concentration,
            "factor_exposures": cleaned_exposures,
            "factor_exposures_source": exposure_source,
            "relative_to_target": relative_to_target,
            "benchmark": benchmark,
        },
        "data_gaps": data_gaps,
        "data_requests": [
            item.model_dump(mode="json") for item in deduped_requests
        ],
        "notes": (
            "风险数值由候选权重、快照行情/净值和运行时复算结果得到；"
            "因子暴露优先用 factor_scores 或快照原始数据独立复核，缺失时才以候选自述展示。"
            "基准收益按候选持仓共同交易日对齐（与图表口径一致），指数缺失日写入 "
            "benchmark_alignment_missing；已有基准指数时 ask 只请求同一代码，不切换已解析基准。"
            "data_gaps 非空时风控应判断是否通过 ask 请求 data_researcher 补充，"
            "或在 limitations 中明确记录；data_requests 只包含数据适配器支持的数据集。"
        ),
    }


def _clean_exposures(payload: Any) -> dict[str, float] | None:
    if not isinstance(payload, dict) or not payload:
        return None
    cleaned: dict[str, float] = {}
    for name, value in payload.items():
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number):
            cleaned[str(name)] = round(number, 10)
    return cleaned or None


def _exposures_from_factor_scores(
    weights: dict[str, float],
    factor_scores: Any,
    factor_names: list[str],
) -> dict[str, float]:
    """用候选保存的因子得分与权重加权得到组合暴露（现金暴露为 0）。"""

    if not isinstance(factor_scores, dict) or not factor_scores:
        return {}
    names = list(factor_names)
    if not names:
        for scores in factor_scores.values():
            if isinstance(scores, dict):
                names = [
                    str(name) for name in scores if str(name).strip()
                ]
                break
    result: dict[str, float] = {}
    for name in names:
        total = 0.0
        seen = False
        for symbol, weight in weights.items():
            scores = factor_scores.get(symbol)
            if not isinstance(scores, dict):
                continue
            raw = scores.get(name)
            if raw is None:
                continue
            try:
                number = float(raw)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(number):
                continue
            total += float(weight) * number
            seen = True
        if seen:
            result[str(name)] = round(total, 10)
    return result


def _exposure_mismatches(
    provided: dict[str, float],
    derived: dict[str, float],
    factor_names: list[str],
) -> dict[str, dict[str, float]]:
    names = [
        name for name in factor_names if name in provided and name in derived
    ]
    if not names:
        names = sorted(set(provided) & set(derived))
    mismatches: dict[str, dict[str, float]] = {}
    for name in names:
        if abs(provided[name] - derived[name]) > 1e-6:
            mismatches[name] = {
                "candidate": provided[name],
                "recomputed": derived[name],
            }
    return mismatches


def _append_factor_requests(
    requests: list[DataRequest],
    weights: dict[str, float],
    missing_factors: list[str],
    factor_names: list[str],
) -> None:
    symbols = sorted(weights)
    if not symbols:
        return
    if not factor_names:
        requests.append(
            DataRequest(
                requester="risk_researcher",
                dataset="price_history",
                symbols=symbols,
                fields=["trade_date", "close", "adjusted"],
                reason="因子组合缺少因子暴露和因子清单，需要原始行情并由量化工具重新生成带暴露的候选。",
                required=False,
            )
        )
        return
    missing = set(missing_factors)
    if missing & _PRICE_FACTOR_NAMES:
        requests.append(
            DataRequest(
                requester="risk_researcher",
                dataset="price_history",
                symbols=symbols,
                fields=["trade_date", "close", "adjusted"],
                reason="因子暴露独立复算需要加权资产的前复权行情。",
                required=False,
            )
        )
    if missing & _VALUE_FACTOR_NAMES:
        requests.append(
            DataRequest(
                requester="risk_researcher",
                dataset="valuation",
                symbols=symbols,
                fields=["pe_ttm", "pb", "total_mv"],
                reason="价值/规模因子暴露复算需要 as_of 前估值与市值数据。",
                required=False,
            )
        )
    if missing & _FUNDAMENTAL_FACTOR_NAMES:
        requests.append(
            DataRequest(
                requester="risk_researcher",
                dataset="fundamentals",
                symbols=symbols,
                fields=["roe", "net_profit_growth", "revenue_growth"],
                reason="质量/成长因子暴露复算需要 as_of 前财务指标。",
                required=False,
            )
        )


def _industry_map(snapshot: Snapshot, symbols: list[str]) -> dict[str, str]:
    """合并快照行业分类与 ask 补充的 stock_metadata 行业。"""

    additional = snapshot.additional_data or {}
    result: dict[str, str] = {}
    for symbol in symbols:
        raw = snapshot.stock_industries.get(symbol)
        if not raw:
            meta: dict[str, Any] = {}
            for section in ("metadata", "valuation", "fundamentals", "market_cap"):
                payload = additional.get(section)
                if not isinstance(payload, dict):
                    continue
                item = payload.get(symbol)
                if isinstance(item, dict):
                    meta.update(item)
                if (
                    section == "metadata"
                    and isinstance(payload.get("symbols"), dict)
                    and isinstance(payload["symbols"].get(symbol), dict)
                ):
                    meta.update(payload["symbols"][symbol])
            item = additional.get(symbol)
            if isinstance(item, dict):
                meta.update(item)
            item = (snapshot.stock_metadata or {}).get(symbol)
            if isinstance(item, dict):
                meta.update(item)
            raw = meta.get("industry")
        if raw:
            result[symbol] = normalize_industry_name(raw)
    return result


def _benchmark_bars(snapshot: Snapshot) -> list[Any]:
    code = snapshot.benchmark_index_code
    bars = [
        bar
        for bar in snapshot.benchmark_index_prices
        if code is None or bar.index_code == code
    ]
    return sorted(bars, key=lambda item: item.trade_date)


def _benchmark_window(snapshot: Snapshot) -> tuple[date | None, date]:
    if snapshot.lookback_window is not None:
        return snapshot.lookback_window.start, min(
            snapshot.lookback_window.end, snapshot.as_of
        )
    return snapshot.fit_window.start, snapshot.as_of


def _holding_common_dates(
    snapshot: Snapshot,
    weights: dict[str, float],
    start: date | None,
    end: date,
) -> list[date]:
    """候选权重股票（含代理）与快照价格的共同交易日，<= as_of。"""

    if not weights:
        return []
    dates_by_symbol: list[set[date]] = []
    for symbol in weights:
        symbol_dates = {
            bar.trade_date
            for bar in snapshot.stock_prices
            if bar.symbol == symbol
            and bar.close > 0
            and (start is None or bar.trade_date >= start)
            and bar.trade_date <= end
        }
        if not symbol_dates:
            return []
        dates_by_symbol.append(symbol_dates)
    common = set.intersection(*dates_by_symbol)
    return sorted(day for day in common if day <= snapshot.as_of)


def _benchmark_alignment(
    snapshot: Snapshot,
    weights: dict[str, float] | None,
) -> dict[str, Any]:
    """按候选持仓共同交易日对齐基准收益，口径与可视化图表一致。

    1. 先取候选权重股票与快照价格的共同交易日（<= as_of）；
    2. 若存在目标/参考基金净值或基准指数行情，只保留这些比较序列也有
       行情的共同日期（至少两日时才裁剪）；
    3. 用对齐后首个和最后一个指数点位计算基准收益；持仓共同交易日中
       指数缺失的日期写入 missing_dates，供 data_gaps 记录。
    """

    start, end = _benchmark_window(snapshot)
    bars = [
        bar
        for bar in _benchmark_bars(snapshot)
        if bar.close > 0
        and (start is None or bar.trade_date >= start)
        and bar.trade_date <= end
        and bar.trade_date <= snapshot.as_of
    ]
    index_map = {bar.trade_date: float(bar.close) for bar in bars}
    holding_dates = _holding_common_dates(snapshot, weights or {}, start, end)
    basis = "holding_common_dates"
    dates = list(holding_dates)
    target_code = snapshot.target_fund_code or snapshot.reference_fund_code
    nav_map: dict[date, float] = {}
    if target_code:
        nav_map = {
            nav.nav_date: float(nav.unit_nav)
            for nav in snapshot.fund_nav
            if nav.unit_nav > 0
            and (start is None or nav.nav_date >= start)
            and nav.nav_date <= end
            and nav.nav_date <= snapshot.as_of
        }
    if len(dates) < 2:
        # 全现金或持仓共同交易日不足时，退回指数/基金净值辅助日期。
        auxiliary = set(index_map) | set(nav_map)
        dates = sorted(day for day in auxiliary if day <= snapshot.as_of)
        basis = "auxiliary_dates"
    for value_map in (nav_map, index_map):
        if not value_map:
            continue
        common = [day for day in dates if day in value_map]
        if len(common) >= 2:
            dates = common
    aligned_index_dates = [day for day in dates if day in index_map]
    total_return = None
    if len(aligned_index_dates) >= 2:
        first_close = index_map[aligned_index_dates[0]]
        last_close = index_map[aligned_index_dates[-1]]
        if first_close > 0:
            total_return = round(last_close / first_close - 1.0, 10)
    missing_dates: list[date] = []
    if basis == "holding_common_dates" and holding_dates:
        missing_dates = sorted(
            day for day in holding_dates if day not in index_map
        )
    return {
        "total_return": total_return,
        "observations": len(aligned_index_dates),
        "alignment_basis": basis,
        "holding_common_dates": len(holding_dates),
        "window_start": dates[0].isoformat() if dates else None,
        "window_end": dates[-1].isoformat() if dates else None,
        "missing_dates": missing_dates,
        "index_available": bool(index_map),
    }


def _benchmark_total_return(
    snapshot: Snapshot,
    weights: dict[str, float] | None = None,
) -> float | None:
    """基准指数区间收益。

    传入候选权重时按持仓共同交易日对齐；不传权重时保持旧口径（回看窗口
    内指数首末点位），仅用于兼容旧调用。
    """

    if weights is not None:
        return _benchmark_alignment(snapshot, weights)["total_return"]
    start, end = _benchmark_window(snapshot)
    selected = [
        bar
        for bar in _benchmark_bars(snapshot)
        if bar.close > 0
        and (start is None or bar.trade_date >= start)
        and bar.trade_date <= end
        and bar.trade_date <= snapshot.as_of
    ]
    if len(selected) < 2:
        return None
    return round(selected[-1].close / selected[0].close - 1.0, 10)


def _dedupe_requests(requests: list[DataRequest]) -> list[DataRequest]:
    merged: dict[tuple[Any, ...], DataRequest] = {}
    order: list[tuple[Any, ...]] = []
    for item in requests:
        key = (
            item.dataset,
            tuple(item.symbols),
            tuple(item.fields),
        )
        if key in merged:
            existing = merged[key]
            if item.required and not existing.required:
                merged[key] = existing.model_copy(update={"required": True})
            continue
        merged[key] = item
        order.append(key)
    return [merged[key] for key in order]
