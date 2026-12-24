from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from typer.testing import CliRunner

from fund_shadow import cli
from fund_shadow.data import AKShareDataProvider, DataUnavailableError
from fund_shadow.demo import DemoFixtureDataProvider
from fund_shadow.rate_limit import SlidingWindowRateLimiter
from fund_shadow.schemas import DateWindow, TaskRequest


DAYS = [date(2024, 1, day) for day in range(1, 8)]
CLOSE = {day: 10.0 + index for index, day in enumerate(DAYS)}
NAV = {day: 1.0 + index * 0.01 for index, day in enumerate(DAYS)}


class Push2RateLimitError(ConnectionError):
    """模拟 AKShare 在东方财富 push2 限流时抛出的异常类型。"""


def date_range_frame(start_text: str, end_text: str) -> pd.DataFrame:
    start = datetime.strptime(start_text, "%Y%m%d").date()
    end = datetime.strptime(end_text, "%Y%m%d").date()
    days = [day for day in DAYS if start <= day <= end]
    return pd.DataFrame({"日期": days, "收盘": [CLOSE[day] for day in days]})


class LimitedEastMoneySinaOK:
    def __init__(self) -> None:
        self.eastmoney_calls: list[dict] = []
        self.sina_calls: list[dict] = []

    def stock_zh_a_hist_em(self, **kwargs):
        self.eastmoney_calls.append(kwargs)
        raise Push2RateLimitError("当前 IP 被临时限流")

    def stock_zh_a_hist_sina(self, **kwargs):
        self.sina_calls.append(kwargs)
        start = datetime.strptime(kwargs["start_date"], "%Y%m%d").date()
        end = datetime.strptime(kwargs["end_date"], "%Y%m%d").date()
        days = [day for day in DAYS if start <= day <= end]
        return pd.DataFrame({"date": days, "close": [CLOSE[day] for day in days]})


def test_endpoint_fallback_and_cooldown_skip_repeat_rate_limited_endpoint(
    tmp_path: Path,
):
    progress: list[str] = []
    fake = LimitedEastMoneySinaOK()
    provider = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        endpoint_cooldown_seconds=300,
        enable_baostock=False,
        progress_callback=progress.append,
    )
    provider._akshare = lambda: fake

    first = provider._get_stock_prices("000001", DAYS[0], DAYS[2])
    second = provider._get_stock_prices("600000", DAYS[0], DAYS[2])

    assert [bar.source for bar in first] == ["akshare.sina"] * 3
    assert [bar.source for bar in second] == ["akshare.sina"] * 3
    assert len(fake.eastmoney_calls) == 1
    assert len(fake.sina_calls) == 2
    assert all(call["adjust"] == "qfq" for call in fake.sina_calls)
    assert fake.sina_calls[0]["symbol"] == "sz000001"
    assert fake.sina_calls[1]["symbol"] == "sh600000"
    assert any("akshare.sina" in message for message in progress)
    assert provider._cooldown_remaining("eastmoney") > 0


def test_bse_920_codes_use_bj_prefix_for_sina_tencent_and_baostock(
    tmp_path: Path,
):
    fake = LimitedEastMoneySinaOK()
    provider = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        enable_baostock=False,
    )
    provider._akshare = lambda: fake

    rows = provider._get_stock_prices("920599", DAYS[0], DAYS[2])

    assert len(rows) == 3
    assert fake.sina_calls[0]["symbol"] == "bj920599"
    assert provider._market_symbol("920599") == "bj920599"
    assert provider._baostock_symbol("920599") == "bj.920599"
    assert provider._market_symbol("430047") == "bj430047"
    assert provider._market_symbol("900901") == "sh900901"
    assert provider._market_symbol("sh.600000") == "sh600000"
    assert provider._market_symbol("bj.920599") == "bj920599"
    assert provider._market_symbol("sh920599") == "bj920599"
    assert provider._market_symbol("920599.SH") == "bj920599"
    assert provider._baostock_symbol("sh920599") == "bj.920599"


def test_stock_cache_series_is_reused_and_sliced_across_windows(tmp_path: Path):
    calls: list[dict] = []

    class CountingAKShare:
        def stock_zh_a_hist_em(self, **kwargs):
            calls.append(kwargs)
            return date_range_frame(kwargs["start_date"], kwargs["end_date"])

    fake = CountingAKShare()
    provider = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        enable_baostock=False,
    )
    provider._akshare = lambda: fake

    full = provider._get_stock_prices("000001", DAYS[0], DAYS[2])
    narrower = provider._get_stock_prices("000001", DAYS[1], DAYS[2])
    assert len(full) == 3 and len(narrower) == 2
    assert len(calls) == 1

    extended = provider._get_stock_prices("000001", DAYS[0], DAYS[4])
    assert len(extended) == 5
    assert len(calls) == 2
    assert calls[1]["start_date"] == DAYS[0].strftime("%Y%m%d")
    assert calls[1]["end_date"] == DAYS[4].strftime("%Y%m%d")

    restored = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        enable_baostock=False,
    )
    restored._akshare = lambda: fake
    cached = restored._get_stock_prices("000001", DAYS[1], DAYS[3])
    assert len(cached) == 3
    assert len(calls) == 2


def test_fund_nav_cache_series_is_reused_across_windows(tmp_path: Path):
    calls: list[dict] = []

    class NavFake:
        def fund_open_fund_info_em(self, **kwargs):
            calls.append(kwargs)
            return pd.DataFrame({
                "净值日期": DAYS,
                "单位净值": [NAV[day] for day in DAYS],
            })

    fake = NavFake()
    provider = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        enable_baostock=False,
    )
    provider._akshare = lambda: fake

    first = provider._get_fund_nav("000039", DAYS[0], DAYS[2])
    second = provider._get_fund_nav("000039", DAYS[2], DAYS[4])

    assert [item.nav_date for item in first] == DAYS[:3]
    assert [item.nav_date for item in second] == DAYS[2:5]
    assert all(item.source == "akshare.eastmoney" for item in second)
    assert len(calls) == 1


def test_legacy_window_cache_is_migrated_without_network(tmp_path: Path):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    old_params = {
        "fund_code": "000039",
        "start": DAYS[0].isoformat(),
        "end": DAYS[2].isoformat(),
    }
    identity = json.dumps(
        {"endpoint": "fund_unit_nav", "params": old_params},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    legacy = {
        "endpoint": "fund_unit_nav",
        "params": old_params,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "data": [
            {
                "nav_date": day.isoformat(),
                "unit_nav": NAV[day],
                "adjusted_nav": None,
            }
            for day in DAYS[:3]
        ],
    }
    (cache_dir / f"fund_unit_nav-{digest}.json").write_text(
        json.dumps(legacy, ensure_ascii=False),
        encoding="utf-8",
    )
    # 另一个更新的旧缓存覆盖范围更窄，不应压过真正覆盖请求窗口的缓存。
    narrow_params = {
        "fund_code": "000039",
        "start": DAYS[1].isoformat(),
        "end": DAYS[3].isoformat(),
    }
    narrow_identity = json.dumps(
        {"endpoint": "fund_unit_nav", "params": narrow_params},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    narrow_digest = hashlib.sha256(narrow_identity.encode("utf-8")).hexdigest()
    (cache_dir / f"fund_unit_nav-{narrow_digest}.json").write_text(
        json.dumps(
            {
                "endpoint": "fund_unit_nav",
                "params": narrow_params,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "data": [
                    {
                        "nav_date": day.isoformat(),
                        "unit_nav": NAV[day],
                        "adjusted_nav": None,
                    }
                    for day in DAYS[1:4]
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    class NoNetwork:
        def fund_open_fund_info_em(self, **kwargs):
            raise AssertionError("迁移旧缓存后不应再访问网络")

    provider = AKShareDataProvider(
        cache_dir,
        request_interval_seconds=0,
        enable_baostock=False,
    )
    provider._akshare = lambda: NoNetwork()
    nav = provider._get_fund_nav("000039", DAYS[0], DAYS[2])
    assert [item.nav_date for item in nav] == DAYS[:3]
    assert [item.source for item in nav] == ["akshare.eastmoney"] * 3


class FakeBaoStockResult:
    def __init__(self, rows: list[list[str]]):
        self.error_code = "0"
        self.error_msg = ""
        self.fields = ["date", "close"]
        self._rows = iter(rows)
        self._current: list[str] | None = None

    def next(self) -> bool:
        try:
            self._current = next(self._rows)
        except StopIteration:
            return False
        return True

    def get_row_data(self) -> list[str]:
        assert self._current is not None
        return self._current


class FakeBaoStock:
    def __init__(self) -> None:
        self.queries: list[tuple[str, dict]] = []
        self.logins = 0
        self.logouts = 0

    def login(self):
        self.logins += 1
        return SimpleNamespace(error_code="0", error_msg="")

    def logout(self):
        self.logouts += 1

    def query_history_k_data_plus(self, code: str, fields: str, **kwargs):
        self.queries.append((code, kwargs))
        rows = [[day.isoformat(), str(CLOSE[day])] for day in DAYS[:4]]
        return FakeBaoStockResult(rows)


def test_baostock_fallback_when_all_akshare_endpoints_fail(tmp_path: Path):
    class AllLimitedAKShare:
        def stock_zh_a_hist_em(self, **kwargs):
            raise Push2RateLimitError("当前 IP 被临时限流")

    ak = AllLimitedAKShare()
    bs = FakeBaoStock()
    provider = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        kline_endpoints=["eastmoney"],
        enable_baostock=True,
    )
    provider._akshare = lambda: ak
    provider._baostock = lambda: bs

    bars = provider._get_stock_prices("600000", DAYS[0], DAYS[2])

    assert [item.source for item in bars] == ["baostock"] * 3
    assert all(item.adjusted for item in bars)
    assert bs.logins == 1 and bs.logouts == 1
    assert bs.queries[0][0] == "sh.600000"
    assert bs.queries[0][1]["adjustflag"] == "2"
    assert bs.queries[0][1]["frequency"] == "d"


def test_build_snapshot_records_provenance_when_fallback_source_is_used(
    tmp_path: Path,
):
    class FullFallbackFake(LimitedEastMoneySinaOK):
        def fund_open_fund_info_em(self, **kwargs):
            return pd.DataFrame({
                "净值日期": DAYS,
                "单位净值": [NAV[day] for day in DAYS],
            })

        def fund_portfolio_hold_em(self, **kwargs):
            return pd.DataFrame({
                "股票代码": ["000001"],
                "股票名称": ["测试股票"],
                "占净值比例": [12.5],
                "季度": ["2024年1季度股票投资明细"],
            })

        def fund_announcement_report_em(self, **kwargs):
            return pd.DataFrame({
                "公告标题": ["测试基金2024年第1季度报告"],
                "基金名称": ["测试基金"],
                "公告日期": [date(2024, 4, 19)],
                "报告ID": ["REPORT-Q1"],
            })

    fake = FullFallbackFake()
    provider = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        enable_baostock=False,
    )
    provider._akshare = lambda: fake
    request = TaskRequest(
        target_fund_code="000001",
        as_of=date(2024, 4, 20),
        fit_window=DateWindow(start=DAYS[0], end=DAYS[2]),
    )

    snapshot = provider.build_snapshot(request)

    assert snapshot.quality.eligible
    assert snapshot.source == "AKShare"
    assert all(bar.source == "akshare.sina" for bar in snapshot.stock_prices)
    assert all(item.source == "akshare.eastmoney" for item in snapshot.fund_nav)
    provenance = next(
        check for check in snapshot.quality.checks if check.name == "data_source_provenance"
    )
    assert "akshare.sina" in provenance.detail
    assert "前复权" in provenance.detail
    assert any("备用数据源" in warning for warning in snapshot.quality.warnings)


def test_sliding_window_rate_limiter_waits_and_counts():
    class FakeClock:
        def __init__(self) -> None:
            self.now = 0.0
            self.sleeps: list[float] = []

        def __call__(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.sleeps.append(seconds)
            self.now += seconds

    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(
        max_calls=2,
        window_seconds=60,
        clock=clock,
        sleeper=clock.sleep,
    )

    assert limiter.acquire() == 0.0
    assert limiter.acquire() == 0.0
    waited = limiter.acquire()

    assert waited == pytest.approx(60.0)
    assert clock.sleeps == [pytest.approx(60.0)]
    assert limiter.total_waits == 1
    assert limiter.stats["total_waits"] == 1


def test_cli_sync_prefetches_data_without_llm_or_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    provider = DemoFixtureDataProvider()
    provider.cache_dir = tmp_path / "cache"  # type: ignore[attr-defined]
    captured: list[TaskRequest] = []
    original_build = provider.build_snapshot

    def recording_build(request: TaskRequest):
        captured.append(request)
        return original_build(request)

    provider.build_snapshot = recording_build  # type: ignore[method-assign]
    monkeypatch.setattr(
        cli,
        "_build_data_provider",
        lambda work_dir, progress_callback=None: provider,
    )

    data_dir = tmp_path / "sync 数据"
    result = CliRunner().invoke(
        cli.app,
        [
            "sync",
            "--fund-code",
            "000039",
            "--as-of",
            "2026-12-18",
            "--data-dir",
            str(data_dir),
            "--work-dir",
            str(tmp_path / "sync 工作"),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "数据预取完成" in result.output
    assert captured and captured[0].target_fund_code == "000039"
    assert not (data_dir / "fund_shadow.db").exists()
