from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

from fund_shadow.data import AKShareDataProvider, DataUnavailableError
from fund_shadow.schemas import DateWindow, TaskRequest


AS_OF = date(2026, 12, 18)
DAYS = list(pd.bdate_range(end=AS_OF, periods=170).date)
SYMBOLS = [f"6000{index:02d}" for index in range(1, 13)]


class FullDataFake:
    def __init__(self) -> None:
        self.holdings_calls: list[dict] = []

    def stock_zh_a_hist_em(self, **kwargs):
        symbol = kwargs["symbol"]
        start = datetime.strptime(kwargs["start_date"], "%Y%m%d").date()
        end = datetime.strptime(kwargs["end_date"], "%Y%m%d").date()
        rows = [
            {
                "日期": day,
                "收盘": 10.0 + SYMBOLS.index(symbol) * 0.5 + index * 0.001,
            }
            for index, day in enumerate(DAYS)
            if start <= day <= end
        ]
        return pd.DataFrame(rows)

    def fund_open_fund_info_em(self, **kwargs):
        return pd.DataFrame(
            {
                "净值日期": DAYS,
                "单位净值": [1.0 + index * 0.0005 for index in range(len(DAYS))],
            }
        )

    def fund_announcement_report_em(self, **kwargs):
        return pd.DataFrame(
            {
                "基金名称": ["测试基金"] * 4,
                "公告标题": [
                    "测试基金2026年第1季度报告",
                    "测试基金2026年第2季度报告",
                    "测试基金2026年中期报告",
                    "测试基金2026年第3季度报告",
                ],
                "公告日期": [
                    date(2026, 4, 21),
                    date(2026, 7, 20),
                    date(2026, 8, 28),
                    date(2026, 10, 26),
                ],
                "报告ID": ["AN-Q1", "AN-Q2", "AN-Q2H", "AN-Q3"],
            }
        )

    def fund_portfolio_hold_em(self, **kwargs):
        self.holdings_calls.append(kwargs)
        year = kwargs["date"]
        if year == "2025":
            return pd.DataFrame(
                {
                    "股票代码": ["600001"],
                    "股票名称": ["旧股票"],
                    "占净值比例": [1.0],
                    "季度": ["2025年4季度股票投资明细"],
                }
            )
        rows = []
        for symbol in SYMBOLS[:3]:
            rows.append(
                {
                    "股票代码": symbol,
                    "股票名称": f"股票{symbol}",
                    "占净值比例": 5.0,
                    "季度": "2026年1季度股票投资明细",
                }
            )
        for symbol in SYMBOLS:
            rows.append(
                {
                    "股票代码": symbol,
                    "股票名称": f"股票{symbol}",
                    "占净值比例": 7.5,
                    "季度": "2026年2季度股票投资明细",
                }
            )
        for symbol in SYMBOLS[:3]:
            rows.append(
                {
                    "股票代码": symbol,
                    "股票名称": f"股票{symbol}",
                    "占净值比例": 10.0,
                    "季度": "2026年3季度股票投资明细",
                }
            )
        return pd.DataFrame(rows)

    def fund_overview_em(self, **kwargs):
        return pd.DataFrame([
            {
                "基金简称": "测试基金",
                "基金类型": "混合型-偏股",
                "业绩比较基准": "75%沪深300指数+25%中债综合指数",
                "基金经理人": "测试经理",
                "基金管理人": "测试基金公司",
                "资产规模": "10亿元",
            }
        ])

    def fund_individual_basic_info_xq(self, **kwargs):
        return pd.DataFrame(
            {
                "item": ["基金简称", "基金类型", "投资策略", "投资目标", "业绩比较基准"],
                "value": [
                    "测试基金",
                    "混合型",
                    "自下而上精选个股并控制回撤",
                    "长期稳健增值",
                    "75%沪深300指数+25%中债综合指数",
                ],
            }
        )

    def fund_portfolio_industry_allocation_em(self, **kwargs):
        if kwargs["date"] != "2026":
            return pd.DataFrame()
        return pd.DataFrame(
            {
                "行业类别": ["制造业", "金融业", "制造业", "金融业"],
                "占净值比例": [40.0, 20.0, 50.0, 10.0],
                "市值": [100.0, 50.0, 120.0, 24.0],
                "截止时间": [
                    date(2026, 6, 30),
                    date(2026, 6, 30),
                    date(2026, 9, 30),
                    date(2026, 9, 30),
                ],
            }
        )

    def fund_portfolio_bond_hold_em(self, **kwargs):
        if kwargs["date"] != "2026":
            return pd.DataFrame()
        return pd.DataFrame(
            {
                "债券代码": ["BOND1"],
                "债券名称": ["测试债券"],
                "占净值比例": [1.0],
                "持仓市值": [100.0],
                "季度": ["2026年2季度债券投资明细"],
            }
        )

    def fund_individual_detail_hold_xq(self, **kwargs):
        return pd.DataFrame(
            {
                "资产类型": ["股票", "现金"],
                "仓位占比": [60.0, 40.0],
            }
        )

    def stock_industry_change_cninfo(self, **kwargs):
        symbol = kwargs["symbol"]
        industry = "制造业" if SYMBOLS.index(symbol) < 6 else "金融业"
        return pd.DataFrame(
            {
                "行业门类": [industry],
                "行业大类": [f"{industry}子类"],
                "行业中类": [None],
                "行业编码": ["C01"],
                "变更日期": [date(2024, 1, 1)],
            }
        )


def test_enriched_snapshot_fetches_complete_holdings_profile_industry_and_lookback(
    tmp_path: Path,
):
    fake = FullDataFake()
    provider = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        enable_baostock=False,
    )
    provider._akshare = lambda: fake
    request = TaskRequest(
        target_fund_code="000039",
        as_of=AS_OF,
        fit_window=DateWindow(start=date(2026, 9, 20), end=date(2026, 11, 18)),
        validation_window=DateWindow(start=date(2026, 11, 19), end=AS_OF),
        lookback_trading_days=90,
    )

    snapshot = provider.build_snapshot(request)

    assert snapshot.quality.eligible
    assert snapshot.complete_report_kind == "interim"
    assert snapshot.complete_report_id == "AN-Q2H"
    assert snapshot.complete_report_availability_date == date(2026, 8, 28)
    assert len(snapshot.holdings) == 12
    assert all(item.report_id == "AN-Q2H" for item in snapshot.holdings)
    assert all(item.availability_date == date(2026, 8, 28) for item in snapshot.holdings)
    assert len(snapshot.latest_quarterly_holdings) == 3
    assert all(item.report_id == "AN-Q3" for item in snapshot.latest_quarterly_holdings)
    assert snapshot.latest_quarterly_report_id == "AN-Q3"

    assert snapshot.fund_benchmark == "75%沪深300指数+25%中债综合指数"
    assert snapshot.fund_type == "混合型-偏股"
    assert snapshot.investment_strategy == "自下而上精选个股并控制回撤"
    assert snapshot.investment_objective == "长期稳健增值"

    assert {item.industry for item in snapshot.industry_allocation} == {"制造业", "金融业"}
    assert snapshot.industry_allocation[0].report_date == date(2026, 9, 30)
    assert snapshot.industry_allocation[0].availability_date == date(2026, 10, 26)
    assert snapshot.bond_holdings[0].bond_name == "测试债券"
    assert snapshot.bond_holdings[0].availability_date == date(2026, 7, 20)
    assert {item.asset_type for item in snapshot.asset_allocation} == {"股票", "现金"}
    assert snapshot.asset_allocation[0].report_date == date(2026, 9, 30)
    assert len(snapshot.stock_industries) == 12
    assert snapshot.stock_industries["600001"] == "制造业"
    assert snapshot.stock_industries["600012"] == "金融业"

    assert snapshot.lookback_window is not None
    common_days = sorted(
        {bar.trade_date for bar in snapshot.stock_prices}
        & {nav.nav_date for nav in snapshot.fund_nav}
    )
    lookback_days = [
        day
        for day in common_days
        if snapshot.lookback_window.start < day <= snapshot.lookback_window.end
    ]
    assert len(lookback_days) == 90
    checks = {item.name: item for item in snapshot.quality.checks}
    assert checks["complete_holdings_anchor"].status == "pass"
    assert checks["lookback_window"].status == "pass"
    assert checks["lookback_window"].detail.startswith("请求最近 90 个交易日；实际可用 90 个收益日")


def test_portfolio_build_snapshot_loads_user_universe_without_a_fund(
    tmp_path: Path,
):
    fake = FullDataFake()
    provider = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        enable_baostock=False,
    )
    provider._akshare = lambda: fake
    request = TaskRequest(
        task_mode="portfolio_build",
        universe=SYMBOLS[:10],
        strategy_template="低波动",
        investment_scope="消费与制造",
        available_capital=300_000,
        volatility_tolerance="低",
        as_of=AS_OF,
        fit_window=DateWindow(start=date(2026, 9, 20), end=date(2026, 11, 18)),
        validation_window=DateWindow(start=date(2026, 11, 19), end=AS_OF),
        lookback_trading_days=90,
    )

    snapshot = provider.build_snapshot(request)

    assert snapshot.quality.eligible
    assert snapshot.task_mode == "portfolio_build"
    assert snapshot.reference_fund_code is None
    assert snapshot.target_fund_code is None
    assert snapshot.user_universe == SYMBOLS[:10]
    assert snapshot.holdings == []
    assert snapshot.fund_nav == []
    assert set(snapshot.stock_industries) == set(SYMBOLS[:10])
    assert snapshot.lookback_window is not None
    first_symbol_dates = {
        bar.trade_date
        for bar in snapshot.stock_prices
        if bar.symbol == SYMBOLS[0]
    }
    assert len(first_symbol_dates) >= 90
    checks = {item.name: item for item in snapshot.quality.checks}
    assert checks["lookback_window"].status == "pass"
    assert "reference_fund_identity" not in checks


def test_portfolio_build_snapshot_loads_reference_fund_and_user_universe(
    tmp_path: Path,
):
    fake = FullDataFake()
    provider = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        enable_baostock=False,
    )
    provider._akshare = lambda: fake
    request = TaskRequest(
        task_mode="portfolio_build",
        reference_fund_code="000039",
        universe=SYMBOLS[:3],
        strategy_template="均衡分散",
        available_capital=500_000,
        as_of=AS_OF,
        fit_window=DateWindow(start=date(2026, 9, 20), end=date(2026, 11, 18)),
        validation_window=DateWindow(start=date(2026, 11, 19), end=AS_OF),
        lookback_trading_days=90,
    )

    snapshot = provider.build_snapshot(request)

    assert snapshot.quality.eligible
    assert snapshot.task_mode == "portfolio_build"
    assert snapshot.target_fund_code is None
    assert snapshot.reference_fund_code == "000039"
    assert snapshot.reference_fund_name == "测试基金"
    assert snapshot.user_universe == SYMBOLS[:3]
    assert len(snapshot.holdings) == 12
    assert len(snapshot.latest_quarterly_holdings) == 3
    assert len(snapshot.fund_nav) > 0
    assert snapshot.fund_benchmark == "75%沪深300指数+25%中债综合指数"
    assert snapshot.complete_report_kind == "interim"
    assert snapshot.lookback_window is not None
    checks = {item.name: item for item in snapshot.quality.checks}
    assert checks["reference_fund_identity"].status == "pass"


def test_resolve_public_fund_validates_and_returns_profile(tmp_path: Path):
    fake = FullDataFake()
    provider = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        enable_baostock=False,
    )
    provider._akshare = lambda: fake

    profile = provider.resolve_public_fund("000039")

    assert profile["fund_name"] == "测试基金"
    with pytest.raises(DataUnavailableError, match="6 位数字"):
        provider.resolve_public_fund("39")
