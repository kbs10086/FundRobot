from __future__ import annotations

import hashlib
import importlib
import json
import logging
import math
import os
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

from fund_shadow.rate_limit import SlidingWindowRateLimiter
from fund_shadow.schemas import (
    AssetAllocation,
    BondHolding,
    DataRequest,
    DataQuality,
    DateWindow,
    DisclosedHolding,
    FundNav,
    IndexBar,
    IndustryAllocation,
    PortfolioVersion,
    PriceBar,
    QualityCheck,
    Snapshot,
    TaskRequest,
)

logger = logging.getLogger(__name__)

# AKShare 内部提供多组互不相同的行情端点，按成熟项目的做法依次轮换，
# 避免单一东方财富 push2 接口被限流后整条研究链路失败。
_ENDPOINT_FUNCTIONS: dict[str, tuple[str, ...]] = {
    "eastmoney": ("stock_zh_a_hist_em", "stock_zh_a_hist"),
    "sina": ("stock_zh_a_hist_sina", "stock_zh_a_daily"),
    "tencent": ("stock_zh_a_hist_tx",),
}
_ENDPOINT_SOURCE: dict[str, str] = {
    "eastmoney": "akshare.eastmoney",
    "sina": "akshare.sina",
    "tencent": "akshare.tencent",
    "baostock": "baostock",
}
_DEFAULT_KLINE_ENDPOINTS = ("eastmoney", "sina", "tencent")
_PREFERRED_SOURCE = "akshare.eastmoney"
_DEFAULT_BENCHMARK_INDEX_CODE = "000905"
_DEFAULT_BENCHMARK_INDEX_NAME = "中证500"
_DEFAULT_UNIVERSE_INDEX_CODE = "000300"
_DEFAULT_UNIVERSE_LIMIT = 50
# 财务指标列名带“(%)”，AKShare 返回的是百分点数值（0.9 表示 0.9%，16 表示 16%）。
# 入库时保持原始百分点并显式声明单位，由下游统一除以 100 转为小数比例。
_FINANCIAL_METRIC_UNITS: dict[str, str] = {
    "roe": "percent",
    "net_profit_growth": "percent",
    "revenue_growth": "percent",
    "debt_ratio": "percent",
}
_INDEX_ALIASES: dict[str, tuple[str, str]] = {
    "上证指数": ("000001", "上证指数"),
    "上证综指": ("000001", "上证指数"),
    "沪深300": ("000300", "沪深300"),
    "中证500": ("000905", "中证500"),
    "中证1000": ("000852", "中证1000"),
    "上证50": ("000016", "上证50"),
    "科创50": ("000688", "科创50"),
    "科创板50": ("000688", "科创50"),
    "上证科创板50": ("000688", "科创50"),
    "科创100": ("000698", "科创100"),
    "创业板指": ("399006", "创业板指"),
    "创业板50": ("399673", "创业板50"),
    "深证成指": ("399001", "深证成指"),
    "中证800": ("000906", "中证800"),
    "中证100": ("000903", "中证100"),
    "中证A500": ("000510", "中证A500"),
    "深证100": ("399330", "深证100"),
    "北证50": ("899050", "北证50"),
}


class DataUnavailableError(RuntimeError):
    """真实数据源无可用数据，且没有可显式降级的缓存。"""


class AKShareDataProvider:
    """多来源行情与基金数据提供器。

    默认策略与 TradingAgents-CN 等成熟项目一致：

    - 本地缓存优先，缓存按标的/接口持久化并支持跨窗口裁剪复用；
    - 逐股行情按 ``AKSHARE_KLINE_ENDPOINTS`` 顺序在东方财富、新浪、腾讯之间切换；
    - 遇到明确的限流异常后，对应端点进入冷却期，后续标的直接走下一来源；
    - 所有 AKShare 端点均不可用时，可选用 BaoStock 作为最后一道免费备选；
    - 所有真实网络调用共享固定最小间隔与滑动窗口速率限制；
    - 每条行情记录显式保存数据来源与复权口径，不以静默混用的方式补齐数据。
    """

    def __init__(
        self,
        cache_dir: Path,
        cache_hours: float = 24,
        request_interval_seconds: float = 1.0,
        *,
        monitor_cache_hours: float | None = None,
        max_calls_per_minute: int = 40,
        endpoint_cooldown_seconds: float = 300.0,
        kline_endpoints: list[str] | tuple[str, ...] | None = None,
        enable_baostock: bool = False,
        progress_callback: Callable[[str], None] | None = None,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
    ):
        if cache_hours < 0:
            raise ValueError("cache_hours 不能为负数")
        if monitor_cache_hours is not None and monitor_cache_hours < 0:
            raise ValueError("monitor_cache_hours 不能为负数")
        if request_interval_seconds < 0:
            raise ValueError("request_interval_seconds 不能为负数")
        if endpoint_cooldown_seconds < 0:
            raise ValueError("endpoint_cooldown_seconds 不能为负数")
        if max_calls_per_minute < 1:
            raise ValueError("max_calls_per_minute 必须大于等于 1")
        endpoints = list(kline_endpoints or _DEFAULT_KLINE_ENDPOINTS)
        if not endpoints:
            raise ValueError("kline_endpoints 至少需要一个端点")
        unknown = [item for item in endpoints if item not in _ENDPOINT_FUNCTIONS]
        if unknown:
            raise ValueError(f"未知的行情端点: {', '.join(unknown)}")
        self.kline_endpoints = list(dict.fromkeys(endpoints))
        self.cache_dir = Path(cache_dir).resolve()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.cache_hours = float(cache_hours)
        self.monitor_cache_hours = float(
            cache_hours if monitor_cache_hours is None else monitor_cache_hours
        )
        self.request_interval_seconds = float(request_interval_seconds)
        self.max_calls_per_minute = int(max_calls_per_minute)
        self.endpoint_cooldown_seconds = float(endpoint_cooldown_seconds)
        self.enable_baostock = bool(enable_baostock)
        self._progress_callback = progress_callback
        self._clock = clock or time.monotonic
        self._sleep = sleeper or time.sleep
        self._limiter = SlidingWindowRateLimiter(
            self.max_calls_per_minute,
            60.0,
            clock=self._clock,
            sleeper=self._sleep,
        )
        self._last_request_started_at: float | None = None
        self._cooldown_until: dict[str, float] = {}
        self._legacy_index: dict[str, list[dict[str, Any]]] = {}
        self._warnings: list[str] = []

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def build_snapshot(self, request: TaskRequest) -> Snapshot:
        self._warnings = []
        validation = request.validation_window or request.fit_window
        start = min(request.fit_window.start, validation.start)
        # 回看窗口需要覆盖到 as_of；拟合/验证指标仍只使用各自窗口。
        end = request.as_of
        lookback_days = int(getattr(request, "lookback_trading_days", 90) or 90)
        history_start = request.as_of - timedelta(
            days=int(lookback_days * 1.7) + 30
        )
        fetch_start = min(start, history_start)
        holdings: list[DisclosedHolding] = []
        latest_quarterly: list[DisclosedHolding] = []
        fund_nav: list[FundNav] = []
        target_name = request.target_fund_name
        reference_fund_name: str | None = None
        reference_fund_code = (
            request.reference_fund_code
            if request.task_mode == "portfolio_build"
            else None
        )
        user_universe = [
            symbol
            for symbol in dict.fromkeys(
                str(item).strip() for item in request.universe if str(item).strip()
            )
        ]
        if (
            request.task_mode == "portfolio_build"
            and not reference_fund_code
            and not user_universe
        ):
            user_universe = self._get_default_universe(request.as_of)
            self._warnings.append(
                "未显式提供股票池，已使用默认股票池；"
                "默认池存在样本选择偏差，报告中应明确说明。"
            )
        fund_type: str | None = None
        fund_benchmark: str | None = None
        investment_strategy: str | None = None
        investment_objective: str | None = None
        tracking_index_name: str | None = None
        benchmark_index_bars: list[IndexBar] = []
        benchmark_index_code: str | None = None
        benchmark_index_name: str | None = None
        benchmark_index_source: str | None = None
        benchmark_index_is_default = False
        benchmark_index_reason: str | None = None
        industry_allocation: list[IndustryAllocation] = []
        bond_holdings: list[BondHolding] = []
        asset_allocation: list[AssetAllocation] = []
        stock_industries: dict[str, str] = {}
        complete_report_kind: str | None = None
        complete_report_id: str | None = None
        complete_report_availability_date: date | None = None
        latest_quarterly_report_id: str | None = None
        report_index: dict[tuple[date, str], list[tuple[date, str]]] = {}

        fund_data_code = (
            request.target_fund_code
            if request.task_mode == "fund_shadow"
            else reference_fund_code
        )
        if fund_data_code:
            fund_code = fund_data_code
            (
                holdings,
                latest_quarterly,
                complete_meta,
                quarterly_meta,
                report_index,
                announced_name,
            ) = self._get_holdings(
                fund_code,
                min(start.year, request.as_of.year - 1),
                request.as_of.year,
                request.as_of,
            )
            profile = self._get_fund_profile(fund_code)
            if request.task_mode == "fund_shadow":
                target_name = target_name or announced_name
            else:
                reference_fund_name = profile.get("fund_name") or announced_name
            if complete_meta is not None:
                complete_report_kind = complete_meta.get("kind")
                complete_report_id = complete_meta.get("report_id")
                complete_report_availability_date = complete_meta.get(
                    "availability_date"
                )
            if quarterly_meta is not None:
                latest_quarterly_report_id = quarterly_meta.get("report_id")
            fund_type = profile.get("fund_type")
            fund_benchmark = profile.get("fund_benchmark")
            investment_strategy = profile.get("investment_strategy")
            investment_objective = profile.get("investment_objective")
            tracking_index_name = profile.get("tracking_index")
            if request.task_mode == "fund_shadow":
                target_name = target_name or profile.get("fund_name")
            industry_allocation = self._get_industry_allocation(
                fund_code, request.as_of, report_index
            )
            bond_holdings = self._get_bond_holdings(
                fund_code, request.as_of, report_index
            )
            asset_allocation = self._get_asset_allocation(
                fund_code,
                request.as_of,
                report_index,
                complete_meta or quarterly_meta,
            )
            fund_nav = self._get_fund_nav(fund_code, fetch_start, end)
        (
            benchmark_index_code,
            benchmark_index_name,
            benchmark_index_is_default,
            benchmark_index_reason,
        ) = self._resolve_benchmark_index(
            fund_type=fund_type,
            fund_benchmark=fund_benchmark,
            tracking_index=tracking_index_name,
            fund_name=target_name or reference_fund_name,
        )
        if benchmark_index_code:
            try:
                benchmark_index_bars = self._get_index_prices(
                    benchmark_index_code,
                    benchmark_index_name or "",
                    fetch_start,
                    end,
                )
                if benchmark_index_bars:
                    benchmark_index_source = benchmark_index_bars[-1].source
            except Exception as exc:
                self._warnings.append(
                    f"基准指数 {benchmark_index_name or benchmark_index_code} 行情获取失败：{exc}"
                )
        fund_symbols = sorted({holding.symbol for holding in holdings})
        if request.task_mode == "fund_shadow":
            symbols = fund_symbols
        else:
            symbols = sorted(set(fund_symbols) | set(user_universe))

        if not symbols:
            raise DataUnavailableError("没有可获取行情的股票或披露持仓")
        if reference_fund_code and not holdings:
            raise DataUnavailableError(
                f"参考基金 {reference_fund_code} 没有可用的股票持仓，无法构建股票组合"
            )
        prices: list[PriceBar] = []
        for symbol in symbols:
            prices.extend(self._get_stock_prices(symbol, fetch_start, end))
        stock_industries = self._get_stock_industries(symbols, request.as_of)

        lookback_window: DateWindow | None = None
        effective_lookback_days = 0
        if request.task_mode == "fund_shadow":
            lookback_symbols = symbols
            lookback_nav = fund_nav
        elif reference_fund_code:
            lookback_symbols = fund_symbols or symbols
            lookback_nav = fund_nav
        else:
            lookback_symbols = user_universe or symbols
            lookback_nav = []
        lookback_window, effective_lookback_days = self._compute_lookback_window(
            lookback_symbols,
            prices,
            lookback_nav,
            request.as_of,
            lookback_days,
        )

        coverage_start = lookback_window.start if lookback_window else start
        coverage_end = lookback_window.end if lookback_window else end
        coverage = self._coverage(
            symbols, prices, fund_nav, coverage_start, coverage_end
        )
        provenance_detail, provenance_warnings = self._provenance(prices, fund_nav)
        self._warnings.extend(provenance_warnings)
        checks = [
            QualityCheck(
                name="point_in_time",
                status="pass",
                detail=f"行情、净值和披露可得日均不晚于 {request.as_of.isoformat()}",
            ),
            QualityCheck(
                name="common_date_coverage",
                status="pass" if coverage > 0 else "fail",
                detail=f"完整共同交易日覆盖率为 {coverage:.4f}",
            ),
            QualityCheck(
                name="data_source_provenance",
                status="pass",
                detail=provenance_detail,
            ),
            QualityCheck(
                name="benchmark_index",
                status="pass" if benchmark_index_bars else "warn",
                detail=(
                    f"基准指数：{benchmark_index_name}（{benchmark_index_code}）；"
                    f"判断：{benchmark_index_reason}；"
                    + (
                        f"可用收盘序列 {len(benchmark_index_bars)} 条"
                        if benchmark_index_bars
                        else "未取得指数收盘序列，报告无法展示基准比较"
                    )
                ),
            ),
        ]
        if request.task_mode == "fund_shadow":
            checks.append(
                QualityCheck(
                    name="complete_holdings_anchor",
                    status="pass" if complete_report_kind else "warn",
                    detail=(
                        f"锚定完整持仓类型：{complete_report_kind}，报告 ID：{complete_report_id}，"
                        f"可得日：{complete_report_availability_date}"
                        if complete_report_kind
                        else "未找到 as_of 前可得的中报/年报完整持仓，已退回最近一期披露持仓"
                    ),
                )
            )
        elif reference_fund_code:
            checks.append(
                QualityCheck(
                    name="reference_fund_identity",
                    status=(
                        "pass"
                        if reference_fund_name and complete_report_kind
                        else "warn"
                    ),
                    detail=(
                        f"参考基金：{reference_fund_name or reference_fund_code}；"
                        f"完整持仓类型：{complete_report_kind or '未取得'}；"
                        f"报告 ID：{complete_report_id or '—'}；"
                        f"可得日：{complete_report_availability_date or '—'}"
                    ),
                )
            )
        checks.append(
            QualityCheck(
                name="lookback_window",
                status=(
                    "pass"
                    if lookback_window is not None
                    and effective_lookback_days >= lookback_days
                    else "warn"
                ),
                detail=(
                    f"请求最近 {lookback_days} 个交易日；实际可用 "
                    f"{effective_lookback_days} 个收益日"
                    + (
                        f"，窗口 {lookback_window.start} 至 {lookback_window.end}"
                        if lookback_window
                        else "，无法形成共同交易日窗口"
                    )
                ),
            )
        )
        if lookback_window is not None and effective_lookback_days < lookback_days:
            self._warnings.append(
                f"共同交易日不足 {lookback_days} 个，实际仅使用 "
                f"{effective_lookback_days} 个交易日"
            )
        if coverage < 1:
            self._warnings.append("部分日期缺少一个或多个资产行情，量化时仅使用完整共同交易日")
        eligible = coverage > 0 and all(check.status != "fail" for check in checks)
        snapshot = Snapshot(
            task_mode=request.task_mode,
            target_fund_code=(
                request.target_fund_code
                if request.task_mode == "fund_shadow"
                else None
            ),
            target_fund_name=(
                target_name if request.task_mode == "fund_shadow" else None
            ),
            reference_fund_code=reference_fund_code,
            reference_fund_name=reference_fund_name,
            user_universe=user_universe,
            as_of=request.as_of,
            fit_window=request.fit_window,
            validation_window=validation,
            holdings=holdings,
            latest_quarterly_holdings=latest_quarterly,
            stock_prices=prices,
            fund_nav=fund_nav,
            fund_type=fund_type,
            fund_benchmark=fund_benchmark,
            investment_strategy=investment_strategy,
            investment_objective=investment_objective,
            benchmark_index_code=benchmark_index_code,
            benchmark_index_name=benchmark_index_name,
            benchmark_index_source=benchmark_index_source,
            benchmark_index_is_default=benchmark_index_is_default,
            benchmark_index_reason=benchmark_index_reason,
            benchmark_index_prices=benchmark_index_bars,
            industry_allocation=industry_allocation,
            bond_holdings=bond_holdings,
            asset_allocation=asset_allocation,
            stock_industries=stock_industries,
            lookback_window=lookback_window,
            complete_report_kind=complete_report_kind,
            complete_report_id=complete_report_id,
            complete_report_availability_date=complete_report_availability_date,
            latest_quarterly_report_id=latest_quarterly_report_id,
            source=self._snapshot_source(prices, fund_nav),
            quality=DataQuality(
                eligible=eligible,
                checks=checks,
                warnings=list(dict.fromkeys(self._warnings)),
                blockers=[] if eligible else ["没有完整共同交易日"],
                coverage=coverage,
            ),
        )
        if request.target_fund_code:
            mapping_path = self.cache_dir / f"snapshot-fund-{snapshot.snapshot_id}.json"
            self._atomic_write(mapping_path, {
                "snapshot_id": snapshot.snapshot_id,
                "fund_code": request.target_fund_code,
            })
        return snapshot

    def resolve_public_fund(self, fund_code: str) -> dict[str, Any]:
        """校验并解析公募基金代码，供交互式模仿基金选择使用。"""
        code = (fund_code or "").strip()
        if not re.fullmatch(r"\d{6}", code):
            raise DataUnavailableError("公募基金代码必须是 6 位数字")
        self._warnings = []
        ak = self._akshare()
        if hasattr(ak, "fund_overview_em"):
            try:
                records = self._cached(
                    "fund_overview",
                    {"fund_code": code},
                    lambda: self._load_fund_overview(code),
                )
            except Exception as exc:
                raise DataUnavailableError(
                    f"基金代码 {code} 未识别为可查询的公募基金：{exc}"
                ) from exc
            if not records:
                raise DataUnavailableError(
                    f"基金代码 {code} 未识别为可查询的公募基金"
                )
            name = self._optional_text(records[0].get("基金简称")) or self._optional_text(
                records[0].get("基金全称")
            )
            if not name:
                raise DataUnavailableError(
                    f"基金代码 {code} 未返回有效的公募基金名称"
                )
        profile = self._get_fund_profile(code)
        if not profile.get("fund_name"):
            raise DataUnavailableError(
                f"基金代码 {code} 未识别为可查询的公募基金"
            )
        return {
            "fund_code": code,
            "fund_name": profile.get("fund_name"),
            "fund_type": profile.get("fund_type"),
            "fund_benchmark": profile.get("fund_benchmark"),
            "tracking_index": profile.get("tracking_index"),
            "investment_strategy": profile.get("investment_strategy"),
            "investment_objective": profile.get("investment_objective"),
        }

    # ------------------------------------------------------------------
    # 基金跟踪指数与默认股票池
    # ------------------------------------------------------------------
    @staticmethod
    def _clean_profile_text(value: str | None) -> str | None:
        """清洗基金概况中的占位符，避免把“--/无”等当成有效文本。"""

        text = AKShareDataProvider._optional_text(value)
        if not text:
            return None
        compact = re.sub(r"[\s\u3000]+", "", text).strip("。.;；,，、")
        if not compact:
            return None
        if compact.lower() in {
            "-",
            "--",
            "---",
            "—",
            "——",
            "–",
            "/",
            "\\",
            "无",
            "暂无",
            "无数据",
            "不适用",
            "n/a",
            "na",
            "none",
            "null",
        }:
            return None
        if (
            "无业绩比较基准" in compact
            or "无比较基准" in compact
            or "暂无业绩比较基准" in compact
        ):
            return None
        if re.fullmatch(r"[-—–_/\\]+", compact):
            return None
        return text

    @staticmethod
    def _clean_tracking_index(value: str | None) -> str | None:
        """丢弃“该基金无跟踪标的”等明确表示不跟踪指数的披露文本。"""

        text = AKShareDataProvider._clean_profile_text(value)
        if not text:
            return None
        compact = re.sub(r"[\s\u3000]+", "", text)
        if (
            "无跟踪" in compact
            or "不跟踪" in compact
            or "未跟踪" in compact
            or "没有跟踪" in compact
            or re.search(r"(?:无|不|未|没有)(?:跟踪|标的)", compact)
        ):
            return None
        return text

    @staticmethod
    def _resolve_benchmark_index(
        *,
        fund_type: str | None,
        fund_benchmark: str | None,
        tracking_index: str | None,
        fund_name: str | None,
    ) -> tuple[str, str, bool, str]:
        """判断基金是否跟踪指数；无法识别时使用中证500。

        业绩比较基准不等于跟踪指数：混合型基金即使基准含沪深300，也不应
        被当成指数基金。只有基金类型/名称明确为指数型/ETF/联接，或基金
        概况直接披露有效跟踪标的时，才尝试识别跟踪指数。跟踪标的字段优先；
        跟踪标的无法映射时不回退到业绩比较基准，而是显式使用默认中证500。
        """

        fund_type = AKShareDataProvider._clean_profile_text(fund_type)
        fund_benchmark = AKShareDataProvider._clean_profile_text(fund_benchmark)
        fund_name = AKShareDataProvider._clean_profile_text(fund_name)
        tracking_index = AKShareDataProvider._clean_tracking_index(tracking_index)
        default = (
            _DEFAULT_BENCHMARK_INDEX_CODE,
            _DEFAULT_BENCHMARK_INDEX_NAME,
            True,
        )
        if not any((fund_type, fund_benchmark, tracking_index, fund_name)):
            return (
                *default,
                "未指定基金，按规则默认使用中证500",
            )

        if tracking_index:
            matched = AKShareDataProvider._match_index(tracking_index)
            if matched is not None:
                code, name = matched
                return (
                    code,
                    name,
                    False,
                    f"基金概况披露跟踪标的“{tracking_index}”，"
                    f"识别为 {name}（{code}）",
                )
            return (
                *default,
                f"披露跟踪标的“{tracking_index}”但无法映射到内置 A 股指数代码，"
                "按规则默认使用中证500",
            )

        type_text = (fund_type or "").upper()
        name_text = (fund_name or "").upper()
        looks_index = any(
            token in type_text or token in name_text
            for token in ("指数", "ETF", "联接")
        )
        if looks_index:
            for basis_label, basis_text in (
                ("业绩比较基准", fund_benchmark),
                ("基金名称", fund_name),
            ):
                matched = AKShareDataProvider._match_index(basis_text)
                if matched is None:
                    continue
                code, name = matched
                return (
                    code,
                    name,
                    False,
                    f"基金类型/名称显示为指数型或 ETF（{fund_type or fund_name}），"
                    f"由{basis_label}识别为 {name}（{code}）",
                )
            return (
                *default,
                f"基金类型/名称显示为指数型或 ETF（{fund_type or fund_name}），"
                "但跟踪标的、业绩比较基准与基金名称均未能识别跟踪指数，"
                "按规则默认使用中证500",
            )

        details: list[str] = []
        if fund_type:
            details.append(f"基金类型为{fund_type}")
        if fund_benchmark:
            details.append(f"业绩比较基准“{fund_benchmark}”不等同于跟踪标的")
        if not details and fund_name:
            details.append(f"基金名称“{fund_name}”未显示指数型/ETF/联接特征")
        return (
            *default,
            "，".join(details)
            + ("；" if details else "")
            + "未披露有效跟踪指数，按规则默认使用中证500",
        )

    @staticmethod
    def _match_index(text: str | None) -> tuple[str, str] | None:
        if not text:
            return None
        normalized = str(text).strip()
        if not normalized:
            return None
        # 取文本中最早出现的内置指数名称；同一位置优先长名称，
        # 避免“中证1000”被“中证100”、“中证A500”被“中证500”抢先。
        best: tuple[int, int, str] | None = None
        for label in _INDEX_ALIASES:
            position = normalized.find(label)
            if position < 0:
                continue
            candidate = (position, -len(label), label)
            if best is None or candidate[:2] < best[:2]:
                best = candidate
        if best is not None:
            return _INDEX_ALIASES[best[2]]
        code_match = re.search(r"(?<!\d)((?:000|399|899)\d{3})(?!\d)", normalized)
        if code_match:
            code = code_match.group(1)
            name = AKShareDataProvider._index_name_for_code(code) or code
            return code, name
        return None

    def _get_default_universe(self, as_of: date) -> list[str]:
        env_text = os.environ.get("FUND_SHADOW_DEFAULT_UNIVERSE", "").strip()
        if env_text:
            tokens = [
                item.strip()
                for item in re.split(r"[,，\s]+", env_text)
                if item.strip()
            ]
            symbols = [
                item for item in tokens if re.fullmatch(r"\d{6}", item)
            ]
            invalid = [
                item for item in tokens if not re.fullmatch(r"\d{6}", item)
            ]
            if invalid:
                shown = "、".join(invalid[:10]) + (
                    " 等" if len(invalid) > 10 else ""
                )
                self._warnings.append(
                    f"环境变量 FUND_SHADOW_DEFAULT_UNIVERSE 中忽略了 "
                    f"{len(invalid)} 个非 6 位股票代码项：{shown}"
                )
            if symbols:
                selected = list(dict.fromkeys(symbols))
                self._warnings.append(
                    "已使用环境变量 FUND_SHADOW_DEFAULT_UNIVERSE 指定的默认股票池"
                    f"（{len(selected)} 只）。"
                )
                return selected
            self._warnings.append(
                "环境变量 FUND_SHADOW_DEFAULT_UNIVERSE 未包含有效的 6 位股票代码，"
                "已回退到沪深300成分股。"
            )
        limit_text = os.environ.get(
            "FUND_SHADOW_DEFAULT_UNIVERSE_SIZE", str(_DEFAULT_UNIVERSE_LIMIT)
        ).strip()
        try:
            limit = max(1, min(300, int(limit_text)))
        except ValueError:
            limit = _DEFAULT_UNIVERSE_LIMIT
        ak = self._akshare()
        errors: list[str] = []
        for function_name in (
            "index_stock_cons_csindex",
            "index_stock_cons",
            "index_stock_cons_sina",
            "index_stock_cons_weight_csindex",
        ):
            if not hasattr(ak, function_name):
                errors.append(f"当前 AKShare 版本不支持 {function_name}")
                continue
            try:
                records = self._cached(
                    f"default_universe_{function_name}",
                    {
                        "index_code": _DEFAULT_UNIVERSE_INDEX_CODE,
                        "as_of": as_of.isoformat(),
                    },
                    lambda function_name=function_name: self._load_default_universe(
                        function_name, _DEFAULT_UNIVERSE_INDEX_CODE
                    ),
                )
            except Exception as exc:
                errors.append(f"{function_name}: {exc}")
                continue
            symbols = self._symbols_from_constituents(records)
            if symbols:
                selected = symbols[:limit]
                self._warnings.append(
                    f"默认股票池取自当前时点沪深300成分股列表的前 {len(selected)} 只"
                    "（成分股为当前列表而非 as_of 历史时点，存在前视与样本选择偏差）。"
                )
                return selected
            errors.append(f"{function_name} 未返回有效成分股代码")
        raise DataUnavailableError(
            "自然语言请求未提供股票代码，且无法取得默认沪深300成分股："
            + "；".join(errors or ["没有可用的成分股接口"])
            + "。请提供股票代码、参考基金，或设置 FUND_SHADOW_DEFAULT_UNIVERSE。"
        )

    def _load_default_universe(
        self,
        function_name: str,
        index_code: str,
    ) -> list[dict[str, Any]]:
        frame = getattr(self._akshare(), function_name)(symbol=index_code)
        records = self._records(frame)
        if not records:
            raise DataUnavailableError(f"{function_name} 未返回沪深300成分股")
        return records

    @staticmethod
    def _symbols_from_constituents(records: list[dict[str, Any]]) -> list[str]:
        preferred = (
            "成分券代码",
            "成分股代码",
            "品种代码",
            "股票代码",
            "证券代码",
            "code",
            "symbol",
        )
        code_key_exclusions = (
            "指数",
            "行业",
            "交易所",
            "市场",
            "地区",
            "板块",
            "分类",
            "index",
            "industry",
            "exchange",
            "market",
        )
        result: list[str] = []
        for row in records:
            value = None
            for key in preferred:
                if key in row and row[key] is not None:
                    value = row[key]
                    break
            if value is None:
                # 兼容未列出的成分股字段（如新版接口的“品种代码”/symbol 列），
                # 同时排除“指数代码”“行业代码”等非股票代码列。
                for raw_key, raw_value in row.items():
                    key_text = str(raw_key).strip().lower()
                    if raw_value is None:
                        continue
                    if not any(
                        token in key_text for token in ("代码", "code", "symbol")
                    ):
                        continue
                    if any(token in key_text for token in code_key_exclusions):
                        continue
                    value = raw_value
                    break
            if value is None:
                continue
            match = re.search(r"(?<!\d)(\d{6})(?!\d)", str(value))
            if match:
                code = match.group(1)
                if code not in result:
                    result.append(code)
        return result

    @staticmethod
    def _market_index_symbol(code: str) -> str:
        digits = re.sub(r"\D", "", str(code))[-6:].zfill(6)
        if digits.startswith("399"):
            return f"sz{digits}"
        if digits.startswith("899"):
            return f"bj{digits}"
        return f"sh{digits}"

    def _resolve_index_target(
        self,
        index_code: str | None,
        index_name: str | None = None,
    ) -> tuple[str, str]:
        """把指数代码（或名称）解析为六位代码与展示名称。"""

        raw = str(index_code or "").strip()
        name = self._clean_profile_text(index_name)
        code_match = re.search(r"(?<!\d)(\d{6})(?!\d)", raw)
        if code_match:
            code = code_match.group(1)
        else:
            matched = self._match_index(raw) or self._match_index(name)
            if matched is None:
                raise DataUnavailableError(
                    f"无法识别的基准指数代码或名称：{raw or '(空)'}"
                )
            code, canonical_name = matched
            name = name or canonical_name
        canonical = self._index_name_for_code(code)
        if not name or name == code:
            name = canonical or code
        elif canonical:
            matched_name = self._match_index(name)
            if matched_name is not None and matched_name[0] != code:
                name = canonical
        return code, name

    def _get_index_prices(
        self,
        index_code: str,
        index_name: str,
        start: date,
        end: date,
    ) -> list[IndexBar]:
        if start > end:
            raise DataUnavailableError(
                f"指数行情请求窗口无效：start {start.isoformat()} "
                f"晚于 end {end.isoformat()}"
            )
        code, resolved_name = self._resolve_index_target(index_code, index_name)
        records = self._cached(
            "index_daily",
            {
                "index_code": code,
                "start": start.isoformat(),
                "end": end.isoformat(),
            },
            lambda: self._load_index_history(code, start, end),
        )
        bars: list[IndexBar] = []
        for row in records:
            trade_date = self._date(
                row.get("trade_date") or row.get("日期") or row.get("date"),
                "指数交易日期",
            )
            close = self._positive_float(
                row.get("close") or row.get("收盘") or row.get("收盘价"),
                "指数收盘点位",
            )
            if start <= trade_date <= end:
                bars.append(
                    IndexBar(
                        index_code=code,
                        index_name=resolved_name,
                        trade_date=trade_date,
                        close=close,
                        source=self._optional_text(row.get("source"))
                        or _PREFERRED_SOURCE,
                    )
                )
        bars.sort(key=lambda item: item.trade_date)
        self._ensure_unique_dates(bars, lambda item: item.trade_date, f"指数 {code}")
        if not bars:
            raise DataUnavailableError(f"指数 {code} 在请求窗口内没有可用收盘序列")
        return bars

    def _load_index_history(
        self,
        code: str,
        start: date,
        end: date,
    ) -> list[dict[str, Any]]:
        ak = self._akshare()
        errors: list[str] = []
        start_text = start.strftime("%Y%m%d")
        end_text = end.strftime("%Y%m%d")
        prefixed = self._market_index_symbol(code)
        candidates: list[tuple[str, dict[str, Any], str]] = []
        if hasattr(ak, "index_zh_a_hist"):
            candidates.append(
                (
                    "index_zh_a_hist",
                    {
                        "symbol": code,
                        "period": "daily",
                        "start_date": start_text,
                        "end_date": end_text,
                    },
                    "akshare.eastmoney",
                )
            )
        if hasattr(ak, "index_zh_hist_em"):
            candidates.append(
                (
                    "index_zh_hist_em",
                    {
                        "symbol": code,
                        "period": "daily",
                        "start_date": start_text,
                        "end_date": end_text,
                    },
                    "akshare.eastmoney",
                )
            )
        if hasattr(ak, "stock_zh_index_daily_em"):
            candidates.append(
                (
                    "stock_zh_index_daily_em",
                    {"symbol": prefixed},
                    "akshare.eastmoney",
                )
            )
        if hasattr(ak, "index_zh_daily_em"):
            candidates.append(
                (
                    "index_zh_daily_em",
                    {
                        "symbol": prefixed,
                        "start_date": start_text,
                        "end_date": end_text,
                    },
                    "akshare.eastmoney",
                )
            )
        if hasattr(ak, "stock_zh_index_daily"):
            candidates.append(
                (
                    "stock_zh_index_daily",
                    {"symbol": prefixed},
                    "akshare.sina",
                )
            )
        if hasattr(ak, "index_zh_daily_sina"):
            candidates.append(
                (
                    "index_zh_daily_sina",
                    {"symbol": prefixed},
                    "akshare.sina",
                )
            )
        if hasattr(ak, "index_zh_daily_tx"):
            candidates.append(
                (
                    "index_zh_daily_tx",
                    {
                        "symbol": prefixed,
                        "start_date": start_text,
                        "end_date": end_text,
                    },
                    "akshare.tencent",
                )
            )
        if hasattr(ak, "index_hist_csindex"):
            candidates.append(
                (
                    "index_hist_csindex",
                    {
                        "symbol": code,
                        "start_date": start_text,
                        "end_date": end_text,
                    },
                    "akshare.csindex",
                )
            )
        source_cooldown_labels = {
            "akshare.eastmoney": "index_eastmoney",
            "akshare.sina": "index_sina",
            "akshare.tencent": "index_tencent",
            "akshare.csindex": "index_csindex",
        }
        rate_limited_sources: set[str] = set()
        for function_name, kwargs, source in candidates:
            if source in rate_limited_sources:
                errors.append(f"{function_name}: 同源 {source} 已限流，跳过")
                continue
            cooldown_label = source_cooldown_labels.get(
                source, f"index_{source}"
            )
            remaining = self._cooldown_remaining(cooldown_label)
            if remaining > 0:
                errors.append(
                    f"{function_name}: {source} 冷却中（剩余 {remaining:.0f} 秒）"
                )
                continue
            try:
                frame = getattr(ak, function_name)(**kwargs)
                records = self._records(frame)
            except Exception as exc:
                errors.append(f"{function_name}: {exc}")
                if self._is_rate_limit_error(exc):
                    rate_limited_sources.add(source)
                    self._trip_cooldown(cooldown_label, str(exc))
                continue
            normalized: list[dict[str, Any]] = []
            for row in records:
                try:
                    day = self._date(
                        row.get("日期") or row.get("date") or row.get("trade_date"),
                        "指数日期",
                    )
                    close = self._positive_float(
                        row.get("收盘")
                        or row.get("close")
                        or row.get("收盘价")
                        or row.get("最新价"),
                        "指数收盘",
                    )
                except DataUnavailableError:
                    continue
                if start <= day <= end:
                    normalized.append(
                        {
                            "trade_date": day.isoformat(),
                            "close": close,
                            "source": source,
                        }
                    )
            if normalized:
                normalized.sort(key=lambda item: item["trade_date"])
                dates = [item["trade_date"] for item in normalized]
                if len(dates) != len(set(dates)):
                    errors.append(
                        f"{function_name} 返回指定窗口的指数数据存在重复日期"
                    )
                    continue
                if errors or source != _PREFERRED_SOURCE:
                    warning = (
                        f"基准指数 {code} 行情来源为 {source}"
                        f"（{function_name}）"
                    )
                    if errors:
                        warning += "；此前尝试：" + "；".join(errors[:5])
                    warning += "。"
                    logger.warning(warning)
                    self._warnings.append(warning)
                return normalized
            errors.append(f"{function_name} 未返回指定窗口的指数数据")
        raise DataUnavailableError(
            "；".join(errors)
            or (
                "当前 AKShare 版本没有可用的指数行情接口"
                "（已兼容 index_zh_a_hist/index_zh_hist_em/"
                "stock_zh_index_daily_em/index_zh_daily_em/"
                "stock_zh_index_daily/index_zh_daily_sina/"
                "index_zh_daily_tx/index_hist_csindex）"
            )
        )

    def get_monitor_data(
        self,
        version: PortfolioVersion,
        monitor_date: date,
    ) -> tuple[list[PriceBar], list[FundNav]]:
        self._warnings = []
        if monitor_date < version.monitor_start:
            raise ValueError("monitor_date 不能早于 monitor_start")
        start = min(version.as_of, version.monitor_start, monitor_date - timedelta(days=45))
        symbols = sorted(set(version.stock_weights) | set(version.proxy_weights))
        if not symbols and version.cash_weight != 1:
            raise DataUnavailableError("冻结版本没有资产且不是全现金组合")
        target_code = self._extract_fund_code(version)
        prices: list[PriceBar] = []
        for symbol in symbols:
            prices.extend(
                self._get_stock_prices(
                    symbol,
                    start,
                    monitor_date,
                    max_age_hours=self.monitor_cache_hours,
                )
            )
        fund_nav = self._get_fund_nav(
            target_code,
            start,
            monitor_date,
            max_age_hours=self.monitor_cache_hours,
        )
        return prices, fund_nav

    # ------------------------------------------------------------------
    # 通过 ask 补充指定数据（2.0）
    # ------------------------------------------------------------------
    def enrich_snapshot(
        self,
        snapshot: Snapshot,
        requests: list[DataRequest] | list[dict[str, Any]],
    ) -> dict[str, Any]:
        """按量化/风控角色的 DataRequest 补充快照数据。

        支持数据集：benchmark_index、price_history、valuation、fundamentals、
        stock_metadata、extra_symbols、fund_nav。任何缺口都显式返回，
        不以编造或未来数据补齐。
        """

        self._warnings = []
        results: list[dict[str, Any]] = []
        errors: list[str] = []
        for raw_request in requests:
            try:
                request = (
                    raw_request
                    if isinstance(raw_request, DataRequest)
                    else DataRequest.model_validate(raw_request)
                )
            except Exception as exc:
                errors.append(f"DataRequest 校验失败：{exc}")
                continue
            dataset = self._normalize_dataset(request.dataset)
            symbols = list(dict.fromkeys(
                str(item).strip()
                for item in request.symbols
                if str(item).strip()
            ))
            start = request.start_date or (
                snapshot.lookback_window.start
                if snapshot.lookback_window is not None
                else snapshot.fit_window.start
            )
            end = request.end_date or snapshot.as_of
            if end > snapshot.as_of:
                end = snapshot.as_of
                errors.append(
                    f"{request.dataset} 请求的结束日晚于 as_of，已截断到 {end.isoformat()}"
                )
            try:
                supported, observation_count, notes, actual_fields = self._apply_data_request(
                    snapshot,
                    dataset,
                    symbols,
                    request.fields,
                    start,
                    end,
                )
            except Exception as exc:
                supported = False
                observation_count = 0
                notes = f"{type(exc).__name__}: {exc}"
                actual_fields = []
                errors.append(notes)
            result = {
                "request": request.model_dump(mode="json"),
                "dataset": dataset,
                "supported": supported,
                "symbols": symbols,
                "fields": actual_fields or list(request.fields),
                "observation_count": observation_count,
                "notes": notes,
                "required": request.required,
            }
            results.append(result)

        required_failures = [
            item
            for item in results
            if item["required"] and not item["supported"]
        ]
        for item in required_failures:
            message = f"必需数据请求未满足（{item['dataset']}）：{item['notes']}"
            if item["notes"] in errors:
                errors[errors.index(item["notes"])] = message
            else:
                errors.append(message)

        if self._warnings:
            existing = list(snapshot.quality.warnings)
            for warning in self._warnings:
                if warning not in existing:
                    existing.append(warning)
            snapshot.quality.warnings = existing
        validated = Snapshot.model_validate(snapshot.model_dump(mode="json"))
        ok = (
            bool(results)
            and any(item["supported"] for item in results)
            and not required_failures
        )
        summary = (
            f"处理 {len(results)} 个数据请求，成功 "
            f"{sum(1 for item in results if item['supported'])} 个。"
        )
        if required_failures:
            summary += f"必需请求未满足 {len(required_failures)} 个。"
        return {
            "ok": ok,
            "snapshot": validated,
            "results": results,
            "errors": errors,
            "summary": summary,
        }

    @staticmethod
    def _normalize_dataset(dataset: str) -> str:
        key = re.sub(r"[\s\-]+", "_", str(dataset).strip().lower())
        aliases = {
            "index": "benchmark_index",
            "index_price": "benchmark_index",
            "benchmark": "benchmark_index",
            "index_prices": "benchmark_index",
            "price": "price_history",
            "prices": "price_history",
            "kline": "price_history",
            "stock_prices": "price_history",
            "meta": "stock_metadata",
            "metadata": "stock_metadata",
            "stock_info": "stock_metadata",
            "pe_pb": "valuation",
            "valuation_data": "valuation",
            "financials": "fundamentals",
            "financial": "fundamentals",
            "more_symbols": "extra_symbols",
            "additional_symbols": "extra_symbols",
            "nav": "fund_nav",
            "fund_navs": "fund_nav",
            "factor_model": "factor_model",
            "factor_exposures": "factor_model",
        }
        return aliases.get(key, key)

    def _apply_data_request(
        self,
        snapshot: Snapshot,
        dataset: str,
        symbols: list[str],
        fields: list[str],
        start: date,
        end: date,
    ) -> tuple[bool, int, str, list[str]]:
        if start > end:
            raise DataUnavailableError(
                f"请求日期窗口无效：start {start.isoformat()} "
                f"晚于 end {end.isoformat()}"
            )
        if dataset == "benchmark_index":
            requested_code = (
                symbols[0] if symbols else snapshot.benchmark_index_code
            )
            code, name = self._resolve_index_target(
                requested_code or _DEFAULT_BENCHMARK_INDEX_CODE,
                None if symbols else snapshot.benchmark_index_name,
            )
            previous_code = snapshot.benchmark_index_code or None
            previous_reason = self._optional_text(
                snapshot.benchmark_index_reason
            )
            if previous_code is not None and previous_code != code:
                previous_name = (
                    self._optional_text(snapshot.benchmark_index_name)
                    or self._index_name_for_code(previous_code)
                    or previous_code
                )
                return (
                    False,
                    0,
                    f"快照基准指数已确定为 {previous_name}（{previous_code}），"
                    f"ask 请求的 {name}（{code}）与之不同；"
                    "为避免静默改写已解析的指数基准，未替换；"
                    "如需切换基准，请新建快照或显式修改基准判断。",
                    [],
                )
            bars = self._get_index_prices(code, name, start, end)
            if previous_code == code:
                is_default = snapshot.benchmark_index_is_default
            else:
                is_default = (
                    code == _DEFAULT_BENCHMARK_INDEX_CODE and not symbols
                )
            if (
                previous_code == code
                and previous_reason
                and "通过 ask" not in previous_reason
            ):
                reason = f"通过 ask 补充基准指数行情；{previous_reason}"
            elif is_default:
                reason = "通过 ask 补充基准指数行情；按规则使用默认中证500"
            else:
                reason = f"通过 ask 补充基准指数行情：{name}（{code}）"
            snapshot.benchmark_index_code = code
            snapshot.benchmark_index_name = name
            snapshot.benchmark_index_is_default = is_default
            snapshot.benchmark_index_reason = reason
            snapshot.benchmark_index_prices = bars
            sources = sorted({bar.source for bar in bars if bar.source})
            if len(sources) > 1:
                self._warnings.append(
                    f"基准指数 {name} 行情包含多个数据源：{'、'.join(sources)}"
                )
            snapshot.benchmark_index_source = "+".join(sources) or None
            note = f"基准指数 {name}（{code}）补充 {len(bars)} 条收盘记录。"
            if len(symbols) > 1:
                note += (
                    f"仅使用首个指数 {code}，忽略其余 "
                    f"{len(symbols) - 1} 个指数代码。"
                )
            return (
                True,
                len(bars),
                note,
                ["trade_date", "close", "source"],
            )
        if dataset == "price_history":
            if not symbols:
                symbols = list(snapshot.user_universe)
            if not symbols:
                return False, 0, "price_history 请求缺少股票代码。", []
            prices: list[PriceBar] = []
            missing: list[str] = []
            for symbol in symbols:
                try:
                    prices.extend(self._get_stock_prices(symbol, start, end))
                except Exception as exc:
                    missing.append(f"{symbol}: {exc}")
            if not prices:
                return False, 0, "未取得任何股票行情：" + "；".join(missing), []
            self._merge_stock_prices(snapshot, prices)
            return (
                True,
                len(prices),
                f"补充 {len({bar.symbol for bar in prices})} 只股票行情；"
                + (("缺失：" + "；".join(missing)) if missing else "无缺失。"),
                ["trade_date", "close", "adjusted", "source"],
            )
        if dataset == "extra_symbols":
            if not symbols:
                return False, 0, "extra_symbols 请求缺少股票代码。", []
            prices = []
            missing: list[str] = []
            for symbol in symbols:
                try:
                    prices.extend(self._get_stock_prices(symbol, start, end))
                except Exception as exc:
                    missing.append(f"{symbol}: {exc}")
            if not prices:
                return False, 0, "未取得新增股票行情：" + "；".join(missing), []
            new_symbols = [
                symbol
                for symbol in symbols
                if symbol in {bar.symbol for bar in prices}
            ]
            # 行业分类先抓取完成，再统一写入快照；行业接口异常时不会留下
            # 只有行情/股票池被更新的半成品状态。
            industries = self._get_stock_industries(new_symbols, snapshot.as_of)
            self._merge_stock_prices(snapshot, prices)
            snapshot.user_universe = list(
                dict.fromkeys([*snapshot.user_universe, *new_symbols])
            )
            merged_industries = dict(snapshot.stock_industries)
            merged_industries.update(industries)
            snapshot.stock_industries = merged_industries
            industry_count = sum(
                1 for symbol in new_symbols if symbol in industries
            )
            note = (
                f"新增股票 {len(new_symbols)} 只并补充行情；"
                f"行业分类补充 {industry_count}/{len(new_symbols)} 只；"
            )
            note += (
                ("缺失：" + "；".join(missing)) if missing else "无缺失。"
            )
            return (
                True,
                len(prices),
                note,
                ["trade_date", "close", "industry"],
            )
        if dataset == "valuation":
            targets = symbols or list(snapshot.user_universe)
            if not targets:
                return False, 0, "valuation 请求缺少股票代码。", []
            payload: dict[str, dict[str, Any]] = {}
            actual_fields: set[str] = set()
            missing: list[str] = []
            for symbol in targets:
                try:
                    values = self._get_valuation(symbol, end)
                except Exception as exc:
                    missing.append(f"{symbol}: {exc}")
                    continue
                if values is None:
                    missing.append(f"{symbol}: as_of 前无可用估值记录")
                    continue
                payload[symbol] = values
                actual_fields.update(
                    key for key in values if key not in {"available_date", "source"}
                )
            if not payload:
                return (
                    False,
                    0,
                    "未取得 as_of 前估值数据："
                    + "；".join(missing or ["数据源无返回"]),
                    [],
                )
            existing = dict(snapshot.additional_data)
            section = dict(existing.get("valuation") or {})
            section.update(payload)
            existing["valuation"] = section
            snapshot.additional_data = existing
            return (
                True,
                len(payload),
                f"补充 {len(payload)} 只股票估值数据；"
                + (("缺失：" + "；".join(missing)) if missing else "无缺失。"),
                sorted(actual_fields),
            )
        if dataset == "fundamentals":
            targets = symbols or list(snapshot.user_universe)
            if not targets:
                return False, 0, "fundamentals 请求缺少股票代码。", []
            payload = {}
            actual_fields = set()
            missing = []
            for symbol in targets:
                try:
                    values = self._get_fundamentals(symbol, end)
                except Exception as exc:
                    missing.append(f"{symbol}: {exc}")
                    continue
                if values is None:
                    missing.append(f"{symbol}: as_of 前无已披露财务指标")
                    continue
                payload[symbol] = values
                actual_fields.update(
                    key
                    for key in values
                    if key
                    not in {
                        "available_date",
                        "source",
                        "report_date",
                        "unit",
                        "units",
                    }
                )
            if not payload:
                return (
                    False,
                    0,
                    "未取得 as_of 前财务指标："
                    + "；".join(missing or ["数据源无返回"]),
                    [],
                )
            existing = dict(snapshot.additional_data)
            section = dict(existing.get("fundamentals") or {})
            section.update(payload)
            existing["fundamentals"] = section
            snapshot.additional_data = existing
            return (
                True,
                len(payload),
                f"补充 {len(payload)} 只股票财务指标；"
                "百分比指标为百分点口径（0.9 表示 0.9%，16 表示 16%，"
                "unit=percent）；可得日按法定披露截止日保守估计；"
                + (("缺失：" + "；".join(missing)) if missing else "无缺失。"),
                sorted(actual_fields),
            )
        if dataset == "stock_metadata":
            targets = symbols or list(snapshot.user_universe)
            if not targets:
                return False, 0, "stock_metadata 请求缺少股票代码。", []
            payload = {}
            missing = []
            for symbol in targets:
                try:
                    values = self._get_stock_metadata(symbol)
                except Exception as exc:
                    missing.append(f"{symbol}: {exc}")
                    continue
                if values:
                    payload[symbol] = values
                else:
                    missing.append(f"{symbol}: 无可用元数据")
            if not payload:
                return (
                    False,
                    0,
                    "未取得股票元数据：" + "；".join(missing or ["数据源无返回"]),
                    [],
                )
            metadata = dict(snapshot.stock_metadata)
            metadata.update(payload)
            snapshot.stock_metadata = metadata
            filled_industries = {
                symbol: values["industry"]
                for symbol, values in payload.items()
                if values.get("industry")
                and symbol not in snapshot.stock_industries
            }
            if filled_industries:
                merged_industries = dict(snapshot.stock_industries)
                merged_industries.update(filled_industries)
                snapshot.stock_industries = merged_industries
                self._warnings.append(
                    "以下股票的行业分类由 stock_metadata 当前时点元数据回填"
                    "（非 as_of 历史行业口径）："
                    + "、".join(sorted(filled_industries))
                )
            note = f"补充 {len(payload)} 只股票元数据（名称、行业、上市日期等）；"
            if filled_industries:
                note += (
                    f"其中 {len(filled_industries)} 只缺失行业已用当前元数据回填"
                    "（非历史行业口径）；"
                )
            note += (
                ("缺失：" + "；".join(missing)) if missing else "无缺失。"
            )
            return (
                True,
                len(payload),
                note,
                sorted(
                    {
                        key
                        for values in payload.values()
                        for key in values
                        if key != "source"
                    }
                ),
            )
        if dataset == "fund_nav":
            expected_code = (
                snapshot.reference_fund_code or snapshot.target_fund_code
            )
            code = symbols[0] if symbols else expected_code
            if not code:
                return False, 0, "fund_nav 请求缺少基金代码。", []
            if expected_code and code != expected_code:
                return (
                    False,
                    0,
                    f"fund_nav 请求的基金代码 {code} 与快照目标/参考基金 "
                    f"{expected_code} 不一致，未写入快照以免混用净值。",
                    [],
                )
            navs = self._get_fund_nav(code, start, end)
            existing = {
                nav.nav_date: nav for nav in snapshot.fund_nav
            }
            for nav in navs:
                existing[nav.nav_date] = nav
            snapshot.fund_nav = sorted(existing.values(), key=lambda item: item.nav_date)
            note = f"基金 {code} 补充 {len(navs)} 条单位净值。"
            if len(symbols) > 1:
                note += (
                    f"仅使用首个基金代码 {code}，忽略其余 "
                    f"{len(symbols) - 1} 个。"
                )
            return (
                True,
                len(navs),
                note,
                ["nav_date", "unit_nav", "source"],
            )
        return (
            False,
            0,
            f"数据集 {dataset} 当前数据适配器不支持；"
            "支持的数据集：benchmark_index、price_history、valuation、"
            "fundamentals、stock_metadata、extra_symbols、fund_nav。",
            [],
        )

    @staticmethod
    def _index_name_for_code(code: str) -> str | None:
        for name, (alias_code, label) in _INDEX_ALIASES.items():
            if alias_code == code:
                return label
        return None

    def _merge_stock_prices(
        self,
        snapshot: Snapshot,
        prices: list[PriceBar],
    ) -> None:
        merged = {
            (bar.symbol, bar.trade_date): bar
            for bar in snapshot.stock_prices
        }
        for bar in prices:
            if bar.trade_date <= snapshot.as_of:
                merged[(bar.symbol, bar.trade_date)] = bar
        snapshot.stock_prices = sorted(
            merged.values(),
            key=lambda item: (item.symbol, item.trade_date),
        )

    def _get_valuation(self, symbol: str, as_of: date) -> dict[str, Any] | None:
        records = self._cached(
            "stock_valuation",
            {"symbol": symbol, "as_of": as_of.isoformat()},
            lambda: self._load_valuation(symbol),
        )
        eligible: list[tuple[date, dict[str, Any]]] = []
        for row in records:
            try:
                day = self._date(
                    row.get("trade_date")
                    or row.get("数据日期")
                    or row.get("日期")
                    or row.get("date"),
                    f"{symbol} 估值日期",
                )
            except DataUnavailableError:
                continue
            if day <= as_of:
                eligible.append((day, row))
        if not eligible:
            return None
        day, row = max(eligible, key=lambda item: item[0])
        values: dict[str, Any] = {
            "available_date": day.isoformat(),
            "source": "akshare.eastmoney",
        }
        for target, candidates in (
            ("pe_ttm", ("pe_ttm", "pe")),
            ("pe", ("pe",)),
            ("pb", ("pb",)),
            ("ps_ttm", ("ps_ttm", "ps")),
            ("dv_ttm", ("dv_ttm", "dv_ratio")),
            ("total_mv", ("total_mv", "总市值")),
        ):
            for key in candidates:
                value = self._optional_float(row.get(key))
                if value is not None:
                    values[target] = value
                    break
        if len(values) <= 2:
            return None
        return values

    def _load_valuation(self, symbol: str) -> list[dict[str, Any]]:
        ak = self._akshare()
        errors: list[str] = []
        available = False
        if hasattr(ak, "stock_a_indicator_lg"):
            available = True
            try:
                frame = ak.stock_a_indicator_lg(symbol=symbol)
                records = self._records(frame)
                if not records:
                    raise DataUnavailableError(f"股票 {symbol} 没有估值数据")
                return records
            except Exception as exc:
                errors.append(f"stock_a_indicator_lg: {exc}")
        if hasattr(ak, "stock_value_em"):
            # 新版 AKShare 已移除 stock_a_indicator_lg，改用东方财富估值分析
            # 接口；两接口都只取 as_of 前最近一条记录，口径由 _get_valuation 统一。
            available = True
            try:
                frame = ak.stock_value_em(symbol=symbol)
                records = self._records(frame)
                if not records:
                    raise DataUnavailableError(f"股票 {symbol} 没有估值数据")
                normalized = [
                    self._normalize_em_valuation_row(row) for row in records
                ]
                if errors:
                    self._warnings.append(
                        f"股票 {symbol} 估值接口降级到 stock_value_em："
                        + "；".join(errors)
                    )
                return normalized
            except Exception as exc:
                errors.append(f"stock_value_em: {exc}")
        if not available:
            raise DataUnavailableError(
                "当前 AKShare 版本不支持股票估值历史接口"
                "（需要 stock_a_indicator_lg 或 stock_value_em）"
            )
        raise DataUnavailableError(
            f"股票 {symbol} 估值数据获取失败：" + "；".join(errors)
        )

    @staticmethod
    def _normalize_em_valuation_row(row: dict[str, Any]) -> dict[str, Any]:
        mapping = {
            "数据日期": "trade_date",
            "PE(TTM)": "pe_ttm",
            "PE(静)": "pe",
            "市净率": "pb",
            "市销率": "ps_ttm",
            "总市值": "total_mv",
        }
        normalized = dict(row)
        for source_key, target_key in mapping.items():
            if source_key in row and target_key not in normalized:
                normalized[target_key] = row[source_key]
        return normalized

    def _get_fundamentals(self, symbol: str, as_of: date) -> dict[str, Any] | None:
        records = self._cached(
            "stock_fundamentals",
            {"symbol": symbol, "as_of": as_of.isoformat()},
            lambda: self._load_fundamentals(symbol, as_of),
        )
        eligible: list[tuple[date, dict[str, Any]]] = []
        for row in records:
            try:
                report_date = self._date(
                    row.get("日期") or row.get("报告期") or row.get("report_date"),
                    f"{symbol} 财报日期",
                )
            except DataUnavailableError:
                continue
            available = self._statutory_report_available(report_date)
            if available is not None and available <= as_of:
                eligible.append((report_date, row))
        if not eligible:
            return None
        report_date, row = max(eligible, key=lambda item: item[0])
        values: dict[str, Any] = {
            "report_date": report_date.isoformat(),
            "available_date": self._statutory_report_available(report_date).isoformat(),
            "source": "akshare.eastmoney",
        }
        mapping = {
            "roe": ("净资产收益率(%)", "净资产收益率", "加权净资产收益率(%)", "ROE(%)"),
            "net_profit_growth": (
                "净利润同比增长率(%)",
                "净利润增长率(%)",
                "净利润同比增长率",
            ),
            "revenue_growth": (
                "营业收入同比增长率(%)",
                "主营业务收入增长率(%)",
                "营业收入增长率(%)",
            ),
            "debt_ratio": ("资产负债率(%)", "资产负债率"),
        }
        for target, candidates in mapping.items():
            for key in candidates:
                if key in row:
                    value = self._optional_float(row.get(key))
                    if value is not None:
                        values[target] = value
                        break
            if target not in values:
                for key, raw in row.items():
                    if any(candidate.rstrip("(%)") in str(key) for candidate in candidates):
                        value = self._optional_float(raw)
                        if value is not None:
                            values[target] = value
                            break
        if not any(key in values for key in _FINANCIAL_METRIC_UNITS):
            return None
        values["unit"] = "percent"
        values["units"] = dict(_FINANCIAL_METRIC_UNITS)
        return values

    @staticmethod
    def _statutory_report_available(report_date: date) -> date | None:
        month = report_date.month
        if month == 3:
            return date(report_date.year, 4, 30)
        if month == 6:
            return date(report_date.year, 8, 31)
        if month == 9:
            return date(report_date.year, 10, 31)
        if month == 12:
            return date(report_date.year + 1, 4, 30)
        return None

    def _load_fundamentals(
        self,
        symbol: str,
        as_of: date,
    ) -> list[dict[str, Any]]:
        ak = self._akshare()
        if not hasattr(ak, "stock_financial_analysis_indicator"):
            raise DataUnavailableError("当前 AKShare 版本不支持财务指标接口")
        start_year = str(max(2000, as_of.year - 3))
        try:
            frame = ak.stock_financial_analysis_indicator(
                symbol=symbol,
                start_year=start_year,
            )
        except TypeError:
            frame = ak.stock_financial_analysis_indicator(symbol=symbol)
        records = self._records(frame)
        if not records:
            raise DataUnavailableError(f"股票 {symbol} 没有财务指标")
        return records

    def _get_stock_metadata(self, symbol: str) -> dict[str, Any]:
        records = self._cached(
            "stock_metadata",
            {"symbol": symbol},
            lambda: self._load_stock_metadata(symbol),
        )
        values: dict[str, Any] = {}
        for row in records:
            if "item" in row and "value" in row:
                key = self._optional_text(row.get("item"))
                value = row.get("value")
            else:
                key = None
                value = None
            if not key:
                for candidate in ("项目", "指标", "名称"):
                    if candidate in row:
                        key = self._optional_text(row.get(candidate))
                        for value_key in ("值", "数值", "value"):
                            if value_key in row:
                                value = row.get(value_key)
                                break
                        break
            if not key:
                continue
            if key in {"股票简称", "股票名称", "证券简称"}:
                cleaned = self._clean_profile_text(self._optional_text(value))
                if cleaned:
                    values["name"] = cleaned
            elif key in {"行业", "所属行业"}:
                cleaned = self._clean_profile_text(self._optional_text(value))
                if cleaned:
                    values["industry"] = cleaned
            elif key in {"上市时间", "上市日期"}:
                text = self._optional_text(value)
                if text:
                    digits = re.sub(r"\D", "", text)
                    if len(digits) >= 8:
                        values["listing_date"] = (
                            f"{digits[:4]}-{digits[4:6]}-{digits[6:8]}"
                        )
        if not values:
            # 有些版本直接返回一行字段而不是 item/value 长表。
            row = records[0] if records else {}
            for key, value in row.items():
                if key in {"股票简称", "股票名称"}:
                    cleaned = self._clean_profile_text(
                        self._optional_text(value)
                    )
                    if cleaned:
                        values["name"] = cleaned
                elif key in {"行业", "所属行业"}:
                    cleaned = self._clean_profile_text(
                        self._optional_text(value)
                    )
                    if cleaned:
                        values["industry"] = cleaned
        if not values:
            raise DataUnavailableError(f"股票 {symbol} 没有元数据")
        values["source"] = "akshare.eastmoney"
        return values

    def _load_stock_metadata(self, symbol: str) -> list[dict[str, Any]]:
        ak = self._akshare()
        if not hasattr(ak, "stock_individual_info_em"):
            raise DataUnavailableError("当前 AKShare 版本不支持股票基本信息接口")
        frame = ak.stock_individual_info_em(symbol=symbol)
        records = self._records(frame)
        if not records:
            raise DataUnavailableError(f"股票 {symbol} 没有基本信息")
        return records

    def _extract_fund_code(self, version: PortfolioVersion) -> str:
        mapping_path = self.cache_dir / f"snapshot-fund-{version.snapshot_id}.json"
        try:
            mapping = json.loads(mapping_path.read_text(encoding="utf-8"))
            code = mapping["fund_code"]
            if mapping.get("snapshot_id") != version.snapshot_id or not isinstance(code, str) or not code:
                raise ValueError("快照基金映射内容无效")
            return code
        except FileNotFoundError as exc:
            raise DataUnavailableError(
                "当前缓存没有 snapshot_id 对应的真实基金代码；请先由本 Provider 构建快照"
            ) from exc
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            raise DataUnavailableError(f"快照基金代码映射不可用: {exc}") from exc

    # ------------------------------------------------------------------
    # 股票行情
    # ------------------------------------------------------------------
    def _get_stock_prices(
        self,
        symbol: str,
        start: date,
        end: date,
        max_age_hours: float | None = None,
    ) -> list[PriceBar]:
        ttl = self._resolve_ttl(max_age_hours)
        path, envelope = self._load_series_cache(
            "stock_qfq_daily",
            {"symbol": symbol},
            legacy_source=_PREFERRED_SOURCE,
            start=start,
            end=end,
        )
        cached_data = envelope.get("data") if isinstance(envelope, dict) else None
        if not isinstance(cached_data, list):
            cached_data = None
        previous_source = envelope.get("source") if isinstance(envelope, dict) else None
        source = previous_source or _PREFERRED_SOURCE
        records: list[dict[str, Any]] | None = None

        if (
            isinstance(envelope, dict)
            and cached_data is not None
            and self._cache_is_fresh(envelope, ttl)
            and self._envelope_covers(envelope, start, end)
        ):
            sliced = self._slice_records(cached_data, "trade_date", start, end)
            if sliced:
                records = sliced
                self._progress(f"{symbol} 行情缓存命中（{source}）")

        if records is None:
            cached_start = self._optional_date(envelope.get("coverage_start")) if isinstance(envelope, dict) else None
            # 前复权价格会随分红除权整体重算，因此扩展窗口时重取完整区间，
            # 不把新旧两次前复权结果静默拼接。
            fetch_start = min(start, cached_start) if cached_start else start
            try:
                records, source = self._load_stock_prices_with_failover(
                    symbol,
                    fetch_start,
                    end,
                    preferred_source=previous_source,
                )
            except DataUnavailableError as exc:
                if cached_data is not None:
                    warning = (
                        f"股票 {symbol} 行情获取失败，已显式降级到现有过期缓存：{exc}"
                    )
                    logger.warning(warning)
                    self._warnings.append(warning)
                    self._progress(f"{symbol} 行情获取失败，使用过期缓存")
                    records = self._slice_records(cached_data, "trade_date", start, end)
                    source = previous_source or source
                else:
                    raise DataUnavailableError(
                        f"AKShare 行情获取失败，且没有可用缓存：{exc}"
                    ) from exc
            else:
                if previous_source and source != previous_source:
                    warning = (
                        f"股票 {symbol} 行情数据源由 {previous_source} 切换为 {source}（前复权）"
                    )
                    logger.warning(warning)
                    self._warnings.append(warning)
                envelope = {
                    "endpoint": "stock_qfq_daily",
                    "params": {"symbol": symbol},
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "coverage_start": fetch_start.isoformat(),
                    "coverage_end": end.isoformat(),
                    "source": source,
                    "data": records,
                }
                self._atomic_write(path, envelope)
                self._progress(f"{symbol} 行情已获取：{source}（前复权）")

        if not records:
            raise DataUnavailableError(f"{symbol} 在请求窗口内没有可用行情")
        for row in records:
            row.setdefault("source", source)
        try:
            bars = [PriceBar.model_validate(row) for row in records]
        except Exception as exc:
            raise DataUnavailableError(f"{symbol} 行情缓存不符合契约: {exc}") from exc
        self._ensure_unique_dates(bars, lambda item: item.trade_date, f"{symbol} 行情")
        return sorted(bars, key=lambda item: item.trade_date)

    def _load_stock_prices_with_failover(
        self,
        symbol: str,
        start: date,
        end: date,
        preferred_source: str | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        ak = self._akshare()
        errors: list[str] = []
        preferred_endpoint = self._source_to_endpoint(preferred_source)

        if preferred_endpoint == "baostock" and self.enable_baostock:
            rows = self._try_baostock(symbol, start, end, errors)
            if rows is not None:
                return rows, _ENDPOINT_SOURCE["baostock"]

        for endpoint in self._endpoint_order(preferred_endpoint):
            if not self._endpoint_supported(ak, endpoint):
                errors.append(f"{endpoint} 接口在当前 AKShare 版本中不可用")
                continue
            remaining = self._cooldown_remaining(endpoint)
            if remaining > 0:
                errors.append(f"{endpoint} 冷却中（剩余 {remaining:.0f} 秒）")
                continue
            try:
                rows = self._fetch_with_retries(
                    endpoint,
                    lambda endpoint=endpoint: self._fetch_kline_endpoint(
                        endpoint, ak, symbol, start, end
                    ),
                )
            except Exception as exc:
                errors.append(f"{endpoint}: {exc}")
                if self._is_rate_limit_error(exc):
                    self._progress(f"{endpoint} 被限流，已进入冷却并切换下一数据源")
                continue
            self._progress(
                f"{symbol} 行情来源：{_ENDPOINT_SOURCE[endpoint]}（前复权）"
            )
            return rows, _ENDPOINT_SOURCE[endpoint]

        if preferred_endpoint != "baostock" and self.enable_baostock:
            rows = self._try_baostock(symbol, start, end, errors)
            if rows is not None:
                return rows, _ENDPOINT_SOURCE["baostock"]
        elif not self.enable_baostock:
            errors.append("BaoStock 回退未启用")

        raise DataUnavailableError("；".join(errors) or "没有可用的股票行情数据源")

    def _try_baostock(
        self,
        symbol: str,
        start: date,
        end: date,
        errors: list[str],
    ) -> list[dict[str, Any]] | None:
        if not self.enable_baostock:
            return None
        remaining = self._cooldown_remaining("baostock")
        if remaining > 0:
            errors.append(f"baostock 冷却中（剩余 {remaining:.0f} 秒）")
            return None
        try:
            rows = self._fetch_with_retries(
                "baostock",
                lambda: self._fetch_baostock(symbol, start, end),
            )
        except Exception as exc:
            errors.append(f"baostock: {exc}")
            return None
        self._progress(f"{symbol} 行情来源：BaoStock（前复权）")
        return rows

    def _endpoint_order(self, preferred: str | None) -> list[str]:
        order: list[str] = []
        if preferred in self.kline_endpoints:
            order.append(preferred)
        for endpoint in self.kline_endpoints:
            if endpoint not in order:
                order.append(endpoint)
        return order

    @staticmethod
    def _source_to_endpoint(source: str | None) -> str | None:
        if not source:
            return None
        for endpoint, label in _ENDPOINT_SOURCE.items():
            if label == source:
                return endpoint
        return None

    @staticmethod
    def _endpoint_supported(ak: Any, endpoint: str) -> bool:
        return any(hasattr(ak, name) for name in _ENDPOINT_FUNCTIONS[endpoint])

    def _fetch_kline_endpoint(
        self,
        endpoint: str,
        ak: Any,
        symbol: str,
        start: date,
        end: date,
    ) -> list[dict[str, Any]]:
        start_text = start.strftime("%Y%m%d")
        end_text = end.strftime("%Y%m%d")
        market_symbol = self._market_symbol(symbol)
        if endpoint == "eastmoney":
            function = getattr(ak, "stock_zh_a_hist_em", None) or getattr(ak, "stock_zh_a_hist", None)
            frame = function(
                symbol=symbol,
                period="daily",
                start_date=start_text,
                end_date=end_text,
                adjust="qfq",
            )
        elif endpoint == "sina":
            if hasattr(ak, "stock_zh_a_hist_sina"):
                frame = ak.stock_zh_a_hist_sina(
                    symbol=market_symbol,
                    period="daily",
                    start_date=start_text,
                    end_date=end_text,
                    adjust="qfq",
                )
            else:
                frame = ak.stock_zh_a_daily(
                    symbol=market_symbol,
                    start_date=start_text,
                    end_date=end_text,
                    adjust="qfq",
                )
        elif endpoint == "tencent":
            frame = ak.stock_zh_a_hist_tx(
                symbol=market_symbol,
                start_date=start_text,
                end_date=end_text,
                adjust="qfq",
            )
        else:  # pragma: no cover - 构造时已经校验
            raise DataUnavailableError(f"未知的行情端点: {endpoint}")
        return self._normalize_kline_rows(
            self._records(frame),
            endpoint,
            symbol,
            start,
            end,
        )

    def _normalize_kline_rows(
        self,
        records: list[dict[str, Any]],
        endpoint: str,
        symbol: str,
        start: date,
        end: date,
    ) -> list[dict[str, Any]]:
        if not records:
            raise DataUnavailableError(f"{endpoint} 未返回 {symbol} 的行情数据")
        keys = set(records[0])
        date_key = next((key for key in ("日期", "date", "时间", "trade_date") if key in keys), None)
        close_key = next((key for key in ("收盘", "close", "收盘价") if key in keys), None)
        if date_key is None or close_key is None:
            raise DataUnavailableError(
                f"{endpoint} 返回列无法识别，缺少日期或收盘价: {sorted(keys)}"
            )
        source = _ENDPOINT_SOURCE[endpoint]
        normalized: list[dict[str, Any]] = []
        for row in records:
            trade_date = self._date(row.get(date_key), "股票日期")
            close = self._positive_float(row.get(close_key), "股票收盘价")
            if start <= trade_date <= end:
                normalized.append({
                    "symbol": symbol,
                    "trade_date": trade_date.isoformat(),
                    "close": close,
                    "adjusted": True,
                    "source": source,
                })
        if not normalized:
            raise DataUnavailableError(
                f"{endpoint} 未返回 {symbol} 在前复权窗口内的日线"
            )
        return normalized

    def _fetch_baostock(
        self,
        symbol: str,
        start: date,
        end: date,
    ) -> list[dict[str, Any]]:
        bs = self._baostock()
        code = self._baostock_symbol(symbol)
        login = bs.login()
        if getattr(login, "error_code", "0") != "0":
            raise DataUnavailableError(
                f"BaoStock 登录失败: {getattr(login, 'error_msg', '')}"
            )
        try:
            result = bs.query_history_k_data_plus(
                code,
                "date,close",
                start_date=start.isoformat(),
                end_date=end.isoformat(),
                frequency="d",
                adjustflag="2",  # 2 = 前复权
            )
            if getattr(result, "error_code", "0") != "0":
                raise DataUnavailableError(
                    f"BaoStock 查询失败: {getattr(result, 'error_msg', '')}"
                )
            fields = list(getattr(result, "fields", None) or ["date", "close"])
            rows: list[dict[str, Any]] = []
            while result.next():
                values = result.get_row_data()
                rows.append(dict(zip(fields, values)))
            normalized: list[dict[str, Any]] = []
            for row in rows:
                if row.get("close") in (None, ""):
                    continue
                trade_date = self._date(row.get("date"), "股票日期")
                close = self._positive_float(row.get("close"), "股票收盘价")
                if start <= trade_date <= end:
                    normalized.append({
                        "symbol": symbol,
                        "trade_date": trade_date.isoformat(),
                        "close": close,
                        "adjusted": True,
                        "source": _ENDPOINT_SOURCE["baostock"],
                    })
            if not normalized:
                raise DataUnavailableError(f"BaoStock 未返回 {symbol} 的前复权日线")
            return normalized
        finally:
            try:
                bs.logout()
            except Exception:  # pragma: no cover - 退出登录失败不影响已有结果
                logger.debug("BaoStock 登出失败", exc_info=True)

    # ------------------------------------------------------------------
    # 基金净值
    # ------------------------------------------------------------------
    def _get_fund_nav(
        self,
        fund_code: str,
        start: date,
        end: date,
        max_age_hours: float | None = None,
    ) -> list[FundNav]:
        ttl = self._resolve_ttl(max_age_hours)
        path, envelope = self._load_series_cache(
            "fund_unit_nav",
            {"fund_code": fund_code},
            legacy_source=_PREFERRED_SOURCE,
            start=start,
            end=end,
        )
        cached_data = envelope.get("data") if isinstance(envelope, dict) else None
        if not isinstance(cached_data, list):
            cached_data = None
        previous_source = envelope.get("source") if isinstance(envelope, dict) else None
        source = previous_source or _PREFERRED_SOURCE
        records: list[dict[str, Any]] | None = None

        if (
            isinstance(envelope, dict)
            and cached_data is not None
            and self._cache_is_fresh(envelope, ttl)
            and self._envelope_covers(envelope, start, end)
        ):
            sliced = self._slice_records(cached_data, "nav_date", start, end)
            if sliced:
                records = sliced
                self._progress(f"基金 {fund_code} 净值缓存命中")

        if records is None:
            try:
                all_records = self._fetch_with_retries(
                    "fund_unit_nav",
                    lambda: self._load_fund_nav_records(fund_code),
                )
            except Exception as exc:
                if cached_data is not None:
                    warning = (
                        f"基金 {fund_code} 净值获取失败，已显式降级到现有过期缓存：{exc}"
                    )
                    logger.warning(warning)
                    self._warnings.append(warning)
                    records = self._slice_records(cached_data, "nav_date", start, end)
                    source = previous_source or source
                else:
                    raise DataUnavailableError(
                        f"AKShare 基金净值获取失败，且没有可用缓存：{exc}"
                    ) from exc
            else:
                dates = [
                    self._date(row.get("nav_date"), "基金净值日期")
                    for row in all_records
                ]
                envelope = {
                    "endpoint": "fund_unit_nav",
                    "params": {"fund_code": fund_code},
                    "fetched_at": datetime.now(timezone.utc).isoformat(),
                    "coverage_start": min(dates).isoformat(),
                    "coverage_end": max(dates).isoformat(),
                    "source": _PREFERRED_SOURCE,
                    "data": all_records,
                }
                self._atomic_write(path, envelope)
                source = _PREFERRED_SOURCE
                records = [
                    row
                    for row in all_records
                    if start <= self._date(row.get("nav_date"), "基金净值日期") <= end
                ]
                self._progress(f"基金 {fund_code} 净值已获取")

        if not records:
            raise DataUnavailableError(
                f"AKShare 未返回基金 {fund_code} 在请求窗口内的单位净值"
            )
        for row in records:
            row.setdefault("source", source)
        try:
            nav = [FundNav.model_validate(row) for row in records]
        except Exception as exc:
            raise DataUnavailableError(f"基金 {fund_code} 净值缓存不符合契约: {exc}") from exc
        self._ensure_unique_dates(nav, lambda item: item.nav_date, f"基金 {fund_code} 净值")
        return sorted(nav, key=lambda item: item.nav_date)

    def _load_fund_nav_records(self, fund_code: str) -> list[dict[str, Any]]:
        frame = self._akshare().fund_open_fund_info_em(
            symbol=fund_code,
            indicator="单位净值走势",
        )
        normalized: list[dict[str, Any]] = []
        for row in self._records(frame):
            nav_date = self._date(row.get("净值日期"), "基金净值日期")
            unit_nav = self._positive_float(row.get("单位净值"), "基金单位净值")
            normalized.append({
                "nav_date": nav_date.isoformat(),
                "unit_nav": unit_nav,
                "adjusted_nav": None,
                "source": _PREFERRED_SOURCE,
            })
        if not normalized:
            raise DataUnavailableError(f"AKShare 未返回基金 {fund_code} 的单位净值")
        return normalized

    # ------------------------------------------------------------------
    # 披露持仓与公告
    # ------------------------------------------------------------------
    def _get_report_index(
        self,
        fund_code: str,
    ) -> tuple[dict[tuple[date, str], list[tuple[date, str]]], str | None]:
        announcement_records = self._cached(
            "fund_report_announcements",
            {"fund_code": fund_code},
            lambda: self._load_announcements(fund_code),
        )
        reports: dict[tuple[date, str], list[tuple[date, str]]] = {}
        fund_name: str | None = None
        for row in announcement_records:
            fund_name = fund_name or self._optional_text(row.get("基金名称"))
            parsed = self._parse_report_title(str(row.get("公告标题") or ""))
            if parsed is None:
                continue
            report_date, kind = parsed
            availability = self._date(row.get("公告日期"), "基金公告日期")
            report_id = self._optional_text(row.get("报告ID"))
            if not report_id:
                raise DataUnavailableError(f"基金 {fund_code} 定期报告缺少报告ID")
            reports.setdefault((report_date, kind), []).append((availability, report_id))
        for values in reports.values():
            values.sort()
        return reports, fund_name

    def _get_holdings(
        self,
        fund_code: str,
        start_year: int,
        end_year: int,
        as_of: date,
    ) -> tuple[
        list[DisclosedHolding],
        list[DisclosedHolding],
        dict[str, Any] | None,
        dict[str, Any] | None,
        dict[tuple[date, str], list[tuple[date, str]]],
        str | None,
    ]:
        reports, fund_name = self._get_report_index(fund_code)
        raw_by_period: dict[date, list[dict[str, Any]]] = {}
        for year in range(start_year, end_year + 1):
            try:
                raw_records = self._cached(
                    "fund_disclosed_holdings",
                    {"fund_code": fund_code, "year": str(year)},
                    lambda year=year: self._load_raw_holdings(fund_code, year),
                )
            except DataUnavailableError as exc:
                self._warnings.append(
                    f"基金 {fund_code} {year} 年持仓获取失败或为空：{exc}"
                )
                continue
            for row in raw_records:
                period_date, _ = self._parse_holding_period(row.get("季度"))
                raw_by_period.setdefault(period_date, []).append(row)
        for period_date, rows in list(raw_by_period.items()):
            deduped: dict[str, dict[str, Any]] = {}
            for index, row in enumerate(rows):
                symbol = self._optional_text(row.get("股票代码")) or f"__missing_{index}"
                deduped[symbol] = row
            raw_by_period[period_date] = list(deduped.values())

        snapshots: list[dict[str, Any]] = []
        for period_date, rows in raw_by_period.items():
            full_kind: str | None = None
            if (period_date.month, period_date.day) == (6, 30):
                full_kind = "interim"
            elif (period_date.month, period_date.day) == (12, 31):
                full_kind = "annual"
            full_available: list[tuple[date, str]] = []
            if full_kind:
                full_available = [
                    (availability, report_id)
                    for availability, report_id in reports.get((period_date, full_kind), [])
                    if availability <= as_of
                ]
                full_available.sort()
            quarter_available = sorted(
                (availability, report_id)
                for availability, report_id in reports.get((period_date, "quarter"), [])
                if availability <= as_of
            )
            if full_available:
                availability, report_id = full_available[0]
                snapshots.append({
                    "period_date": period_date,
                    "kind": full_kind,
                    "availability_date": availability,
                    "report_id": report_id,
                    "rows": rows,
                    "complete": True,
                })
            if quarter_available:
                availability, report_id = quarter_available[0]
                snapshots.append({
                    "period_date": period_date,
                    "kind": "quarter",
                    "availability_date": availability,
                    "report_id": report_id,
                    "rows": rows,
                    "complete": False,
                })
        if not snapshots:
            raise DataUnavailableError(
                f"基金 {fund_code} 在 as_of={as_of} 前没有可核验的披露持仓"
            )

        def snapshot_key(snapshot: dict[str, Any]) -> tuple[date, date, str]:
            return (
                snapshot["period_date"],
                snapshot["availability_date"],
                snapshot["report_id"],
            )

        complete_snapshots = [item for item in snapshots if item["complete"]]
        complete_snapshot = (
            max(complete_snapshots, key=snapshot_key)
            if complete_snapshots
            else None
        )
        quarter_snapshots = [item for item in snapshots if item["kind"] == "quarter"]
        quarterly_snapshot = (
            max(quarter_snapshots, key=snapshot_key)
            if quarter_snapshots
            else max(snapshots, key=snapshot_key)
        )
        latest_snapshot = max(
            snapshots,
            key=lambda item: (
                item["period_date"],
                item["complete"],
                item["availability_date"],
                item["report_id"],
            ),
        )

        if complete_snapshot is not None:
            holdings = self._holdings_from_snapshot(
                fund_code, complete_snapshot, top_n=None
            )
        else:
            holdings = self._holdings_from_snapshot(
                fund_code, latest_snapshot, top_n=10
            )
            self._warnings.append(
                f"基金 {fund_code} 在 as_of={as_of} 前没有可得的中报/年报完整持仓，"
                "已退回最近一期披露持仓；锚定组合的完整性受限"
            )
        latest_quarterly = self._holdings_from_snapshot(
            fund_code, quarterly_snapshot, top_n=10
        )
        complete_meta = (
            {
                "kind": complete_snapshot["kind"],
                "availability_date": complete_snapshot["availability_date"],
                "report_id": complete_snapshot["report_id"],
                "period_date": complete_snapshot["period_date"],
            }
            if complete_snapshot is not None
            else None
        )
        quarterly_meta = {
            "kind": quarterly_snapshot["kind"],
            "availability_date": quarterly_snapshot["availability_date"],
            "report_id": quarterly_snapshot["report_id"],
            "period_date": quarterly_snapshot["period_date"],
        }
        return (
            holdings,
            latest_quarterly,
            complete_meta,
            quarterly_meta,
            reports,
            fund_name,
        )

    def _holdings_from_snapshot(
        self,
        fund_code: str,
        snapshot: dict[str, Any],
        top_n: int | None,
    ) -> list[DisclosedHolding]:
        rows = snapshot["rows"]
        if top_n is not None:
            rows = sorted(
                rows,
                key=self._snapshot_row_weight,
                reverse=True,
            )[:top_n]
        holdings: list[DisclosedHolding] = []
        for row in rows:
            weight = (
                self._nonnegative_float(row.get("占净值比例"), "持仓占净值比例")
                / 100.0
            )
            if weight > 1:
                raise DataUnavailableError(
                    f"基金 {fund_code} 持仓占净值比例超过 100%"
                )
            symbol = self._optional_text(row.get("股票代码"))
            if not symbol:
                raise DataUnavailableError(f"基金 {fund_code} 披露持仓缺少股票代码")
            holdings.append(
                DisclosedHolding(
                    symbol=symbol,
                    name=self._optional_text(row.get("股票名称")),
                    weight=weight,
                    report_date=snapshot["period_date"],
                    availability_date=snapshot["availability_date"],
                    report_id=snapshot["report_id"],
                )
            )
        identities = {(item.report_id, item.symbol) for item in holdings}
        if len(identities) != len(holdings):
            raise DataUnavailableError(f"基金 {fund_code} 披露持仓存在重复记录")
        return sorted(holdings, key=lambda item: item.symbol)

    def _snapshot_row_weight(self, row: dict[str, Any]) -> float:
        try:
            return self._nonnegative_float(row.get("占净值比例"), "持仓占净值比例")
        except DataUnavailableError:
            return 0.0

    def _load_announcements(self, fund_code: str) -> list[dict[str, Any]]:
        frame = self._akshare().fund_announcement_report_em(symbol=fund_code)
        records = self._records(frame)
        if not records:
            raise DataUnavailableError(f"AKShare 未返回基金 {fund_code} 的定期报告公告")
        return records

    def _load_raw_holdings(self, fund_code: str, year: int) -> list[dict[str, Any]]:
        frame = self._akshare().fund_portfolio_hold_em(symbol=fund_code, date=str(year))
        records = self._records(frame)
        if not records:
            raise DataUnavailableError(f"AKShare 未返回基金 {fund_code} {year} 年披露重仓")
        return records

    # ------------------------------------------------------------------
    # 基金画像、行业配置、债券、资产配置与股票行业
    # ------------------------------------------------------------------
    def _get_fund_profile(self, fund_code: str) -> dict[str, Any]:
        profile: dict[str, Any] = {}
        ak = self._akshare()
        if hasattr(ak, "fund_overview_em"):
            try:
                records = self._cached(
                    "fund_overview",
                    {"fund_code": fund_code},
                    lambda: self._load_fund_overview(fund_code),
                )
                if records:
                    row = records[0]
                    profile["fund_name"] = (
                        self._optional_text(row.get("基金简称"))
                        or self._optional_text(row.get("基金全称"))
                    )
                    profile["fund_type"] = self._optional_text(row.get("基金类型"))
                    profile["fund_benchmark"] = self._clean_profile_text(
                        self._optional_text(row.get("业绩比较基准"))
                    )
                    profile["fund_manager"] = self._optional_text(
                        row.get("基金经理人")
                    )
                    profile["fund_company"] = self._optional_text(
                        row.get("基金管理人")
                    )
                    profile["fund_scale"] = self._optional_text(
                        row.get("资产规模")
                    )
                    profile["tracking_index"] = self._clean_tracking_index(
                        self._optional_text(
                            row.get("跟踪标的") or row.get("跟踪指数")
                        )
                    )
            except Exception as exc:
                self._warnings.append(
                    f"基金 {fund_code} 基本概况获取失败，基准信息可能不完整：{exc}"
                )
        if hasattr(ak, "fund_individual_basic_info_xq"):
            try:
                records = self._cached(
                    "fund_basic_info_xq",
                    {"fund_code": fund_code},
                    lambda: self._load_fund_basic_info_xq(fund_code),
                )
                items = {
                    str(row.get("item") or "").strip(): row.get("value")
                    for row in records
                    if row.get("item") is not None
                }
                profile["fund_name"] = profile.get("fund_name") or (
                    self._optional_text(items.get("基金简称"))
                    or self._optional_text(items.get("基金全称"))
                )
                profile["fund_type"] = profile.get("fund_type") or self._optional_text(
                    items.get("基金类型")
                )
                profile["fund_benchmark"] = profile.get("fund_benchmark") or (
                    self._clean_profile_text(
                        self._optional_text(items.get("业绩比较基准"))
                    )
                )
                profile["investment_strategy"] = self._optional_text(
                    items.get("投资策略")
                )
                profile["investment_objective"] = self._optional_text(
                    items.get("投资目标")
                )
                profile["tracking_index"] = (
                    profile.get("tracking_index")
                    or self._clean_tracking_index(
                        self._optional_text(items.get("跟踪标的"))
                    )
                    or self._clean_tracking_index(
                        self._optional_text(items.get("跟踪指数"))
                    )
                )
            except Exception as exc:
                self._warnings.append(
                    f"基金 {fund_code} 投资策略获取失败：{exc}"
                )
        cleaned_benchmark = self._clean_profile_text(
            profile.get("fund_benchmark")
        )
        if cleaned_benchmark:
            profile["fund_benchmark"] = cleaned_benchmark
        else:
            profile.pop("fund_benchmark", None)
        cleaned_tracking = self._clean_tracking_index(
            profile.get("tracking_index")
        )
        if cleaned_tracking:
            profile["tracking_index"] = cleaned_tracking
        else:
            profile.pop("tracking_index", None)
        if not profile.get("fund_benchmark"):
            self._warnings.append(f"基金 {fund_code} 未获取到业绩比较基准")
        if not profile.get("investment_strategy"):
            self._warnings.append(f"基金 {fund_code} 未获取到投资策略")
        return profile

    def _load_fund_overview(self, fund_code: str) -> list[dict[str, Any]]:
        frame = self._akshare().fund_overview_em(symbol=fund_code)
        records = self._records(frame)
        if not records:
            raise DataUnavailableError(f"AKShare 未返回基金 {fund_code} 的基本概况")
        return records

    def _load_fund_basic_info_xq(self, fund_code: str) -> list[dict[str, Any]]:
        frame = self._akshare().fund_individual_basic_info_xq(symbol=fund_code)
        records = self._records(frame)
        if not records:
            raise DataUnavailableError(f"AKShare 未返回基金 {fund_code} 的雪球基本信息")
        return records

    def _get_industry_allocation(
        self,
        fund_code: str,
        as_of: date,
        reports: dict[tuple[date, str], list[tuple[date, str]]],
    ) -> list[IndustryAllocation]:
        ak = self._akshare()
        if not hasattr(ak, "fund_portfolio_industry_allocation_em"):
            self._warnings.append("当前 AKShare 版本不支持基金行业配置接口")
            return []
        by_period: dict[date, list[dict[str, Any]]] = {}
        for year in sorted({as_of.year - 1, as_of.year}):
            try:
                records = self._cached(
                    "fund_industry_allocation",
                    {"fund_code": fund_code, "year": str(year)},
                    lambda year=year: self._load_industry_allocation(fund_code, year),
                )
            except Exception as exc:
                self._warnings.append(
                    f"基金 {fund_code} {year} 年行业配置获取失败：{exc}"
                )
                continue
            for row in records:
                try:
                    period_date = self._date(row.get("截止时间"), "行业配置截止日期")
                    weight = (
                        self._nonnegative_float(
                            row.get("占净值比例"), "行业配置占净值比例"
                        )
                        / 100.0
                    )
                except DataUnavailableError:
                    continue
                if weight > 1:
                    continue
                industry = self._optional_text(row.get("行业类别"))
                if not industry:
                    continue
                by_period.setdefault(period_date, []).append({
                    "industry": industry,
                    "weight": weight,
                    "market_value": self._optional_float(row.get("市值")),
                })
        if not by_period:
            self._warnings.append(f"基金 {fund_code} 未获取到行业配置数据")
            return []
        candidates: list[tuple[date, date, list[IndustryAllocation]]] = []
        for period_date, rows in by_period.items():
            available = sorted(
                (availability, report_id)
                for kind in ("quarter", "interim", "annual")
                for availability, report_id in reports.get((period_date, kind), [])
                if availability <= as_of
            )
            if not available:
                continue
            availability, _ = available[0]
            merged: dict[str, dict[str, Any]] = {}
            for row in rows:
                item = merged.setdefault(
                    row["industry"],
                    {"weight": 0.0, "market_value": 0.0},
                )
                item["weight"] += row["weight"]
                if row["market_value"] is not None:
                    item["market_value"] += row["market_value"]
            allocations = [
                IndustryAllocation(
                    industry=industry,
                    weight=min(1.0, float(item["weight"])),
                    market_value=(
                        float(item["market_value"])
                        if item["market_value"] is not None
                        else None
                    ),
                    report_date=period_date,
                    availability_date=availability,
                    source=_PREFERRED_SOURCE,
                )
                for industry, item in merged.items()
            ]
            if allocations:
                candidates.append((period_date, availability, allocations))
        if not candidates:
            self._warnings.append(f"基金 {fund_code} 行业配置缺少 as_of 前可得日")
            return []
        _, _, selected = max(candidates, key=lambda item: (item[0], item[1]))
        return sorted(selected, key=lambda item: (-item.weight, item.industry))

    def _load_industry_allocation(
        self,
        fund_code: str,
        year: int,
    ) -> list[dict[str, Any]]:
        frame = self._akshare().fund_portfolio_industry_allocation_em(
            symbol=fund_code,
            date=str(year),
        )
        records = self._records(frame)
        if not records:
            raise DataUnavailableError(f"AKShare 未返回基金 {fund_code} {year} 年行业配置")
        return records

    def _get_bond_holdings(
        self,
        fund_code: str,
        as_of: date,
        reports: dict[tuple[date, str], list[tuple[date, str]]],
    ) -> list[BondHolding]:
        ak = self._akshare()
        if not hasattr(ak, "fund_portfolio_bond_hold_em"):
            self._warnings.append("当前 AKShare 版本不支持基金债券持仓接口")
            return []
        raw_by_period: dict[date, list[dict[str, Any]]] = {}
        failures: list[str] = []
        for year in sorted({as_of.year - 1, as_of.year}):
            try:
                records = self._cached(
                    "fund_bond_holdings",
                    {"fund_code": fund_code, "year": str(year)},
                    lambda year=year: self._load_bond_holdings(fund_code, year),
                )
            except Exception as exc:
                failures.append(f"{year}: {exc}")
                continue
            for row in records:
                try:
                    period_date, _ = self._parse_holding_period(row.get("季度"))
                except DataUnavailableError:
                    continue
                raw_by_period.setdefault(period_date, []).append(row)
        if failures:
            self._warnings.append(
                f"基金 {fund_code} 债券持仓接口未返回可用数据: "
                + "；".join(failures)
            )
        if not raw_by_period:
            return []
        candidates: list[tuple[date, date, list[BondHolding]]] = []
        for period_date, rows in raw_by_period.items():
            available = sorted(
                (availability, report_id)
                for kind in ("quarter", "interim", "annual")
                for availability, report_id in reports.get((period_date, kind), [])
                if availability <= as_of
            )
            if not available:
                continue
            availability, _ = available[0]
            items: list[BondHolding] = []
            for row in rows:
                bond_code = self._optional_text(row.get("债券代码"))
                bond_name = self._optional_text(row.get("债券名称"))
                if not bond_code and not bond_name:
                    continue
                try:
                    weight = (
                        self._nonnegative_float(
                            row.get("占净值比例"), "债券持仓占净值比例"
                        )
                        / 100.0
                    )
                except DataUnavailableError:
                    continue
                if weight > 1:
                    continue
                items.append(
                    BondHolding(
                        bond_code=bond_code,
                        bond_name=bond_name,
                        weight=weight,
                        market_value=self._optional_float(row.get("持仓市值")),
                        report_date=period_date,
                        availability_date=availability,
                        source=_PREFERRED_SOURCE,
                    )
                )
            if items:
                candidates.append((period_date, availability, items))
        if not candidates:
            return []
        _, _, selected = max(candidates, key=lambda item: (item[0], item[1]))
        return sorted(selected, key=lambda item: -item.weight)

    def _load_bond_holdings(self, fund_code: str, year: int) -> list[dict[str, Any]]:
        frame = self._akshare().fund_portfolio_bond_hold_em(
            symbol=fund_code,
            date=str(year),
        )
        records = self._records(frame)
        if not records:
            raise DataUnavailableError(f"AKShare 未返回基金 {fund_code} {year} 年债券持仓")
        return records

    def _get_asset_allocation(
        self,
        fund_code: str,
        as_of: date,
        reports: dict[tuple[date, str], list[tuple[date, str]]],
        reference_meta: dict[str, Any] | None,
    ) -> list[AssetAllocation]:
        ak = self._akshare()
        if not hasattr(ak, "fund_individual_detail_hold_xq"):
            return []
        periods: list[tuple[date, date]] = []
        for (period_date, _kind), matches in reports.items():
            available = [
                availability
                for availability, _report_id in matches
                if availability <= as_of
            ]
            if available:
                periods.append((period_date, min(available)))
        if reference_meta is not None and reference_meta.get("period_date"):
            reference_period = reference_meta["period_date"]
            reference_availability = reference_meta.get("availability_date")
            if isinstance(reference_period, date) and reference_availability is not None:
                periods.append((reference_period, reference_availability))
        if not periods:
            return []
        period_date, availability = max(periods, key=lambda item: (item[0], item[1]))
        try:
            records = self._cached(
                "fund_asset_allocation",
                {
                    "fund_code": fund_code,
                    "date": period_date.isoformat(),
                },
                lambda: self._load_asset_allocation(fund_code, period_date),
            )
        except Exception as exc:
            self._warnings.append(f"基金 {fund_code} 资产配置获取失败：{exc}")
            return []
        result: list[AssetAllocation] = []
        for row in records:
            asset_type = self._optional_text(row.get("资产类型"))
            if not asset_type:
                continue
            try:
                raw_weight = row.get("仓位占比")
                if raw_weight is None:
                    raw_weight = row.get("占净值比例")
                weight = (
                    self._nonnegative_float(raw_weight, "资产配置占比") / 100.0
                )
            except DataUnavailableError:
                continue
            if weight > 1:
                continue
            result.append(
                AssetAllocation(
                    asset_type=asset_type,
                    weight=weight,
                    report_date=period_date,
                    availability_date=availability,
                    source="akshare.xueqiu",
                )
            )
        return result

    def _load_asset_allocation(
        self,
        fund_code: str,
        period_date: date,
    ) -> list[dict[str, Any]]:
        frame = self._akshare().fund_individual_detail_hold_xq(
            symbol=fund_code,
            date=period_date.strftime("%Y%m%d"),
        )
        records = self._records(frame)
        if not records:
            raise DataUnavailableError(
                f"AKShare 未返回基金 {fund_code} {period_date} 的资产配置"
            )
        return records

    def _get_stock_industries(
        self,
        symbols: list[str],
        as_of: date,
    ) -> dict[str, str]:
        ak = self._akshare()
        if not hasattr(ak, "stock_industry_change_cninfo"):
            self._warnings.append("当前 AKShare 版本不支持股票行业分类接口")
            return {}
        result: dict[str, str] = {}
        failures: list[str] = []
        unresolved: list[str] = []
        for symbol in symbols:
            try:
                records = self._cached(
                    "stock_industry_history",
                    {"symbol": symbol},
                    lambda symbol=symbol: self._load_stock_industry_history(symbol),
                    max_age_hours=max(self.cache_hours, 168.0),
                )
            except Exception as exc:
                failures.append(symbol)
                continue
            rows: list[tuple[date, dict[str, Any]]] = []
            for row in records:
                try:
                    change_date = self._date(row.get("变更日期"), "行业变更日期")
                except DataUnavailableError:
                    continue
                if change_date <= as_of:
                    rows.append((change_date, row))
            if not rows:
                unresolved.append(symbol)
                continue
            broad = [
                item
                for item in rows
                if self._optional_text(item[1].get("行业门类"))
            ]
            pool = broad or rows
            _, row = max(pool, key=lambda item: item[0])
            industry = (
                self._clean_profile_text(
                    self._optional_text(row.get("行业门类"))
                )
                or self._clean_profile_text(
                    self._optional_text(row.get("行业大类"))
                )
                or self._clean_profile_text(
                    self._optional_text(row.get("行业中类"))
                )
            )
            if industry:
                result[symbol] = industry
            else:
                unresolved.append(symbol)
        warning_parts: list[str] = []
        if failures:
            warning_parts.append(
                f"{len(failures)} 只股票的行业分类获取失败: "
                + ",".join(failures[:10])
                + ("..." if len(failures) > 10 else "")
            )
        if unresolved:
            warning_parts.append(
                f"{len(unresolved)} 只股票无 as_of 前行业分类: "
                + ",".join(unresolved[:10])
                + ("..." if len(unresolved) > 10 else "")
            )
        if warning_parts:
            self._warnings.append("；".join(warning_parts))
        return result

    def _load_stock_industry_history(self, symbol: str) -> list[dict[str, Any]]:
        frame = self._akshare().stock_industry_change_cninfo(
            symbol=symbol,
            start_date="19900101",
            end_date=date.today().strftime("%Y%m%d"),
        )
        records = self._records(frame)
        if not records:
            raise DataUnavailableError(f"AKShare 未返回股票 {symbol} 的行业分类")
        return records

    # ------------------------------------------------------------------
    # 缓存与网络调用
    # ------------------------------------------------------------------
    def _cached(
        self,
        endpoint: str,
        params: dict[str, Any],
        loader: Callable[[], list[dict[str, Any]]],
        max_age_hours: float | None = None,
    ) -> list[dict[str, Any]]:
        ttl = self._resolve_ttl(max_age_hours)
        path = self._cache_path(endpoint, params)
        envelope = self._read_envelope(path)
        stale: list[dict[str, Any]] | None = None
        if isinstance(envelope, dict):
            data = envelope.get("data")
            if isinstance(data, list):
                if self._cache_is_fresh(envelope, ttl):
                    return data
                stale = data
        remaining = self._cooldown_remaining(endpoint)
        if remaining > 0:
            error = DataUnavailableError(
                f"AKShare {endpoint} 冷却中（剩余 {remaining:.0f} 秒）"
            )
            if stale is not None:
                warning = (
                    f"AKShare {endpoint} 获取失败，已显式降级到现有过期缓存 {path.name}: "
                    f"{error}"
                )
                logger.warning(warning)
                self._warnings.append(warning)
                return stale
            raise DataUnavailableError(
                f"AKShare {endpoint} 获取失败，且没有可用缓存: {error}"
            ) from error
        try:
            data = self._fetch_with_retries(endpoint, loader)
        except Exception as exc:
            if stale is not None:
                warning = (
                    f"AKShare {endpoint} 获取失败，已显式降级到现有过期缓存 {path.name}: "
                    f"{exc}"
                )
                logger.warning(warning)
                self._warnings.append(warning)
                return stale
            raise DataUnavailableError(
                f"AKShare {endpoint} 获取失败，且没有可用缓存: {exc}"
            ) from exc
        envelope = {
            "endpoint": endpoint,
            "params": params,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "data": data,
        }
        self._atomic_write(path, envelope)
        return data

    def _fetch_with_retries(
        self,
        label: str,
        loader: Callable[[], Any],
    ) -> Any:
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                self._before_network_call()
                return loader()
            except Exception as exc:
                last_error = exc
                if self._is_rate_limit_error(exc):
                    self._trip_cooldown(label, str(exc))
                    raise
                if attempt < 2:
                    self._sleep(0.2 * (2**attempt))
        assert last_error is not None
        raise last_error

    def _before_network_call(self) -> None:
        self._wait_for_request_slot()
        self._limiter.acquire()

    def _wait_for_request_slot(self) -> None:
        now = self._clock()
        if self._last_request_started_at is not None:
            remaining = self.request_interval_seconds - (
                now - self._last_request_started_at
            )
            if remaining > 0:
                self._sleep(remaining)
        self._last_request_started_at = self._clock()

    def _cooldown_remaining(self, label: str) -> float:
        return max(0.0, self._cooldown_until.get(label, 0.0) - self._clock())

    def _trip_cooldown(self, label: str, reason: str) -> None:
        if self.endpoint_cooldown_seconds <= 0:
            return
        self._cooldown_until[label] = self._clock() + self.endpoint_cooldown_seconds
        logger.warning(
            "数据源 %s 明确限流，冷却 %.0f 秒: %s",
            label,
            self.endpoint_cooldown_seconds,
            reason,
        )
        self._progress(
            f"{label} 明确限流，进入 {self.endpoint_cooldown_seconds:.0f} 秒冷却期"
        )

    @staticmethod
    def _is_rate_limit_error(exc: BaseException) -> bool:
        class_names = {cls.__name__.lower() for cls in type(exc).__mro__}
        if any("ratelimit" in name or "toomanyrequests" in name for name in class_names):
            return True
        if getattr(exc, "status_code", None) == 429:
            return True
        text = str(exc).lower()
        tokens = (
            "too many requests",
            "rate limit",
            "ratelimit",
            "429",
            "限流",
            "访问频繁",
            "请求过于频繁",
            "频繁",
        )
        return any(token in text for token in tokens)

    def _resolve_ttl(self, max_age_hours: float | None) -> float:
        ttl = self.cache_hours if max_age_hours is None else float(max_age_hours)
        if ttl < 0:
            raise ValueError("缓存有效期不能为负数")
        return ttl

    def _cache_path(self, endpoint: str, params: dict[str, Any]) -> Path:
        identity = json.dumps(
            {"endpoint": endpoint, "params": params},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{endpoint}-{digest}.json"

    def _read_envelope(self, path: Path) -> dict[str, Any] | None:
        if not path.exists():
            return None
        try:
            envelope = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("AKShare 缓存 %s 无法读取: %s", path.name, exc)
            return None
        if not isinstance(envelope, dict):
            logger.warning("AKShare 缓存 %s 结构无效", path.name)
            return None
        return envelope

    def _load_series_cache(
        self,
        endpoint: str,
        params: dict[str, Any],
        legacy_source: str,
        start: date | None = None,
        end: date | None = None,
    ) -> tuple[Path, dict[str, Any] | None]:
        path = self._cache_path(endpoint, params)
        envelope = self._read_envelope(path)
        if envelope is not None:
            return path, envelope
        legacy = self._find_legacy_envelope(endpoint, params, path, start, end)
        if legacy is not None:
            converted = self._convert_legacy_envelope(
                endpoint, params, legacy, legacy_source
            )
            try:
                self._atomic_write(path, converted)
            except OSError:  # pragma: no cover - 迁移失败不阻断读取
                logger.debug("旧缓存迁移写入失败", exc_info=True)
            return path, converted
        return path, None

    def _find_legacy_envelope(
        self,
        endpoint: str,
        params: dict[str, Any],
        current_path: Path,
        start: date | None = None,
        end: date | None = None,
    ) -> dict[str, Any] | None:
        index = self._legacy_index.get(endpoint)
        if index is None:
            index = []
            for candidate in self.cache_dir.glob(f"{endpoint}-*.json"):
                if candidate == current_path:
                    continue
                envelope = self._read_envelope(candidate)
                if not isinstance(envelope, dict):
                    continue
                candidate_params = envelope.get("params")
                if not isinstance(candidate_params, dict):
                    continue
                # 旧格式总是按完整窗口落盘；新格式不再包含 start/end。
                if "start" not in candidate_params or "end" not in candidate_params:
                    continue
                if not isinstance(envelope.get("data"), list):
                    continue
                index.append(envelope)
            self._legacy_index[endpoint] = index
        candidates = [
            envelope
            for envelope in index
            if all(
                (envelope.get("params") or {}).get(key) == value
                for key, value in params.items()
            )
        ]
        if not candidates:
            return None

        def covers(envelope: dict[str, Any]) -> bool:
            if start is None or end is None:
                return True
            try:
                legacy_params = envelope.get("params") or {}
                coverage_start = date.fromisoformat(str(legacy_params["start"])[:10])
                coverage_end = date.fromisoformat(str(legacy_params["end"])[:10])
            except Exception:
                return False
            return coverage_start <= start and coverage_end >= end

        covering = [envelope for envelope in candidates if covers(envelope)]
        pool = covering or candidates
        return max(pool, key=lambda item: str(item.get("fetched_at") or ""))

    def _convert_legacy_envelope(
        self,
        endpoint: str,
        params: dict[str, Any],
        legacy: dict[str, Any],
        legacy_source: str,
    ) -> dict[str, Any]:
        legacy_params = legacy.get("params") or {}
        return {
            "endpoint": endpoint,
            "params": params,
            "fetched_at": legacy.get("fetched_at"),
            "coverage_start": legacy_params.get("start"),
            "coverage_end": legacy_params.get("end"),
            "source": legacy.get("source") or legacy_source,
            "data": legacy.get("data", []),
        }

    @staticmethod
    def _cache_is_fresh(envelope: dict[str, Any], ttl_hours: float) -> bool:
        try:
            fetched_at = datetime.fromisoformat(str(envelope["fetched_at"]))
            if fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=timezone.utc)
            age = datetime.now(timezone.utc) - fetched_at
            return timedelta(0) <= age <= timedelta(hours=ttl_hours)
        except Exception:
            return False

    @staticmethod
    def _envelope_covers(envelope: dict[str, Any], start: date, end: date) -> bool:
        try:
            coverage_start = date.fromisoformat(str(envelope["coverage_start"])[:10])
            coverage_end = date.fromisoformat(str(envelope["coverage_end"])[:10])
        except Exception:
            return False
        return coverage_start <= start and coverage_end >= end

    @staticmethod
    def _slice_records(
        records: list[dict[str, Any]],
        date_field: str,
        start: date,
        end: date,
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for row in records:
            try:
                item_date = date.fromisoformat(str(row.get(date_field))[:10])
            except ValueError:
                continue
            if start <= item_date <= end:
                result.append(dict(row))
        return result

    @staticmethod
    def _optional_date(value: Any) -> date | None:
        if value in (None, ""):
            return None
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None

    def _progress(self, message: str) -> None:
        logger.info(message)
        if self._progress_callback is not None:
            self._progress_callback(message)

    # ------------------------------------------------------------------
    # 来源记录与快照状态
    # ------------------------------------------------------------------
    @staticmethod
    def _provenance(
        prices: list[PriceBar],
        fund_nav: list[FundNav],
    ) -> tuple[str, list[str]]:
        price_counts = Counter(bar.source or "unknown" for bar in prices)
        nav_counts = Counter(nav.source or "unknown" for nav in fund_nav)
        parts: list[str] = []
        if price_counts:
            parts.append(
                "股票前复权行情："
                + "、".join(
                    f"{source}×{count}"
                    for source, count in sorted(price_counts.items())
                )
            )
        if nav_counts:
            parts.append(
                "基金单位净值："
                + "、".join(
                    f"{source}×{count}"
                    for source, count in sorted(nav_counts.items())
                )
            )
        parts.append("复权口径：全部为前复权（除权因子由数据源提供）")
        fallback_sources = sorted(
            {
                source
                for source in list(price_counts) + list(nav_counts)
                if source not in (_PREFERRED_SOURCE, "unknown")
            }
        )
        warnings: list[str] = []
        if fallback_sources:
            warnings.append(
                "部分行情使用备用数据源，已按标的记录来源与复权口径："
                + "、".join(fallback_sources)
            )
        return "；".join(parts), warnings

    @staticmethod
    def _snapshot_source(
        prices: list[PriceBar],
        fund_nav: list[FundNav],
    ) -> str:
        providers: set[str] = set()
        for source in [bar.source for bar in prices] + [nav.source for nav in fund_nav]:
            if not source:
                continue
            if source.startswith("akshare"):
                providers.add("AKShare")
            elif source.startswith("baostock"):
                providers.add("BaoStock")
            else:
                providers.add(source)
        return "+".join(sorted(providers)) or "AKShare"

    # ------------------------------------------------------------------
    # 基础工具
    # ------------------------------------------------------------------
    @staticmethod
    def _atomic_write(path: Path, envelope: dict[str, Any]) -> None:
        temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp")
        try:
            with temporary.open("w", encoding="utf-8", newline="\n") as handle:
                json.dump(envelope, handle, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()

    @staticmethod
    def _akshare() -> Any:
        try:
            return importlib.import_module("akshare")
        except ImportError as exc:
            raise DataUnavailableError("未安装 AKShare，无法获取真实市场数据") from exc

    @staticmethod
    def _baostock() -> Any:
        try:
            return importlib.import_module("baostock")
        except ImportError as exc:
            raise DataUnavailableError("未安装 BaoStock，无法使用备用数据源") from exc

    @staticmethod
    def _market_symbol(symbol: str) -> str:
        code = str(symbol).strip().lower()
        exchange: str | None = None
        digits = code
        if "." in code:
            left, right = code.split(".", 1)
            if left in {"sh", "sz", "bj"}:
                exchange, digits = left, right
            elif right in {"sh", "sz", "bj"}:
                exchange, digits = right, left
        elif code.startswith(("sh", "sz", "bj")):
            exchange, digits = code[:2], code[2:]
        digits = digits.zfill(6)
        if exchange:
            if digits.startswith("92"):
                return f"bj{digits}"
            return f"{exchange}{digits}"
        # 北交所使用 4/8 开头以及 2024 年后新增的 920 代码段；
        # 上交所 B 股等 9 开头代码不能一律归为 sh。
        if digits.startswith(("4", "8", "92")):
            return f"bj{digits}"
        if digits.startswith(("6", "5", "9")):
            return f"sh{digits}"
        return f"sz{digits}"

    @staticmethod
    def _baostock_symbol(symbol: str) -> str:
        code = str(symbol).strip().lower()
        exchange: str | None = None
        digits = code
        if "." in code:
            left, right = code.split(".", 1)
            if left in {"sh", "sz", "bj"}:
                exchange, digits = left, right
            elif right in {"sh", "sz", "bj"}:
                exchange, digits = right, left
        elif code.startswith(("sh", "sz", "bj")):
            exchange, digits = code[:2], code[2:]
        digits = digits.zfill(6)
        if exchange:
            if digits.startswith("92"):
                return f"bj.{digits}"
            return f"{exchange}.{digits}"
        if digits.startswith(("4", "8", "92")):
            return f"bj.{digits}"
        if digits.startswith(("6", "5", "9")):
            return f"sh.{digits}"
        return f"sz.{digits}"

    @staticmethod
    def _records(frame: Any) -> list[dict[str, Any]]:
        if frame is None or not hasattr(frame, "to_dict"):
            raise DataUnavailableError("数据源返回结果不是表格")
        try:
            records = frame.to_dict(orient="records")
        except Exception as exc:
            raise DataUnavailableError(f"数据源表格转换失败: {exc}") from exc
        normalized: list[dict[str, Any]] = []
        for record in records:
            row: dict[str, Any] = {}
            for key, value in record.items():
                if hasattr(value, "item"):
                    value = value.item()
                if hasattr(value, "isoformat"):
                    value = value.isoformat()
                if value is None or (isinstance(value, float) and math.isnan(value)):
                    value = None
                row[str(key)] = value
            normalized.append(row)
        return normalized

    @staticmethod
    def _date(value: Any, label: str) -> date:
        if value is None:
            raise DataUnavailableError(f"{label}缺失")
        text = str(value).strip()
        try:
            return date.fromisoformat(text[:10])
        except ValueError as exc:
            raise DataUnavailableError(f"{label}格式无效: {value}") from exc

    @staticmethod
    def _positive_float(value: Any, label: str) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise DataUnavailableError(f"{label}不是数值: {value}") from exc
        if not math.isfinite(number) or number <= 0:
            raise DataUnavailableError(f"{label}必须为正有限数: {value}")
        return number

    @staticmethod
    def _nonnegative_float(value: Any, label: str) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise DataUnavailableError(f"{label}不是数值: {value}") from exc
        if not math.isfinite(number) or number < 0:
            raise DataUnavailableError(f"{label}必须为非负有限数: {value}")
        return number

    @staticmethod
    def _optional_text(value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if text.lower() in {"nan", "<na>", "none", "nat"}:
            return None
        return text or None

    @staticmethod
    def _optional_float(value: Any) -> float | None:
        if value in (None, ""):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        return number

    @staticmethod
    def _parse_report_title(title: str) -> tuple[date, str] | None:
        compact = re.sub(r"\s+", "", title)
        match = re.search(r"(20\d{2})年(?:第)?([1-4一二三四])季度报告", compact)
        if match:
            year = int(match.group(1))
            quarter_text = match.group(2)
            quarter = {"一": 1, "二": 2, "三": 3, "四": 4}.get(
                quarter_text, int(quarter_text) if quarter_text.isdigit() else 0
            )
            month_day = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}[quarter]
            return date(year, *month_day), "quarter"
        match = re.search(r"(20\d{2})年(?:中期|半年度)报告", compact)
        if match:
            return date(int(match.group(1)), 6, 30), "interim"
        match = re.search(r"(20\d{2})年年度报告", compact)
        if match:
            return date(int(match.group(1)), 12, 31), "annual"
        return None

    @staticmethod
    def _parse_holding_period(value: Any) -> tuple[date, str]:
        text = re.sub(r"\s+", "", str(value or ""))
        match = re.search(r"(20\d{2})年(?:第)?([1-4一二三四])季度", text)
        if match:
            quarter_text = match.group(2)
            quarter = {"一": 1, "二": 2, "三": 3, "四": 4}.get(
                quarter_text, int(quarter_text) if quarter_text.isdigit() else 0
            )
            month, day = {1: (3, 31), 2: (6, 30), 3: (9, 30), 4: (12, 31)}[quarter]
            return date(int(match.group(1)), month, day), "quarter"
        if re.search(r"20\d{2}年(?:中期|半年度)", text):
            year = int(re.search(r"20\d{2}", text).group(0))
            return date(year, 6, 30), "interim"
        match = re.search(r"(20\d{2})年(?:年度|年报)", text)
        if match:
            return date(int(match.group(1)), 12, 31), "annual"
        raise DataUnavailableError(f"无法识别披露持仓季度: {value}")

    @staticmethod
    def _ensure_unique_dates(items: list[Any], getter: Callable[[Any], date], label: str) -> None:
        dates = [getter(item) for item in items]
        if len(dates) != len(set(dates)):
            raise DataUnavailableError(f"{label}存在重复日期")

    @staticmethod
    def _compute_lookback_window(
        symbols: list[str],
        prices: list[PriceBar],
        fund_nav: list[FundNav],
        as_of: date,
        lookback_days: int,
    ) -> tuple[DateWindow | None, int]:
        if not symbols:
            return None, 0
        price_dates: dict[str, set[date]] = {}
        for bar in prices:
            if bar.trade_date <= as_of:
                price_dates.setdefault(bar.symbol, set()).add(bar.trade_date)
        if fund_nav:
            common = {item.nav_date for item in fund_nav if item.nav_date <= as_of}
        else:
            common = set().union(*price_dates.values()) if price_dates else set()
        for symbol in symbols:
            dates = price_dates.get(symbol)
            if not dates:
                return None, 0
            common &= dates
        days = sorted(common)
        if len(days) < 2:
            return None, 0
        effective = min(len(days) - 1, lookback_days)
        window_days = days[-(effective + 1):]
        return DateWindow(start=window_days[0], end=window_days[-1]), effective

    @staticmethod
    def _coverage(
        symbols: list[str],
        prices: list[PriceBar],
        fund_nav: list[FundNav],
        start: date,
        end: date,
    ) -> float:
        price_dates = {
            symbol: {bar.trade_date for bar in prices if bar.symbol == symbol and start <= bar.trade_date <= end}
            for symbol in symbols
        }
        if fund_nav:
            denominator_dates = {item.nav_date for item in fund_nav if start <= item.nav_date <= end}
        else:
            denominator_dates = set().union(*price_dates.values()) if price_dates else set()
        if not denominator_dates:
            return 0.0
        common = denominator_dates.intersection(*price_dates.values())
        return len(common) / len(denominator_dates)


# 对外保留原类名，同时提供语义更准确的别名。
MarketDataProvider = AKShareDataProvider
