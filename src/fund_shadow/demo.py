from __future__ import annotations

import math
from datetime import date, timedelta
from pathlib import Path

from fund_shadow.ledger import VirtualPortfolioLedger
from fund_shadow.mock_llm import MockLLM
from fund_shadow.orchestrator import WorkflowEngine
from fund_shadow.quant import DeterministicQuantEngine
from fund_shadow.reporting import MarkdownReportWriter
from fund_shadow.sandbox import SubprocessSandbox
from fund_shadow.schemas import (
    AssetAllocation,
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
from fund_shadow.storage import SQLiteStore


DEMO_SYMBOLS = ("600000", "600016", "600036", "601166", "601328", "601398")
DEMO_WEIGHTS = (0.2, 0.2, 0.2, 0.2, 0.1, 0.1)


class DemoFixtureDataProvider:
    """确定性教学 fixture；只在 demo/test 边界使用，不访问或替代真实 AKShare 路径。"""

    def __init__(self) -> None:
        self._dates: list[date] = []
        self._prices: list[PriceBar] = []
        self._nav: list[FundNav] = []

    def build_snapshot(self, request: TaskRequest) -> Snapshot:
        validation = request.validation_window or request.fit_window
        start = min(request.fit_window.start, validation.start)
        monitor_start = request.monitor_start or request.as_of
        self._dates = _business_days(start, monitor_start + timedelta(days=20))
        if request.as_of not in self._dates:
            self._dates.append(request.as_of)
            self._dates.sort()
        self._prices = []
        self._nav = []
        for symbol_index, symbol in enumerate(DEMO_SYMBOLS):
            close = 8.0 + symbol_index * 2.5
            base = close
            for day_index, trade_date in enumerate(self._dates):
                if day_index:
                    drift = 0.00045 * (symbol_index + 1)
                    cycle = ((day_index + symbol_index) % 7 - 3) * 0.00022
                    close *= 1.0 + drift + cycle
                self._prices.append(
                    PriceBar(symbol=symbol, trade_date=trade_date, close=close, adjusted=True)
                )
                if symbol_index == 0 and day_index == 0:
                    base = close
        for trade_date in self._dates:
            unit_nav = 0.0
            for symbol, weight in zip(DEMO_SYMBOLS, DEMO_WEIGHTS, strict=True):
                bars = [item for item in self._prices if item.symbol == symbol]
                first = bars[0].close
                current = next(item.close for item in bars if item.trade_date == trade_date)
                unit_nav += weight * current / first
            self._nav.append(FundNav(nav_date=trade_date, unit_nav=unit_nav, adjusted_nav=unit_nav))
        report_date = request.as_of - timedelta(days=100)
        availability_date = request.as_of - timedelta(days=70)
        holdings = [
            DisclosedHolding(
                symbol=symbol,
                name=f"演示股票{index + 1}",
                weight=weight,
                report_date=report_date,
                availability_date=availability_date,
                report_id="DEMO-FIXTURE-REPORT",
            )
            for index, (symbol, weight) in enumerate(zip(DEMO_SYMBOLS, DEMO_WEIGHTS, strict=True))
        ]
        stock_industries = {
            symbol: ("制造业" if index < 2 else "金融业")
            for index, symbol in enumerate(DEMO_SYMBOLS)
        }
        industry_allocation = [
            IndustryAllocation(
                industry="制造业",
                weight=0.4,
                report_date=report_date,
                availability_date=availability_date,
                source="DETERMINISTIC_TEST_FIXTURE_NOT_AKSHARE",
            ),
            IndustryAllocation(
                industry="金融业",
                weight=0.6,
                report_date=report_date,
                availability_date=availability_date,
                source="DETERMINISTIC_TEST_FIXTURE_NOT_AKSHARE",
            ),
        ]
        eligible_dates = [item for item in self._dates if item <= request.as_of]
        lookback_window = None
        if len(eligible_dates) >= 2:
            window = (
                eligible_dates[-91:]
                if len(eligible_dates) > 90
                else eligible_dates
            )
            lookback_window = DateWindow(start=window[0], end=window[-1])
        index_level = 100.0
        index_prices: list[IndexBar] = []
        for index, trade_date in enumerate(
            item for item in eligible_dates
        ):
            if index:
                index_level *= 1.0 + 0.00035 + 0.00015 * math.sin(index / 5.0)
            index_prices.append(
                IndexBar(
                    index_code="000905",
                    index_name="中证500",
                    trade_date=trade_date,
                    close=index_level,
                    source="DETERMINISTIC_TEST_FIXTURE_NOT_AKSHARE",
                )
            )
        return Snapshot(
            task_mode=request.task_mode,
            target_fund_code=request.target_fund_code,
            target_fund_name=request.target_fund_name or "确定性演示基金",
            as_of=request.as_of,
            fit_window=request.fit_window,
            validation_window=validation,
            holdings=holdings if request.task_mode == "fund_shadow" else [],
            latest_quarterly_holdings=holdings if request.task_mode == "fund_shadow" else [],
            stock_prices=[item for item in self._prices if item.trade_date <= request.as_of],
            fund_nav=[item for item in self._nav if item.nav_date <= request.as_of],
            fund_type="混合型演示基金",
            fund_benchmark="75%沪深300指数 + 25%中证全债指数（演示）",
            investment_strategy="确定性演示策略：以披露持仓为锚并保持低偏离。",
            investment_objective="控制偏离并保持透明可解释。",
            benchmark_index_code="000905",
            benchmark_index_name="中证500",
            benchmark_index_source="DETERMINISTIC_TEST_FIXTURE_NOT_AKSHARE",
            benchmark_index_is_default=True,
            benchmark_index_reason="演示基金未披露跟踪指数，默认使用中证500。",
            benchmark_index_prices=index_prices,
            industry_allocation=industry_allocation if request.task_mode == "fund_shadow" else [],
            bond_holdings=[],
            asset_allocation=(
                [
                    AssetAllocation(
                        asset_type="股票",
                        weight=1.0,
                        report_date=report_date,
                        availability_date=availability_date,
                        source="DETERMINISTIC_TEST_FIXTURE_NOT_AKSHARE",
                    )
                ]
                if request.task_mode == "fund_shadow"
                else []
            ),
            stock_industries=stock_industries,
            lookback_window=lookback_window,
            complete_report_kind="interim",
            complete_report_id="DEMO-FIXTURE-REPORT",
            complete_report_availability_date=availability_date,
            latest_quarterly_report_id="DEMO-FIXTURE-REPORT",
            source="DETERMINISTIC_TEST_FIXTURE_NOT_AKSHARE",
            quality=DataQuality(
                eligible=True,
                checks=[
                    QualityCheck(
                        name="demo_fixture_boundary",
                        status="pass",
                        detail="全部为确定性教学 fixture，无网络、无真实行情声明。",
                        evidence_refs=["DEMO-FIXTURE-REPORT"],
                    )
                ],
                coverage=1.0,
            ),
        )

    def get_monitor_data(
        self,
        version: PortfolioVersion,
        monitor_date: date,
    ) -> tuple[list[PriceBar], list[FundNav]]:
        symbols = set(version.stock_weights)
        prices = [
            item
            for item in self._prices
            if item.symbol in symbols and item.trade_date <= monitor_date
        ]
        nav = [item for item in self._nav if item.nav_date <= monitor_date]
        return prices, nav


def _business_days(start: date, end: date) -> list[date]:
    result = []
    current = start
    while current <= end:
        if current.weekday() < 5:
            result.append(current)
        current += timedelta(days=1)
    return result


def build_demo_engine(store: SQLiteStore, work_dir: Path) -> WorkflowEngine:
    """构建完全离线的演示引擎；fixture 不会注入 AKShareDataProvider。"""
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    sandbox = SubprocessSandbox(work_dir / "sandbox", timeout_seconds=20)
    engine = WorkflowEngine(
        store,
        MockLLM(),
        DemoFixtureDataProvider(),
        DeterministicQuantEngine(sandbox),
        VirtualPortfolioLedger(store),
        MarkdownReportWriter(store),
        prompt_root=Path("prompts/mvp"),
    )
    engine.report_dir = work_dir / "reports"
    return engine
