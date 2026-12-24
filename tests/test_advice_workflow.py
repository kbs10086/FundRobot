from __future__ import annotations

import math
from datetime import date, timedelta
from pathlib import Path

from fund_shadow.demo import DemoFixtureDataProvider
from fund_shadow.ledger import VirtualPortfolioLedger
from fund_shadow.mock_llm import MockLLM
from fund_shadow.orchestrator import WorkflowEngine
from fund_shadow.quant import DeterministicQuantEngine
from fund_shadow.reporting import MarkdownReportWriter
from fund_shadow.sandbox import SubprocessSandbox
from fund_shadow.schemas import (
    DataQuality,
    DateWindow,
    DisclosedHolding,
    FundNav,
    IndexBar,
    IndustryAllocation,
    PriceBar,
    QualityCheck,
    Snapshot,
    TaskRequest,
)
from fund_shadow.storage import SQLiteStore


AS_OF = date(2026, 12, 18)
FIT_WINDOW = DateWindow(start=date(2026, 9, 20), end=date(2026, 11, 18))
VALIDATION_WINDOW = DateWindow(start=date(2026, 11, 19), end=AS_OF)
FUND_SYMBOLS = tuple(f"6001{index:02d}" for index in range(8))
USER_UNIVERSE = tuple(f"6002{index:02d}" for index in range(10))
REFERENCE_USER_UNIVERSE = ("000001", "000002", "000063")


def _business_days(start: date, end: date) -> list[date]:
    result = []
    current = start
    while current <= end:
        if current.weekday() < 5:
            result.append(current)
        current += timedelta(days=1)
    return result


class AdviceFixtureDataProvider(DemoFixtureDataProvider):
    """用于自主策略流程的无网络测试数据源。"""

    def __init__(self, reference_fund: bool = False) -> None:
        super().__init__()
        self.reference_fund = reference_fund

    def build_snapshot(self, request: TaskRequest) -> Snapshot:
        days = _business_days(date(2026, 5, 1), request.as_of)
        start = min(request.fit_window.start, date(2026, 5, 1))
        days = [day for day in days if day >= start]
        if request.reference_fund_code:
            fund_symbols = list(FUND_SYMBOLS)
        else:
            fund_symbols = []
        user_universe = list(request.universe)
        symbols = sorted(set(fund_symbols) | set(user_universe))
        if not symbols:
            raise ValueError("测试数据源需要股票池或参考基金")
        prices: list[PriceBar] = []
        closes: dict[str, list[float]] = {}
        for symbol_index, symbol in enumerate(symbols):
            level = 10.0 + symbol_index * 0.25
            levels = []
            for day_index, day in enumerate(days):
                if day_index:
                    level *= 1.0 + (
                        0.0009 * math.sin(day_index * 0.31 + symbol_index)
                        + 0.00025 * (symbol_index % 5 - 2)
                    )
                levels.append(level)
                prices.append(
                    PriceBar(
                        symbol=symbol,
                        trade_date=day,
                        close=level,
                        adjusted=True,
                        source="TEST_ADVICE_FIXTURE",
                    )
                )
            closes[symbol] = levels
        fund_nav: list[FundNav] = []
        if request.reference_fund_code:
            weights = {
                symbol: 1.0 / len(FUND_SYMBOLS) for symbol in FUND_SYMBOLS
            }
            nav_levels = []
            for day_index, day in enumerate(days):
                level = sum(
                    weights[symbol]
                    * closes[symbol][day_index]
                    / closes[symbol][0]
                    for symbol in FUND_SYMBOLS
                )
                nav_levels.append(level)
                fund_nav.append(
                    FundNav(
                        nav_date=day,
                        unit_nav=level,
                        adjusted_nav=level,
                        source="TEST_ADVICE_FIXTURE",
                    )
                )
        lookback_days = days[-91:] if len(days) > 91 else days
        lookback_window = DateWindow(
            start=lookback_days[0], end=lookback_days[-1]
        )
        index_level = 100.0
        index_prices: list[IndexBar] = []
        for day_index, day in enumerate(days):
            if day_index:
                index_level *= 1.0 + (
                    0.0004 * math.sin(day_index * 0.17)
                    + 0.00015 * (day_index % 3 - 1)
                )
            index_prices.append(
                IndexBar(
                    index_code="000905",
                    index_name="中证500",
                    trade_date=day,
                    close=index_level,
                    source="TEST_ADVICE_FIXTURE",
                )
            )
        report_date = request.as_of - timedelta(days=100)
        availability_date = request.as_of - timedelta(days=70)
        holdings = [
            DisclosedHolding(
                symbol=symbol,
                name=f"模拟股票{index + 1}",
                weight=1.0 / len(FUND_SYMBOLS),
                report_date=report_date,
                availability_date=availability_date,
                report_id="ADVICE-FUND-REPORT",
            )
            for index, symbol in enumerate(FUND_SYMBOLS)
        ]
        industry_allocation = (
            [
                IndustryAllocation(
                    industry="制造业",
                    weight=0.5,
                    report_date=report_date,
                    availability_date=availability_date,
                    source="TEST_ADVICE_FIXTURE",
                ),
                IndustryAllocation(
                    industry="金融业",
                    weight=0.5,
                    report_date=report_date,
                    availability_date=availability_date,
                    source="TEST_ADVICE_FIXTURE",
                ),
            ]
            if request.reference_fund_code
            else []
        )
        stock_industries = {
            symbol: ("制造业" if index % 2 == 0 else "金融业")
            for index, symbol in enumerate(symbols)
        }
        return Snapshot(
            task_mode="portfolio_build",
            target_fund_code=None,
            reference_fund_code=request.reference_fund_code,
            reference_fund_name=(
                "测试参考基金" if request.reference_fund_code else None
            ),
            user_universe=user_universe,
            as_of=request.as_of,
            fit_window=request.fit_window,
            validation_window=request.validation_window or request.fit_window,
            holdings=holdings if request.reference_fund_code else [],
            latest_quarterly_holdings=(
                holdings if request.reference_fund_code else []
            ),
            stock_prices=prices,
            fund_nav=fund_nav,
            fund_type="混合型" if request.reference_fund_code else None,
            fund_benchmark=(
                "测试业绩基准" if request.reference_fund_code else None
            ),
            investment_strategy=(
                "测试投资策略" if request.reference_fund_code else None
            ),
            investment_objective=(
                "测试投资目标" if request.reference_fund_code else None
            ),
            benchmark_index_code="000905",
            benchmark_index_name="中证500",
            benchmark_index_source="TEST_ADVICE_FIXTURE",
            benchmark_index_is_default=True,
            benchmark_index_reason="测试基金未披露跟踪指数，默认中证500。",
            benchmark_index_prices=index_prices,
            industry_allocation=industry_allocation,
            stock_industries=stock_industries,
            lookback_window=lookback_window,
            complete_report_kind="interim" if request.reference_fund_code else None,
            complete_report_id="ADVICE-FUND-REPORT" if request.reference_fund_code else None,
            complete_report_availability_date=(
                availability_date if request.reference_fund_code else None
            ),
            latest_quarterly_report_id=(
                "ADVICE-FUND-REPORT" if request.reference_fund_code else None
            ),
            source="TEST_ADVICE_FIXTURE",
            quality=DataQuality(
                eligible=True,
                checks=[
                    QualityCheck(
                        name="advice_fixture_boundary",
                        status="pass",
                        detail="测试专用快照，无网络数据。",
                    )
                ],
                coverage=1.0,
            ),
        )

def build_advice_engine(
    tmp_path: Path,
    *,
    reference_fund: bool,
) -> tuple[SQLiteStore, WorkflowEngine]:
    store = SQLiteStore(tmp_path / "advice.db")
    engine = WorkflowEngine(
        store,
        MockLLM(),
        AdviceFixtureDataProvider(reference_fund=reference_fund),
        DeterministicQuantEngine(SubprocessSandbox(tmp_path / "sandbox")),
        VirtualPortfolioLedger(store),
        MarkdownReportWriter(store),
        prompt_root=Path("prompts/mvp"),
    )
    engine.report_dir = tmp_path / "reports"
    return store, engine


def intent_request(*, available_capital: float | None = None) -> TaskRequest:
    return TaskRequest(
        task_mode="portfolio_build",
        universe=list(USER_UNIVERSE),
        strategy_template="低波动",
        investment_scope="制造业与金融业",
        available_capital=available_capital,
        volatility_tolerance="低",
        investment_notes="偏好分散",
        user_request_text=(
            "我想用50万元投资制造业与金融业，偏好低波动、分散，不模仿基金。"
        ),
        as_of=AS_OF,
        fit_window=FIT_WINDOW,
        validation_window=VALIDATION_WINDOW,
        lookback_trading_days=90,
    )


def reference_request() -> TaskRequest:
    return TaskRequest(
        task_mode="portfolio_build",
        reference_fund_code="000039",
        universe=list(REFERENCE_USER_UNIVERSE),
        strategy_template="均衡分散",
        investment_scope="希望兼顾基金风格",
        available_capital=500_000,
        volatility_tolerance="中",
        investment_notes="可接受适度偏离基准",
        user_request_text=(
            "我想模仿公募基金000039的风格，可用资金50万元，"
            "可接受中等波动，选股范围希望兼顾基金风格。"
        ),
        as_of=AS_OF,
        fit_window=FIT_WINDOW,
        validation_window=VALIDATION_WINDOW,
        lookback_trading_days=90,
    )


def test_intent_only_advice_uses_quant_researcher_without_reference_fund(
    tmp_path: Path,
):
    store, engine = build_advice_engine(tmp_path, reference_fund=False)
    try:
        run = engine.run_research(
            intent_request(available_capital=None),
            run_id="RUN-INTENT-ADVICE",
        )

        assert run.status == "completed", run.error
        assert run.current_stage == "advice_report"
        snapshot = store.get_snapshot(run.snapshot_id or "")
        assert snapshot.reference_fund_code is None
        assert snapshot.user_universe == list(USER_UNIVERSE)
        assert run.parsed_intent is not None
        assert "50" in run.parsed_intent.summary
        candidates = store.list_candidates(run.run_id)
        assert {item.owner for item in candidates} == {"quant_research_researcher"}
        assert any(
            item.construction_parameters.get("method") == "factor_mining_portfolio"
            for item in candidates
        )
        stages = {(item.agent, item.stage) for item in store.list_audits(run.run_id)}
        assert ("quant_research_researcher", "stock_selection") in stages
        assert ("quant_research_researcher", "factor_research") in stages
        assert ("risk_researcher", "pre_selection") in stages
        assert ("report_editor", "advice_report") in stages
        assert ("portfolio_researcher_2", "simulation_2") not in stages
        assert ("portfolio_researcher_1", "anchor_check") not in stages
        assert ("portfolio_researcher_3", "strategy_advice") not in stages
        assert ("research_director", "brief") not in stages
        reports = store.list_reports(run.run_id)
        assert {item.report_type for item in reports} == {"advice_report"}
        markdown = reports[0].markdown
        assert "因子" in markdown
        assert "中证500" in markdown
        assert "不构成投资建议" in markdown
        assert reports[0].attachments
        assert all(Path(path).exists() for path in reports[0].attachments)
        assert any(path.endswith(".svg") for path in reports[0].attachments)
    finally:
        store.close()


def test_reference_fund_advice_activates_r2_and_r3_discussion_and_report(
    tmp_path: Path,
):
    store, engine = build_advice_engine(tmp_path, reference_fund=True)
    try:
        run = engine.run_research(
            reference_request(),
            run_id="RUN-REFERENCE-ADVICE",
        )

        assert run.status == "completed", run.error
        assert run.current_stage == "advice_report"
        snapshot = store.get_snapshot(run.snapshot_id or "")
        assert snapshot.reference_fund_name == "测试参考基金"
        candidates = store.list_candidates(run.run_id)
        assert {item.owner for item in candidates} == {
            "portfolio_researcher_2",
            "portfolio_researcher_3",
        }
        stages = {(item.agent, item.stage) for item in store.list_audits(run.run_id)}
        assert ("portfolio_researcher_2", "simulation_2") in stages
        assert ("portfolio_researcher_3", "simulation_3") in stages
        assert ("portfolio_researcher_2", "discussion") in stages
        assert ("portfolio_researcher_3", "discussion") in stages
        assert ("risk_researcher", "pre_selection") in stages
        assert ("report_editor", "advice_report") in stages
        assert ("portfolio_researcher_1", "anchor_check") not in stages
        reports = store.list_reports(run.run_id)
        assert {item.report_type for item in reports} == {"advice_report"}
        assert "测试参考基金" in reports[0].markdown
        assert reports[0].attachments
        assert all(Path(path).exists() for path in reports[0].attachments)
        assert run.version_id is not None
        assert run.selected_candidate_id is not None
    finally:
        store.close()
