from __future__ import annotations

import math
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from fund_shadow.data import AKShareDataProvider, DataUnavailableError
from fund_shadow.quant import DeterministicQuantEngine
from fund_shadow.sandbox import SandboxError, SandboxTimeoutError, SubprocessSandbox
from fund_shadow.schemas import (
    DailyMonitorMetrics,
    DateWindow,
    FundNav,
    PortfolioCandidate,
    PortfolioMetrics,
    PortfolioVersion,
    PriceBar,
    TaskRequest,
)

DAYS = [date(2024, 1, day) for day in range(1, 8)]
AAA = [100.0, 110.0, 121.0, 133.1, 106.48, 117.128, 128.8408]
BBB = [200.0, 202.0, 198.0, 205.0, 205.0, 209.0, 210.0]
NAV = [1.0, 1.04, 1.071, 1.11, 1.02, 1.08, 1.13]


def make_snapshot():
    from fund_shadow.schemas import DataQuality

    prices = [
        PriceBar(symbol=symbol, trade_date=day, close=value)
        for symbol, values in (("AAA", AAA), ("BBB", BBB))
        for day, value in zip(DAYS, values)
    ]
    return TaskRequest(
        target_fund_code="FUND",
        as_of=DAYS[-1],
        fit_window=DateWindow(start=DAYS[0], end=DAYS[4]),
        validation_window=DateWindow(start=DAYS[5], end=DAYS[6]),
    ), prices, NAV


def snapshot_object():
    from fund_shadow.schemas import DataQuality, Snapshot

    request, prices, nav_values = make_snapshot()
    return Snapshot(
        task_mode="fund_shadow",
        target_fund_code="FUND",
        as_of=request.as_of,
        fit_window=request.fit_window,
        validation_window=request.validation_window,
        stock_prices=prices,
        fund_nav=[FundNav(nav_date=day, unit_nav=value) for day, value in zip(DAYS, nav_values)],
        quality=DataQuality(eligible=True, coverage=1.0),
    )


def independent_evaluation():
    weights = {"AAA": 0.6, "BBB": 0.2}
    cash = 0.2
    portfolio = [
        cash + sum(weight * values[index] / values[0] for (symbol, weight), values in zip(weights.items(), (AAA, BBB)))
        for index in range(len(DAYS))
    ]
    shadow = [portfolio[index] / portfolio[index - 1] - 1 for index in range(1, len(DAYS))]
    fund = [NAV[index] / NAV[index - 1] - 1 for index in range(1, len(DAYS))]
    fit = list(range(0, 4))
    validation = list(range(5, 6))
    residual = [shadow[index] - fund[index] for index in fit]
    mean_fund = sum(fund[index] for index in fit) / len(fit)
    sse = sum(value * value for value in residual)
    sst = sum((fund[index] - mean_fund) ** 2 for index in fit)
    mean_residual = sum(residual) / len(residual)
    variance = sum((value - mean_residual) ** 2 for value in residual) / (len(residual) - 1)
    drawdown = min(value / max(portfolio[: index + 1]) - 1 for index, value in enumerate(portfolio))
    return {
        "fit_rmse": math.sqrt(sse / len(fit)),
        "validation_rmse": math.sqrt(sum((shadow[index] - fund[index]) ** 2 for index in validation) / len(validation)),
        "tracking_error": math.sqrt(variance * 252),
        "r_squared": 1 - sse / sst,
        "max_drawdown": drawdown,
        "fit_return": math.prod(1 + shadow[index] for index in fit) - 1,
        "validation_return": math.prod(1 + shadow[index] for index in validation) - 1,
    }


def test_candidate_metrics_are_computed_in_real_subprocess(tmp_path: Path):
    engine = DeterministicQuantEngine(SubprocessSandbox(tmp_path / "sandbox"))
    candidate = PortfolioCandidate(
        candidate_id="CAND-1",
        task_mode="fund_shadow",
        stock_weights={"AAA": 0.6, "BBB": 0.2},
        cash_weight=0.2,
        rationale="明确构造的测试权重",
    )
    metrics = engine.evaluate_candidate(snapshot_object(), candidate)
    expected = independent_evaluation()
    for name, value in expected.items():
        assert getattr(metrics, name) == pytest.approx(value, rel=1e-11, abs=1e-12)
    assert metrics.coverage == 1.0
    assert metrics.observation_count == 4
    assert metrics.max_stock_weight == 0.6
    assert metrics.turnover == 0.0


def test_portfolio_build_without_fund_keeps_only_applicable_metrics(tmp_path: Path):
    snapshot = snapshot_object()
    snapshot.task_mode = "portfolio_build"
    snapshot.target_fund_code = None
    snapshot.fund_nav = []
    candidate = PortfolioCandidate(
        candidate_id="CAND-PORTFOLIO",
        task_mode="portfolio_build",
        stock_weights={"AAA": 0.8},
        cash_weight=0.2,
        rationale="无目标基金的测试组合",
    )
    engine = DeterministicQuantEngine(SubprocessSandbox(tmp_path / "sandbox"))
    metrics = engine.evaluate_candidate(snapshot, candidate)
    assert metrics.fit_rmse is None
    assert metrics.validation_rmse is None
    assert metrics.tracking_error is None
    assert metrics.r_squared is None
    assert metrics.fit_return is not None
    assert metrics.max_drawdown is not None
    assert metrics.coverage == 1.0


def make_version(**changes):
    values = {
        "version_id": "VER-TEST",
        "run_id": "RUN-TEST",
        "snapshot_id": "SNAP-TEST",
        "candidate_id": "CAND-TEST",
        "frozen_at": datetime(2024, 1, 1, tzinfo=timezone.utc),
        "as_of": DAYS[0],
        "stock_weights": {"AAA": 0.5},
        "proxy_weights": {"BBB": 0.3},
        "cash_weight": 0.2,
        "metrics": PortfolioMetrics(),
        "fit_window": DateWindow(start=DAYS[0], end=DAYS[4]),
        "monitor_start": DAYS[0],
        "residual_threshold": 0.01,
        "cumulative_threshold": 1.0,
    }
    values.update(changes)
    return PortfolioVersion(**values)


def monitor_inputs():
    prices = [
        PriceBar(symbol=symbol, trade_date=day, close=value)
        for symbol, values in (("AAA", AAA), ("BBB", BBB))
        for day, value in zip(DAYS[:4], values[:4])
    ]
    nav = [FundNav(nav_date=day, unit_nav=value) for day, value in zip(DAYS[:4], [1.0, 1.01, 1.02, 1.03])]
    return prices, nav


def test_daily_buy_and_hold_residual_contributions_and_previous_chain(tmp_path: Path):
    engine = DeterministicQuantEngine(SubprocessSandbox(tmp_path / "sandbox"))
    prices, nav = monitor_inputs()
    result = engine.calculate_daily_residual(make_version(), prices[:12], nav[:3], monitor_date=DAYS[2])

    previous_shadow = 0.2 + 0.5 * AAA[1] / AAA[0] + 0.3 * BBB[1] / BBB[0]
    shadow = 0.2 + 0.5 * AAA[2] / AAA[0] + 0.3 * BBB[2] / BBB[0]
    expected_shadow_return = shadow / previous_shadow - 1
    expected_fund_return = 1.02 / 1.01 - 1
    assert result.shadow_nav == pytest.approx(shadow)
    assert result.previous_shadow_nav == pytest.approx(previous_shadow)
    assert result.shadow_return == pytest.approx(expected_shadow_return)
    assert result.fund_return == pytest.approx(expected_fund_return)
    assert result.residual == pytest.approx(expected_shadow_return - expected_fund_return)
    assert result.cumulative_residual == pytest.approx(result.residual)
    assert result.contributions["AAA"] == pytest.approx(0.5 * (AAA[2] - AAA[1]) / AAA[0] / previous_shadow)
    assert result.contributions["BBB"] == pytest.approx(0.3 * (BBB[2] - BBB[1]) / BBB[0] / previous_shadow)
    assert result.contributions["cash"] == 0.0
    assert sum(result.contributions.values()) == pytest.approx(result.shadow_return)
    assert result.alert_level == "watch"

    second = engine.calculate_daily_residual(
        make_version(), prices, nav, previous=result, monitor_date=DAYS[3]
    )
    assert second.previous_date == DAYS[2]
    assert second.cumulative_residual == pytest.approx(result.cumulative_residual + second.residual)


def test_daily_missing_monitor_date_is_explicit_error(tmp_path: Path):
    engine = DeterministicQuantEngine(SubprocessSandbox(tmp_path / "sandbox"))
    prices, nav = monitor_inputs()
    with pytest.raises(SandboxError, match="缺少基金或加权资产行情"):
        engine.calculate_daily_residual(
            make_version(), prices[:12], nav[:3], monitor_date=date(2024, 1, 9)
        )


def test_subprocess_json_entry_cwd_and_environment_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LLM_API_KEY", "must-not-leak")
    monkeypatch.setenv("REFRESH_TOKEN", "must-not-leak")
    monkeypatch.setenv("DATABASE_SECRET", "must-not-leak")
    monkeypatch.setenv("INNOCENT_CUSTOM", "not-part-of-clean-environment")
    sandbox = SubprocessSandbox(tmp_path / "isolated")
    script = """
import json
import os

def run(input_data):
    print('script stdout must not corrupt the protocol')
    return {
        'received': input_data['value'],
        'cwd': os.path.realpath(os.getcwd()),
        'environment': dict(os.environ),
    }
"""
    result = sandbox.execute(script, {"value": 42})
    assert result["received"] == 42
    assert Path(result["cwd"]) == sandbox.work_dir
    assert "LLM_API_KEY" not in result["environment"]
    assert "REFRESH_TOKEN" not in result["environment"]
    assert "DATABASE_SECRET" not in result["environment"]
    assert "INNOCENT_CUSTOM" not in result["environment"]
    assert "must-not-leak" not in str(result)


def test_subprocess_timeout_kills_child(tmp_path: Path):
    sandbox = SubprocessSandbox(tmp_path / "timeout", timeout_seconds=5)
    with pytest.raises(SandboxTimeoutError):
        sandbox.execute(
            "import time\ndef run(input_data):\n    time.sleep(10)\n    return {'done': True}",
            {},
            timeout_seconds=0.15,
        )


class FakeAKShare:
    def __init__(self):
        self.stock_calls = []
        self.fail = False

    def stock_zh_a_hist_em(self, **kwargs):
        self.stock_calls.append(kwargs)
        if self.fail:
            raise ConnectionError("测试网络中断")
        return pd.DataFrame({"日期": DAYS[:3], "收盘": AAA[:3]})

    def fund_open_fund_info_em(self, **kwargs):
        return pd.DataFrame({"净值日期": DAYS[:3], "单位净值": NAV[:3]})

    def fund_portfolio_hold_em(self, **kwargs):
        return pd.DataFrame({
            "股票代码": ["AAA", "AAA"],
            "股票名称": ["测试股票", "测试股票"],
            "占净值比例": [12.5, 15.0],
            "季度": ["2024年1季度股票投资明细", "2024年2季度股票投资明细"],
        })

    def fund_announcement_report_em(self, **kwargs):
        return pd.DataFrame({
            "公告标题": ["测试基金2024年第1季度报告", "测试基金2024年第2季度报告"],
            "基金名称": ["测试基金", "测试基金"],
            "公告日期": [date(2024, 4, 19), date(2024, 7, 20)],
            "报告ID": ["REPORT-Q1", "REPORT-Q2"],
        })


def test_akshare_qfq_point_in_time_and_persistent_snapshot_mapping(tmp_path: Path):
    provider = AKShareDataProvider(tmp_path / "cache", request_interval_seconds=0)
    fake = FakeAKShare()
    provider._akshare = lambda: fake
    request = TaskRequest(
        target_fund_code="FUND",
        as_of=date(2024, 4, 20),
        fit_window=DateWindow(start=DAYS[0], end=DAYS[2]),
    )
    snapshot = provider.build_snapshot(request)
    assert len(snapshot.holdings) == 1
    assert snapshot.holdings[0].availability_date == date(2024, 4, 19)
    assert snapshot.holdings[0].report_id == "REPORT-Q1"
    assert all(call["adjust"] == "qfq" and call["period"] == "daily" for call in fake.stock_calls)
    assert provider._extract_fund_code(make_version(snapshot_id=snapshot.snapshot_id)) == "FUND"
    restored = AKShareDataProvider(tmp_path / "cache", request_interval_seconds=0)
    assert restored._extract_fund_code(make_version(snapshot_id=snapshot.snapshot_id)) == "FUND"


def test_akshare_network_failure_uses_only_existing_stale_cache(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    provider = AKShareDataProvider(tmp_path / "cache", cache_hours=0, request_interval_seconds=0)
    fake = FakeAKShare()
    provider._akshare = lambda: fake
    expected = provider._get_stock_prices("AAA", DAYS[0], DAYS[2])
    fake.fail = True
    with caplog.at_level("WARNING"):
        actual = provider._get_stock_prices("AAA", DAYS[0], DAYS[2])
    assert actual == expected
    assert "显式降级" in caplog.text

    empty = AKShareDataProvider(tmp_path / "empty", cache_hours=0, request_interval_seconds=0)
    empty._akshare = lambda: fake
    with pytest.raises(DataUnavailableError, match="没有可用缓存"):
        empty._get_stock_prices("AAA", DAYS[0], DAYS[2])


def test_akshare_uses_only_latest_available_disclosure(tmp_path: Path):
    provider = AKShareDataProvider(tmp_path / "cache", request_interval_seconds=0)
    fake = FakeAKShare()
    provider._akshare = lambda: fake
    request = TaskRequest(
        target_fund_code="FUND",
        as_of=date(2024, 7, 21),
        fit_window=DateWindow(start=DAYS[0], end=DAYS[2]),
    )

    snapshot = provider.build_snapshot(request)

    assert len(snapshot.holdings) == 1
    assert snapshot.holdings[0].report_id == "REPORT-Q2"
    assert snapshot.holdings[0].weight == pytest.approx(0.15)
    assert len(fake.stock_calls) == 1


def test_akshare_explicit_rate_limit_is_not_retried(tmp_path: Path):
    class Push2RateLimitError(ConnectionError):
        """模拟 AKShare 的明确限流异常类型。"""

    class LimitedAKShare(FakeAKShare):
        def stock_zh_a_hist_em(self, **kwargs):
            self.stock_calls.append(kwargs)
            raise Push2RateLimitError("当前 IP 被临时限流")

    fake = LimitedAKShare()
    provider = AKShareDataProvider(tmp_path / "rate-limit", request_interval_seconds=0)
    provider._akshare = lambda: fake

    with pytest.raises(DataUnavailableError, match="临时限流"):
        provider._get_stock_prices("AAA", DAYS[0], DAYS[2])

    assert len(fake.stock_calls) == 1


def test_akshare_request_interval_applies_only_before_network_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    sleeps = []
    monkeypatch.setattr("fund_shadow.data.time.sleep", sleeps.append)
    fake = FakeAKShare()
    provider = AKShareDataProvider(tmp_path / "interval", request_interval_seconds=0.05)
    provider._akshare = lambda: fake

    provider._get_stock_prices("AAA", DAYS[0], DAYS[2])
    provider._get_stock_prices("BBB", DAYS[0], DAYS[2])
    provider._get_stock_prices("AAA", DAYS[0], DAYS[2])

    assert len(sleeps) == 1
    assert 0 < sleeps[0] <= 0.05
    assert [item["symbol"] for item in fake.stock_calls] == ["AAA", "BBB"]


def test_akshare_resume_reuses_completed_symbol_cache_after_rate_limit(tmp_path: Path):
    class Push2RateLimitError(ConnectionError):
        """模拟第二轮运行前的明确限流。"""

    class ResumableAKShare(FakeAKShare):
        def __init__(self):
            super().__init__()
            self.limit_bbb = True

        def stock_zh_a_hist_em(self, **kwargs):
            if kwargs["symbol"] == "BBB" and self.limit_bbb:
                self.stock_calls.append(kwargs)
                raise Push2RateLimitError("BBB 获取时临时限流")
            return super().stock_zh_a_hist_em(**kwargs)

    fake = ResumableAKShare()
    provider = AKShareDataProvider(tmp_path / "resume", request_interval_seconds=0)
    provider._akshare = lambda: fake
    provider._get_stock_prices("AAA", DAYS[0], DAYS[2])
    with pytest.raises(DataUnavailableError, match="BBB"):
        provider._get_stock_prices("BBB", DAYS[0], DAYS[2])

    fake.limit_bbb = False
    resumed_provider = AKShareDataProvider(tmp_path / "resume", request_interval_seconds=0)
    resumed_provider._akshare = lambda: fake
    cached = resumed_provider._get_stock_prices("AAA", DAYS[0], DAYS[2])
    recovered = resumed_provider._get_stock_prices("BBB", DAYS[0], DAYS[2])

    assert len(cached) == len(DAYS[:3])
    assert len(recovered) == len(DAYS[:3])
    assert [item["symbol"] for item in fake.stock_calls] == ["AAA", "BBB", "BBB"]
