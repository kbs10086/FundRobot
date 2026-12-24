from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from fund_shadow.data import AKShareDataProvider, DataUnavailableError
from fund_shadow.factor_tools import _condition_value, _normalize_percent_metric
from fund_shadow.schemas import DataQuality, DataRequest, DateWindow, Snapshot


AS_OF = date(2026, 12, 18)
FIT_WINDOW = DateWindow(start=date(2026, 9, 20), end=date(2026, 11, 18))
VALIDATION_WINDOW = DateWindow(start=date(2026, 11, 19), end=AS_OF)
LOOKBACK_WINDOW = DateWindow(start=date(2026, 11, 1), end=AS_OF)


class Push2RateLimitError(ConnectionError):
    pass


def make_provider(
    tmp_path: Path,
    fake: Any,
    **kwargs: Any,
) -> AKShareDataProvider:
    provider = AKShareDataProvider(
        tmp_path / "cache",
        request_interval_seconds=0,
        enable_baostock=False,
        sleeper=lambda _: None,
        **kwargs,
    )
    provider._akshare = lambda: fake  # type: ignore[method-assign]
    return provider


def make_snapshot(
    *,
    user_universe: tuple[str, ...] = ("600000",),
    stock_industries: dict[str, str] | None = None,
    stock_prices: list[Any] | None = None,
    benchmark_index_code: str | None = "000905",
    benchmark_index_name: str | None = "中证500",
    benchmark_index_is_default: bool = True,
    benchmark_index_reason: str | None = "未指定基金，按规则默认使用中证500",
    benchmark_index_prices: list[Any] | None = None,
    reference_fund_code: str | None = None,
    reference_fund_name: str | None = None,
    target_fund_code: str | None = None,
    fund_nav: list[Any] | None = None,
    lookback_window: DateWindow | None = None,
) -> Snapshot:
    return Snapshot(
        task_mode="fund_shadow" if target_fund_code else "portfolio_build",
        target_fund_code=target_fund_code,
        reference_fund_code=reference_fund_code,
        reference_fund_name=reference_fund_name,
        user_universe=list(user_universe),
        as_of=AS_OF,
        fit_window=FIT_WINDOW,
        validation_window=VALIDATION_WINDOW,
        lookback_window=lookback_window or LOOKBACK_WINDOW,
        benchmark_index_code=benchmark_index_code,
        benchmark_index_name=benchmark_index_name,
        benchmark_index_is_default=benchmark_index_is_default,
        benchmark_index_reason=benchmark_index_reason,
        benchmark_index_prices=list(benchmark_index_prices or []),
        stock_prices=list(stock_prices or []),
        stock_industries=dict(stock_industries or {}),
        fund_nav=list(fund_nav or []),
        quality=DataQuality(eligible=True, coverage=1.0),
    )


def business_days(start: date, end: date) -> list[date]:
    return list(pd.bdate_range(start=start, end=end).date)


def kline_frame(start_text: str, end_text: str) -> pd.DataFrame:
    start = pd.to_datetime(start_text).date()
    end = pd.to_datetime(end_text).date()
    days = business_days(start, end)
    return pd.DataFrame(
        {
            "日期": days,
            "收盘": [10.0 + index * 0.01 for index in range(len(days))],
        }
    )


# ---------------------------------------------------------------------------
# 基金跟踪指数识别与默认中证500
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tracking_index",
    ["该基金无跟踪标的", "无跟踪指数", "--", "不跟踪指数", "暂无"],
)
def test_hybrid_benchmark_never_becomes_tracking_index(tracking_index: str):
    code, name, is_default, reason = AKShareDataProvider._resolve_benchmark_index(
        fund_type="混合型-偏股",
        fund_benchmark="75%×沪深300指数+25%×中证全债指数",
        tracking_index=tracking_index,
        fund_name="农银高增长混合",
    )

    assert (code, name, is_default) == ("000905", "中证500", True)
    assert "不等同于跟踪标的" in reason
    assert "默认使用中证500" in reason
    assert "披露跟踪标的" not in reason


def test_benchmark_default_without_any_fund_has_explicit_reason():
    code, name, is_default, reason = AKShareDataProvider._resolve_benchmark_index(
        fund_type=None,
        fund_benchmark=None,
        tracking_index=None,
        fund_name=None,
    )

    assert (code, name, is_default) == ("000905", "中证500", True)
    assert reason == "未指定基金，按规则默认使用中证500"

    placeholders = AKShareDataProvider._resolve_benchmark_index(
        fund_type="--",
        fund_benchmark="暂无",
        tracking_index="该基金无跟踪标的",
        fund_name="",
    )
    assert placeholders[:3] == ("000905", "中证500", True)
    assert "未指定基金" in placeholders[3]


def test_index_funds_use_tracking_target_first_and_ignore_benchmark_when_unknown():
    explicit = AKShareDataProvider._resolve_benchmark_index(
        fund_type="指数型-股票",
        fund_benchmark="沪深300指数收益率",
        tracking_index="中证1000",
        fund_name="测试中证1000ETF",
    )
    assert explicit[:3] == ("000852", "中证1000", False)
    assert "中证1000" in explicit[3]

    star50 = AKShareDataProvider._resolve_benchmark_index(
        fund_type="指数型-股票",
        fund_benchmark="上证科创板50成份指数收益率",
        tracking_index="上证科创板50成份指数",
        fund_name="华夏上证科创板50成份ETF",
    )
    assert star50[:3] == ("000688", "科创50", False)

    unknown_tracking = AKShareDataProvider._resolve_benchmark_index(
        fund_type="指数型-股票",
        fund_benchmark="沪深300指数收益率",
        tracking_index="国证2000指数",
        fund_name="测试ETF",
    )
    assert unknown_tracking[:3] == ("000905", "中证500", True)
    assert "无法映射" in unknown_tracking[3]
    assert "国证2000" in unknown_tracking[3]

    placeholder_tracking = AKShareDataProvider._resolve_benchmark_index(
        fund_type="指数型-股票",
        fund_benchmark="沪深300指数收益率",
        tracking_index="该基金无跟踪标的",
        fund_name="测试沪深300ETF",
    )
    assert placeholder_tracking[:3] == ("000300", "沪深300", False)
    assert "业绩比较基准" in placeholder_tracking[3]


def test_index_matching_prefers_earliest_name_and_handles_codes_and_aliases():
    assert AKShareDataProvider._match_index(
        "中证500指数收益率×70%+中证1000指数收益率×30%"
    ) == ("000905", "中证500")
    assert AKShareDataProvider._match_index(
        "中证1000指数收益率×70%+中证500指数收益率×30%"
    ) == ("000852", "中证1000")
    assert AKShareDataProvider._match_index("中证A500指数") == ("000510", "中证A500")
    assert AKShareDataProvider._match_index("中证1000") == ("000852", "中证1000")
    assert AKShareDataProvider._match_index("中证100") == ("000903", "中证100")
    assert AKShareDataProvider._match_index("399006") == ("399006", "创业板指")
    assert AKShareDataProvider._match_index("000905") == ("000905", "中证500")
    assert AKShareDataProvider._match_index("国证2000") is None


class ProfileFake:
    def __init__(
        self,
        *,
        benchmark: str,
        tracking: str,
        xq_benchmark: str | None = None,
        xq_tracking: str | None = None,
    ) -> None:
        self.benchmark = benchmark
        self.tracking = tracking
        self.xq_benchmark = xq_benchmark
        self.xq_tracking = xq_tracking

    def fund_overview_em(self, **kwargs: Any) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "基金简称": "农银高增长混合",
                    "基金类型": "混合型-偏股",
                    "业绩比较基准": self.benchmark,
                    "跟踪标的": self.tracking,
                }
            ]
        )

    def fund_individual_basic_info_xq(self, **kwargs: Any) -> pd.DataFrame:
        items: list[str] = ["基金简称", "基金类型", "投资策略", "投资目标"]
        values: list[str | None] = [
            "农银高增长混合",
            "混合型-偏股",
            "自下而上精选个股",
            "长期稳健增值",
        ]
        if self.xq_benchmark is not None:
            items.append("业绩比较基准")
            values.append(self.xq_benchmark)
        if self.xq_tracking is not None:
            items.append("跟踪标的")
            values.append(self.xq_tracking)
        return pd.DataFrame({"item": items, "value": values})


def test_fund_profile_cleans_no_tracking_placeholder_and_uses_xq_fallback(
    tmp_path: Path,
):
    fake = ProfileFake(
        benchmark="75%×沪深300指数+25%×中证全债指数",
        tracking="该基金无跟踪标的",
    )
    provider = make_provider(tmp_path, fake)

    profile = provider._get_fund_profile("000039")

    assert profile["fund_benchmark"] == "75%×沪深300指数+25%×中证全债指数"
    assert profile.get("tracking_index") is None
    assert provider._resolve_benchmark_index(
        fund_type=profile.get("fund_type"),
        fund_benchmark=profile.get("fund_benchmark"),
        tracking_index=profile.get("tracking_index"),
        fund_name=profile.get("fund_name"),
    )[:3] == ("000905", "中证500", True)

    # 概况里的“--”占位应被清洗，并允许雪球字段回填真实基准与跟踪标的。
    fallback_fake = ProfileFake(
        benchmark="--",
        tracking="--",
        xq_benchmark="沪深300指数收益率",
        xq_tracking="沪深300指数",
    )
    fallback_provider = make_provider(tmp_path / "xq", fallback_fake)
    fallback_profile = fallback_provider._get_fund_profile("000961")
    assert fallback_profile["fund_benchmark"] == "沪深300指数收益率"
    assert fallback_profile["tracking_index"] == "沪深300指数"
    assert fallback_provider._resolve_benchmark_index(
        fund_type=fallback_profile.get("fund_type"),
        fund_benchmark=fallback_profile.get("fund_benchmark"),
        tracking_index=fallback_profile.get("tracking_index"),
        fund_name=fallback_profile.get("fund_name"),
    )[:3] == ("000300", "沪深300", False)

    resolved = fallback_provider.resolve_public_fund("000961")
    assert resolved["tracking_index"] == "沪深300指数"


# ---------------------------------------------------------------------------
# 默认股票池
# ---------------------------------------------------------------------------


def test_default_universe_prefers_env_override_and_reports_invalid_items(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv(
        "FUND_SHADOW_DEFAULT_UNIVERSE",
        "600000, 000001，600000,bad-code",
    )

    class NoNetwork:
        def index_stock_cons_csindex(self, **kwargs: Any):
            raise AssertionError("环境变量已提供股票池，不应访问网络")

    provider = make_provider(tmp_path, NoNetwork())
    universe = provider._get_default_universe(AS_OF)

    assert universe == ["600000", "000001"]
    assert any("FUND_SHADOW_DEFAULT_UNIVERSE" in item for item in provider._warnings)
    assert any("忽略了 1 个非 6 位股票代码项" in item for item in provider._warnings)
    assert any("bad-code" in item for item in provider._warnings)


def test_invalid_env_falls_back_to_csi300_with_explicit_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("FUND_SHADOW_DEFAULT_UNIVERSE", "bad,12345")
    monkeypatch.setenv("FUND_SHADOW_DEFAULT_UNIVERSE_SIZE", "2")

    class Fake:
        def index_stock_cons_csindex(self, **kwargs: Any) -> pd.DataFrame:
            return pd.DataFrame({"成分券代码": ["600000", "600036", "000001"]})

    provider = make_provider(tmp_path, Fake())
    assert provider._get_default_universe(AS_OF) == ["600000", "600036"]
    assert any("回退到沪深300成分股" in item for item in provider._warnings)
    assert any(
        "成分股为当前列表而非 as_of 历史时点" in item
        for item in provider._warnings
    )


def test_default_universe_supports_sina_and_weight_constituent_schemas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("FUND_SHADOW_DEFAULT_UNIVERSE", raising=False)
    monkeypatch.setenv("FUND_SHADOW_DEFAULT_UNIVERSE_SIZE", "2")

    class SinaOldFake:
        def index_stock_cons(self, **kwargs: Any) -> pd.DataFrame:
            assert kwargs["symbol"] == "000300"
            return pd.DataFrame(
                {
                    "品种代码": ["600000", "000001"],
                    "品种名称": ["浦发银行", "平安银行"],
                }
            )

    provider = make_provider(tmp_path / "sina-old", SinaOldFake())
    assert provider._get_default_universe(AS_OF) == ["600000", "000001"]

    class SinaNewFake:
        def index_stock_cons_sina(self, **kwargs: Any) -> pd.DataFrame:
            return pd.DataFrame(
                {
                    "symbol": ["sh600000", "sz000001"],
                    "name": ["浦发银行", "平安银行"],
                }
            )

    provider_new = make_provider(tmp_path / "sina-new", SinaNewFake())
    assert provider_new._get_default_universe(AS_OF) == ["600000", "000001"]

    class WeightFake:
        def index_stock_cons_weight_csindex(self, **kwargs: Any) -> pd.DataFrame:
            return pd.DataFrame(
                {
                    "指数代码": ["000300", "000300"],
                    "成分券代码": ["600036", "000002"],
                }
            )

    provider_weight = make_provider(tmp_path / "weight", WeightFake())
    assert provider_weight._get_default_universe(AS_OF) == ["600036", "000002"]


def test_default_universe_failure_is_explicit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("FUND_SHADOW_DEFAULT_UNIVERSE", raising=False)
    provider = make_provider(tmp_path, object())

    with pytest.raises(DataUnavailableError) as excinfo:
        provider._get_default_universe(AS_OF)

    message = str(excinfo.value)
    assert "无法取得默认沪深300成分股" in message
    assert "当前 AKShare 版本不支持 index_stock_cons_csindex" in message
    assert "FUND_SHADOW_DEFAULT_UNIVERSE" in message


# ---------------------------------------------------------------------------
# 指数行情：新 AKShare 接口兼容、来源、PIT、重复日期、降级
# ---------------------------------------------------------------------------


class NewIndexFake:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def index_zh_hist_em(self, **kwargs: Any) -> pd.DataFrame:
        self.calls.append(kwargs)
        start = pd.to_datetime(kwargs["start_date"]).date()
        end = pd.to_datetime(kwargs["end_date"]).date()
        days = business_days(start, end)
        # 伪造一两条窗口外/未来日期，验证本地日期过滤。
        days = [date(2026, 10, 31)] + days + [date(2026, 12, 21)]
        return pd.DataFrame(
            {
                "日期": days,
                "收盘": [100.0 + index for index in range(len(days))],
            }
        )


def test_index_prices_supports_new_akshare_api_cache_and_pit(tmp_path: Path):
    fake = NewIndexFake()
    provider = make_provider(tmp_path, fake)

    bars = provider._get_index_prices(
        "000905",
        "中证500",
        date(2026, 12, 1),
        AS_OF,
    )
    again = provider._get_index_prices(
        "000905",
        "中证500",
        date(2026, 12, 1),
        AS_OF,
    )

    assert bars == again
    assert bars
    assert {bar.source for bar in bars} == {"akshare.eastmoney"}
    assert all(date(2026, 12, 1) <= bar.trade_date <= AS_OF for bar in bars)
    assert all(bar.index_code == "000905" and bar.index_name == "中证500" for bar in bars)
    assert fake.calls and all(call["symbol"] == "000905" for call in fake.calls)
    assert len(fake.calls) == 1  # 同一窗口缓存命中，不重复请求
    # 正常 eastmoney 路径无需降级告警。
    assert not any("来源为" in item for item in provider._warnings)


def test_index_prices_resolve_index_name_and_reject_unknown_name(tmp_path: Path):
    class NameFake:
        def __init__(self) -> None:
            self.symbols: list[str] = []

        def index_zh_a_hist(self, **kwargs: Any) -> pd.DataFrame:
            self.symbols.append(kwargs["symbol"])
            start = pd.to_datetime(kwargs["start_date"]).date()
            end = pd.to_datetime(kwargs["end_date"]).date()
            days = business_days(start, end)
            return pd.DataFrame(
                {"日期": days, "收盘": [3000.0 + index for index in range(len(days))]}
            )

    fake = NameFake()
    provider = make_provider(tmp_path, fake)

    bars = provider._get_index_prices(
        "沪深300",
        "",
        date(2026, 12, 1),
        AS_OF,
    )
    assert {bar.index_code for bar in bars} == {"000300"}
    assert {bar.index_name for bar in bars} == {"沪深300"}
    assert fake.symbols == ["000300"]

    # 代码与名称冲突时，以代码对应规范名称为准。
    mismatched = provider._get_index_prices(
        "000905",
        "沪深300",
        date(2026, 12, 1),
        AS_OF,
    )
    assert {bar.index_code for bar in mismatched} == {"000905"}
    assert {bar.index_name for bar in mismatched} == {"中证500"}

    with pytest.raises(DataUnavailableError, match="无法识别"):
        provider._get_index_prices(
            "不存在的指数",
            "",
            date(2026, 12, 1),
            AS_OF,
        )

    with pytest.raises(DataUnavailableError, match="窗口无效"):
        provider._get_index_prices(
            "000905",
            "中证500",
            date(2026, 12, 18),
            date(2026, 12, 1),
        )


def test_index_prices_fallback_skips_rate_limited_source_and_cools_down(
    tmp_path: Path,
):
    class FallbackFake:
        def __init__(self) -> None:
            self.eastmoney_hist_calls = 0
            self.eastmoney_daily_calls = 0
            self.sina_calls = 0

        def index_zh_hist_em(self, **kwargs: Any) -> pd.DataFrame:
            self.eastmoney_hist_calls += 1
            raise Push2RateLimitError("当前 IP 被临时限流")

        def index_zh_daily_em(self, **kwargs: Any) -> pd.DataFrame:
            self.eastmoney_daily_calls += 1
            raise AssertionError("同源限流后不应继续请求东方财富日线接口")

        def index_zh_daily_sina(self, **kwargs: Any) -> pd.DataFrame:
            self.sina_calls += 1
            assert kwargs["symbol"] == "sh000905"
            days = business_days(date(2026, 10, 1), date(2026, 12, 21))
            return pd.DataFrame(
                {
                    "date": days,
                    "close": [6000.0 + index for index in range(len(days))],
                }
            )

    fake = FallbackFake()
    provider = make_provider(
        tmp_path,
        fake,
        endpoint_cooldown_seconds=300,
    )

    bars = provider._get_index_prices(
        "000905",
        "中证500",
        date(2026, 11, 1),
        AS_OF,
    )
    assert bars
    assert {bar.source for bar in bars} == {"akshare.sina"}
    assert all(bar.trade_date <= AS_OF for bar in bars)
    assert fake.eastmoney_hist_calls == 1
    assert fake.eastmoney_daily_calls == 0
    assert fake.sina_calls == 1
    assert any(
        "基准指数 000905 行情来源为 akshare.sina" in item
        for item in provider._warnings
    )
    assert provider._cooldown_remaining("index_eastmoney") > 0

    # 另一个窗口应直接跳过冷却中的东财，不再浪费时间/触发限流。
    bars2 = provider._get_index_prices(
        "000905",
        "中证500",
        date(2026, 11, 15),
        AS_OF,
    )
    assert bars2
    assert fake.eastmoney_hist_calls == 1
    assert fake.eastmoney_daily_calls == 0
    assert fake.sina_calls == 2


def test_index_prices_duplicate_dates_are_explicit(tmp_path: Path):
    class DuplicateFake:
        def index_zh_hist_em(self, **kwargs: Any) -> pd.DataFrame:
            return pd.DataFrame(
                {
                    "日期": [date(2026, 12, 1), date(2026, 12, 1)],
                    "收盘": [100.0, 101.0],
                }
            )

    provider = make_provider(tmp_path, DuplicateFake())
    with pytest.raises(DataUnavailableError, match="重复日期"):
        provider._get_index_prices(
            "000905",
            "中证500",
            date(2026, 11, 1),
            AS_OF,
        )


# ---------------------------------------------------------------------------
# 估值与财务指标：API 兼容、PIT 与单位口径
# ---------------------------------------------------------------------------


class EmValuationFake:
    def __init__(self) -> None:
        self.calls = 0

    def stock_value_em(self, **kwargs: Any) -> pd.DataFrame:
        self.calls += 1
        return pd.DataFrame(
            {
                "数据日期": [
                    date(2026, 12, 1),
                    date(2026, 12, 18),
                    date(2026, 12, 21),
                ],
                "PE(TTM)": [10.0, 11.0, 12.0],
                "PE(静)": [10.5, 11.5, 12.5],
                "市净率": [1.1, 1.2, 1.3],
                "市销率": [2.0, 2.1, 2.2],
                "总市值": [100_000_000_000.0, 110_000_000_000.0, 120_000_000_000.0],
            }
        )


def test_valuation_falls_back_to_stock_value_em_and_filters_as_of(tmp_path: Path):
    fake = EmValuationFake()
    provider = make_provider(tmp_path, fake)

    values = provider._get_valuation("600000", AS_OF)

    assert values is not None
    assert values["available_date"] == "2026-12-18"
    assert values["source"] == "akshare.eastmoney"
    assert values["pe_ttm"] == 11.0
    assert values["pe"] == 11.5
    assert values["pb"] == 1.2
    assert values["ps_ttm"] == 2.1
    assert values["total_mv"] == 110_000_000_000.0

    earlier = provider._get_valuation("600000", date(2026, 12, 5))
    assert earlier is not None
    assert earlier["available_date"] == "2026-12-01"
    assert earlier["pe_ttm"] == 10.0


def test_valuation_reports_degradation_when_primary_api_fails(tmp_path: Path):
    class DegradeFake:
        def stock_a_indicator_lg(self, **kwargs: Any) -> pd.DataFrame:
            raise RuntimeError("legulegu 接口暂不可用")

        def stock_value_em(self, **kwargs: Any) -> pd.DataFrame:
            return pd.DataFrame(
                {
                    "数据日期": [AS_OF],
                    "PE(TTM)": [11.0],
                    "市净率": [1.2],
                    "总市值": [110_000_000_000.0],
                }
            )

    provider = make_provider(tmp_path, DegradeFake())
    values = provider._get_valuation("600000", AS_OF)

    assert values is not None
    assert values["pe_ttm"] == 11.0
    assert any(
        "估值接口降级到 stock_value_em" in item for item in provider._warnings
    )


def test_valuation_unsupported_api_is_explicit(tmp_path: Path):
    provider = make_provider(tmp_path, object())
    with pytest.raises(DataUnavailableError, match="不支持股票估值历史接口"):
        provider._get_valuation("600000", AS_OF)


class FundamentalsFake:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def stock_financial_analysis_indicator(self, **kwargs: Any) -> pd.DataFrame:
        self.calls.append(kwargs)
        if kwargs.get("symbol") == "000001":
            return pd.DataFrame()
        return pd.DataFrame(
            [
                {
                    "日期": date(2026, 3, 31),
                    "净资产收益率(%)": 2.0,
                    "净利润增长率(%)": 5.0,
                    "主营业务收入增长率(%)": 3.0,
                    "资产负债率(%)": 90.0,
                },
                {
                    "日期": date(2026, 6, 30),
                    "净资产收益率(%)": 0.9,
                    "净利润增长率(%)": 16.0,
                    "主营业务收入增长率(%)": -0.5,
                    "资产负债率(%)": 91.9,
                },
                {
                    "日期": date(2026, 9, 30),
                    "净资产收益率(%)": 0.9,
                    "净利润增长率(%)": 16.0,
                    "主营业务收入增长率(%)": -0.5,
                    "资产负债率(%)": 91.9,
                },
                {
                    # 2026 年报法定披露截止日为 2027-04-30，as_of=2026-12-18 不可见。
                    "日期": date(2026, 12, 31),
                    "净资产收益率(%)": 99.0,
                    "净利润增长率(%)": 99.0,
                    "主营业务收入增长率(%)": 99.0,
                    "资产负债率(%)": 99.0,
                },
            ]
        )


def test_fundamentals_stay_percentage_points_with_explicit_units_and_pit(
    tmp_path: Path,
):
    fake = FundamentalsFake()
    provider = make_provider(tmp_path, fake)

    values = provider._get_fundamentals("600000", AS_OF)

    assert values is not None
    assert values["report_date"] == "2026-09-30"
    assert values["available_date"] == "2026-10-31"
    # 0.9 表示 0.9%，16.0 表示 16%；data.py 保持百分点并显式声明单位，不静默换算。
    assert values["roe"] == 0.9
    assert values["net_profit_growth"] == 16.0
    assert values["revenue_growth"] == -0.5
    assert values["debt_ratio"] == 91.9
    assert values["unit"] == "percent"
    assert values["units"] == {
        "roe": "percent",
        "net_profit_growth": "percent",
        "revenue_growth": "percent",
        "debt_ratio": "percent",
    }

    # 2026 中报法定可得日为 2026-08-31；在 2026-09-15 只应看到中报。
    mid = provider._get_fundamentals("600000", date(2026, 9, 15))
    assert mid is not None
    assert mid["report_date"] == "2026-06-30"
    assert mid["available_date"] == "2026-08-31"
    assert mid["roe"] == 0.9


def test_fundamentals_enrich_records_units_notes_and_pit(tmp_path: Path):
    fake = FundamentalsFake()
    provider = make_provider(tmp_path, fake)
    snapshot = make_snapshot(user_universe=("600000", "000001"))

    result = provider.enrich_snapshot(
        snapshot,
        [
            DataRequest(
                requester="quant_research_researcher",
                dataset="fundamentals",
                symbols=["600000", "000001"],
                fields=["roe", "net_profit_growth", "revenue_growth", "debt_ratio"],
                reason="质量与成长因子需要财务指标。",
            )
        ],
    )

    assert result["ok"] is True  # 部分成功：notes 显式列出缺失，不伪造 000001 数据
    item = result["results"][0]
    assert item["supported"] is True
    assert item["observation_count"] == 1
    assert "缺失" in item["notes"]
    assert "000001" in item["notes"]
    assert "百分点口径" in item["notes"]
    assert "0.9 表示 0.9%" in item["notes"]
    assert "16 表示 16%" in item["notes"]
    assert "unit" not in item["fields"]
    assert "units" not in item["fields"]
    assert set(item["fields"]) == {
        "roe",
        "net_profit_growth",
        "revenue_growth",
        "debt_ratio",
    }
    stored = result["snapshot"].additional_data["fundamentals"]["600000"]
    assert stored["roe"] == 0.9
    assert stored["net_profit_growth"] == 16.0
    assert stored["unit"] == "percent"
    assert not any(
        "必需数据请求未满足（fundamentals）" in error
        for error in result["errors"]
    )


def test_percent_metric_units_align_with_factor_tools(tmp_path: Path):
    provider = make_provider(tmp_path, FundamentalsFake())
    values = provider._get_fundamentals("600000", AS_OF)
    assert values is not None
    assert values["unit"] == "percent"

    metadata = {"600000": values}
    roe = _condition_value(
        "600000",
        "roe",
        price_values={},
        industry_map={},
        metadata=metadata,
    )
    growth = _condition_value(
        "600000",
        "net_profit_growth",
        price_values={},
        industry_map={},
        metadata=metadata,
    )
    debt_ratio = _condition_value(
        "600000",
        "debt_ratio",
        price_values={},
        industry_map={},
        metadata=metadata,
    )

    # 0.9 表示 0.9%、16 表示 16%；下游一律 /100 转为小数比例，不做数值大小猜测。
    assert roe == pytest.approx(0.009)
    assert growth == pytest.approx(0.16)
    assert debt_ratio == pytest.approx(0.919)
    assert _normalize_percent_metric("roe", 150.0) == pytest.approx(1.5)
    # 与用户文本“ROE>15%”（抽取为 0.15）对齐：0.9% 不通过，16% 通过。
    assert roe < 0.15 < growth


# ---------------------------------------------------------------------------
# enrich_snapshot：benchmark_index / price_history / stock_metadata /
# extra_symbols / fund_nav / 错误与降级语义
# ---------------------------------------------------------------------------


class BenchmarkFake:
    def __init__(self) -> None:
        self.index_calls: list[dict[str, Any]] = []

    def index_zh_a_hist(self, **kwargs: Any) -> pd.DataFrame:
        self.index_calls.append(kwargs)
        start = pd.to_datetime(kwargs["start_date"]).date()
        end = pd.to_datetime(kwargs["end_date"]).date()
        days = business_days(start, end)
        days = [date(2026, 10, 31)] + days + [date(2026, 12, 21)]
        return pd.DataFrame(
            {
                "日期": days,
                "收盘": [3000.0 + index for index in range(len(days))],
            }
        )


def test_enrich_benchmark_by_name_preserves_default_and_filters_pit(tmp_path: Path):
    fake = BenchmarkFake()
    provider = make_provider(tmp_path, fake)
    snapshot = make_snapshot(benchmark_index_prices=[])

    # 不传 symbols：沿用快照默认中证500，并保留原默认理由。
    same_default = provider.enrich_snapshot(
        snapshot,
        [
            DataRequest(
                requester="risk_researcher",
                dataset="benchmark_index",
                symbols=[],
                fields=["trade_date", "close"],
                reason="基准指数行情不足。",
            )
        ],
    )
    assert same_default["ok"] is True
    updated = same_default["snapshot"]
    assert updated.benchmark_index_code == "000905"
    assert updated.benchmark_index_name == "中证500"
    assert updated.benchmark_index_is_default is True
    assert "通过 ask 补充基准指数行情" in updated.benchmark_index_reason
    assert "未指定基金，按规则默认使用中证500" in updated.benchmark_index_reason
    assert updated.benchmark_index_source == "akshare.eastmoney"
    assert updated.benchmark_index_prices
    assert all(bar.trade_date <= AS_OF for bar in updated.benchmark_index_prices)

    # 尚无既定基准时，显式请求指数名称：解析为 000300，且不标记为默认中证500。
    resolved_snapshot = make_snapshot(
        benchmark_index_code=None,
        benchmark_index_name=None,
        benchmark_index_is_default=False,
        benchmark_index_reason=None,
        benchmark_index_prices=[],
    )
    by_name = provider.enrich_snapshot(
        resolved_snapshot,
        [
            DataRequest(
                requester="risk_researcher",
                dataset="benchmark_index",
                symbols=["沪深300"],
                fields=["trade_date", "close"],
                reason="改看沪深300基准。",
            )
        ],
    )
    assert by_name["ok"] is True
    name_snapshot = by_name["snapshot"]
    assert name_snapshot.benchmark_index_code == "000300"
    assert name_snapshot.benchmark_index_name == "沪深300"
    assert name_snapshot.benchmark_index_is_default is False
    assert "沪深300（000300）" in name_snapshot.benchmark_index_reason
    assert {bar.index_code for bar in name_snapshot.benchmark_index_prices} == {"000300"}
    assert fake.index_calls[-1]["symbol"] == "000300"


def test_enrich_benchmark_refuses_to_overwrite_established_index(tmp_path: Path):
    fake = BenchmarkFake()
    provider = make_provider(tmp_path, fake)
    tracking_snapshot = make_snapshot(
        benchmark_index_code="000300",
        benchmark_index_name="沪深300",
        benchmark_index_is_default=False,
        benchmark_index_reason=(
            "基金概况披露跟踪标的“沪深300指数”，识别为 沪深300（000300）"
        ),
        benchmark_index_prices=[],
    )

    rejected = provider.enrich_snapshot(
        tracking_snapshot,
        [
            DataRequest(
                requester="risk_researcher",
                dataset="benchmark_index",
                symbols=["000905"],
                fields=["trade_date", "close"],
                reason="尝试用 ask 改写已解析的跟踪指数。",
            )
        ],
    )
    assert rejected["ok"] is False
    assert rejected["results"][0]["supported"] is False
    assert "已确定为 沪深300（000300）" in rejected["results"][0]["notes"]
    assert "未替换" in rejected["results"][0]["notes"]
    assert not fake.index_calls  # 拒绝发生在网络请求之前
    assert rejected["snapshot"].benchmark_index_code == "000300"
    assert rejected["snapshot"].benchmark_index_prices == []

    # 默认基准同样不能被 ask 静默替换为其他指数。
    default_snapshot = make_snapshot(benchmark_index_prices=[])
    default_rejected = provider.enrich_snapshot(
        default_snapshot,
        [
            DataRequest(
                requester="risk_researcher",
                dataset="benchmark_index",
                symbols=["000300"],
                fields=["trade_date", "close"],
                reason="尝试替换默认基准。",
            )
        ],
    )
    assert default_rejected["ok"] is False
    assert "已确定为 中证500（000905）" in default_rejected["results"][0]["notes"]
    assert default_rejected["snapshot"].benchmark_index_code == "000905"

    # 同一代码的补充请求允许，并保留原有跟踪指数判断理由。
    supplemented = provider.enrich_snapshot(
        tracking_snapshot,
        [
            DataRequest(
                requester="risk_researcher",
                dataset="benchmark_index",
                symbols=["沪深300"],
                fields=["trade_date", "close"],
                reason="补充同一跟踪指数行情。",
            )
        ],
    )
    assert supplemented["ok"] is True
    final = supplemented["snapshot"]
    assert final.benchmark_index_code == "000300"
    assert final.benchmark_index_name == "沪深300"
    assert final.benchmark_index_is_default is False
    assert "基金概况披露跟踪标的" in final.benchmark_index_reason
    assert "通过 ask 补充基准指数行情" in final.benchmark_index_reason
    assert final.benchmark_index_prices


def test_enrich_benchmark_truncates_future_end_and_rejects_inverted_window(
    tmp_path: Path,
):
    fake = BenchmarkFake()
    provider = make_provider(tmp_path, fake)
    snapshot = make_snapshot(benchmark_index_prices=[])

    truncated = provider.enrich_snapshot(
        snapshot,
        [
            DataRequest(
                requester="risk_researcher",
                dataset="benchmark_index",
                symbols=["000905"],
                start_date=date(2026, 12, 1),
                end_date=date(2027, 1, 1),
                fields=["trade_date", "close"],
                reason="测试未来结束日截断。",
            )
        ],
    )
    assert truncated["ok"] is True
    assert any("已截断到 2026-12-18" in error for error in truncated["errors"])
    assert all(
        bar.trade_date <= AS_OF
        for bar in truncated["snapshot"].benchmark_index_prices
    )

    inverted_snapshot = make_snapshot(benchmark_index_prices=[])
    inverted = provider.enrich_snapshot(
        inverted_snapshot,
        [
            DataRequest(
                requester="risk_researcher",
                dataset="benchmark_index",
                symbols=["000905"],
                start_date=date(2026, 12, 10),
                end_date=date(2026, 12, 1),
                fields=["trade_date", "close"],
                reason="测试反向窗口。",
            )
        ],
    )
    assert inverted["ok"] is False
    assert inverted["snapshot"].benchmark_index_prices == []
    assert any(
        "必需数据请求未满足（benchmark_index）" in error
        and "晚于" in error
        for error in inverted["errors"]
    )
    assert fake.index_calls
    assert all(call["symbol"] == "000905" for call in fake.index_calls)


def test_enrich_price_history_merges_partial_data_and_reports_missing(
    tmp_path: Path,
):
    class PriceFake:
        def stock_zh_a_hist_em(self, **kwargs: Any) -> pd.DataFrame:
            if kwargs["symbol"] == "000001":
                raise RuntimeError("行情源缺少该标的")
            return kline_frame(kwargs["start_date"], kwargs["end_date"])

    provider = make_provider(tmp_path, PriceFake())
    snapshot = make_snapshot(user_universe=("600000", "000001"))

    result = provider.enrich_snapshot(
        snapshot,
        [
            DataRequest(
                requester="risk_researcher",
                dataset="price_history",
                symbols=["600000", "000001"],
                fields=["trade_date", "close"],
                reason="复算风险指标需要行情。",
            )
        ],
    )

    assert result["ok"] is True
    item = result["results"][0]
    assert item["supported"] is True
    assert "缺失" in item["notes"]
    assert "000001" in item["notes"]
    updated = result["snapshot"]
    assert {bar.symbol for bar in updated.stock_prices} == {"600000"}
    assert all(bar.trade_date <= AS_OF for bar in updated.stock_prices)


class MetadataFake:
    def stock_individual_info_em(self, **kwargs: Any) -> pd.DataFrame:
        symbol = kwargs["symbol"]
        if symbol == "000002":
            raise RuntimeError("元数据接口失败")
        industry = "银行" if symbol == "000001" else "综合"
        items = {
            "股票代码": symbol,
            "股票简称": f"股票{symbol}",
            "行业": industry,
            "上市时间": 20100101,
        }
        return pd.DataFrame({"item": list(items), "value": list(items.values())})


def test_enrich_stock_metadata_fills_missing_industry_and_reports_missing(
    tmp_path: Path,
):
    provider = make_provider(tmp_path, MetadataFake())
    snapshot = make_snapshot(
        user_universe=("600000", "000001", "000002"),
        stock_industries={"600000": "金融业"},
    )

    result = provider.enrich_snapshot(
        snapshot,
        [
            DataRequest(
                requester="risk_researcher",
                dataset="stock_metadata",
                symbols=["600000", "000001", "000002"],
                fields=["name", "industry", "listing_date"],
                reason="行业集中度审查需要元数据。",
            )
        ],
    )

    assert result["ok"] is True
    item = result["results"][0]
    assert item["supported"] is True
    assert "缺失" in item["notes"] and "000002" in item["notes"]
    assert "1 只缺失行业已用当前元数据回填" in item["notes"]
    assert "source" not in item["fields"]
    assert {"name", "industry", "listing_date"} <= set(item["fields"])

    updated = result["snapshot"]
    assert set(updated.stock_metadata) == {"600000", "000001"}
    assert updated.stock_metadata["600000"]["name"] == "股票600000"
    assert updated.stock_metadata["600000"]["listing_date"] == "2010-01-01"
    # 已有历史行业不被当前元数据覆盖；缺失行业才回填并显式告警。
    assert updated.stock_industries["600000"] == "金融业"
    assert updated.stock_industries["000001"] == "银行"
    assert "000002" not in updated.stock_industries
    assert any(
        "当前时点元数据回填" in warning and "000001" in warning
        for warning in updated.quality.warnings
    )


class ExtraSymbolsFake:
    def stock_zh_a_hist_em(self, **kwargs: Any) -> pd.DataFrame:
        return kline_frame(kwargs["start_date"], kwargs["end_date"])

    def stock_industry_change_cninfo(self, **kwargs: Any) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "行业门类": ["制造业"],
                "行业大类": ["电子"],
                "行业中类": ["半导体"],
                "变更日期": [date(2024, 1, 1)],
            }
        )


def test_enrich_extra_symbols_adds_prices_universe_and_industries(tmp_path: Path):
    provider = make_provider(tmp_path, ExtraSymbolsFake())
    snapshot = make_snapshot(
        user_universe=("600000",),
        stock_industries={"600000": "金融业"},
    )

    result = provider.enrich_snapshot(
        snapshot,
        [
            DataRequest(
                requester="quant_research_researcher",
                dataset="extra_symbols",
                symbols=["600036"],
                fields=["trade_date", "close", "industry"],
                reason="扩展候选池需要新增股票。",
            )
        ],
    )

    assert result["ok"] is True
    item = result["results"][0]
    assert item["supported"] is True
    assert "行业分类补充 1/1 只" in item["notes"]
    updated = result["snapshot"]
    assert updated.user_universe == ["600000", "600036"]
    assert {bar.symbol for bar in updated.stock_prices} == {"600036"}
    assert updated.stock_industries["600036"] == "制造业"
    assert updated.stock_industries["600000"] == "金融业"


def test_enrich_extra_symbols_does_not_leave_partial_snapshot_on_error(
    tmp_path: Path,
):
    fake = ExtraSymbolsFake()
    calls = {"count": 0}

    def flaky_akshare() -> Any:
        calls["count"] += 1
        if calls["count"] <= 1:
            return fake
        raise DataUnavailableError("模拟行业分类接口不可用")

    provider = make_provider(tmp_path, fake)
    provider._akshare = flaky_akshare  # type: ignore[method-assign]
    snapshot = make_snapshot(
        user_universe=("600000",),
        stock_industries={"600000": "金融业"},
    )

    result = provider.enrich_snapshot(
        snapshot,
        [
            DataRequest(
                requester="quant_research_researcher",
                dataset="extra_symbols",
                symbols=["600036"],
                fields=["trade_date", "close", "industry"],
                reason="测试行业接口异常时不留下半更新状态。",
            )
        ],
    )

    assert result["ok"] is False
    assert result["results"][0]["supported"] is False
    assert any(
        "必需数据请求未满足（extra_symbols）" in error
        for error in result["errors"]
    )
    updated = result["snapshot"]
    assert updated.user_universe == ["600000"]
    assert updated.stock_prices == []
    assert updated.stock_industries == {"600000": "金融业"}


class FundNavFake:
    def fund_open_fund_info_em(self, **kwargs: Any) -> pd.DataFrame:
        assert kwargs["symbol"] == "000039"
        days = business_days(date(2026, 10, 1), date(2026, 12, 21))
        return pd.DataFrame(
            {
                "净值日期": days,
                "单位净值": [1.0 + index * 0.001 for index in range(len(days))],
            }
        )


def test_enrich_fund_nav_guards_identity_and_filters_future(tmp_path: Path):
    provider = make_provider(tmp_path, FundNavFake())
    snapshot = make_snapshot(
        reference_fund_code="000039",
        reference_fund_name="测试基金",
        user_universe=("600000",),
    )

    mismatch = provider.enrich_snapshot(
        snapshot,
        [
            DataRequest(
                requester="risk_researcher",
                dataset="fund_nav",
                symbols=["000001"],
                fields=["nav_date", "unit_nav"],
                reason="错误基金代码不应污染快照净值。",
            )
        ],
    )
    assert mismatch["ok"] is False
    assert mismatch["results"][0]["supported"] is False
    assert "不一致" in mismatch["results"][0]["notes"]
    assert mismatch["snapshot"].fund_nav == []

    matched = provider.enrich_snapshot(
        snapshot,
        [
            DataRequest(
                requester="risk_researcher",
                dataset="fund_nav",
                symbols=["000039"],
                fields=["nav_date", "unit_nav"],
                reason="补充参考基金净值。",
            )
        ],
    )
    assert matched["ok"] is True
    updated = matched["snapshot"]
    assert updated.fund_nav
    assert all(item.nav_date <= AS_OF for item in updated.fund_nav)
    assert [item.nav_date for item in updated.fund_nav] == sorted(
        item.nav_date for item in updated.fund_nav
    )
    assert "基金 000039 补充" in matched["results"][0]["notes"]


class MixedRequestFake:
    def stock_value_em(self, **kwargs: Any) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "数据日期": [AS_OF],
                "PE(TTM)": [11.0],
                "市净率": [1.2],
                "总市值": [110_000_000_000.0],
            }
        )


def test_enrich_required_failure_semantics_and_unsupported_notes(tmp_path: Path):
    provider = make_provider(tmp_path, MixedRequestFake())
    snapshot = make_snapshot(user_universe=("600000",))

    mixed = provider.enrich_snapshot(
        snapshot,
        [
            DataRequest(
                requester="risk_researcher",
                dataset="factor_model",
                symbols=["600000"],
                fields=["factor_exposures"],
                reason="不支持的因子暴露请求。",
                required=True,
            ),
            DataRequest(
                requester="quant_research_researcher",
                dataset="valuation",
                symbols=["600000"],
                fields=["pe_ttm", "pb", "total_mv"],
                reason="估值请求。",
            ),
        ],
    )
    assert mixed["ok"] is False
    assert mixed["results"][0]["supported"] is False
    assert "支持的数据集" in mixed["results"][0]["notes"]
    assert mixed["results"][1]["supported"] is True
    assert any(
        "必需数据请求未满足（factor_model）" in error
        for error in mixed["errors"]
    )
    assert "必需请求未满足 1 个" in mixed["summary"]

    optional = provider.enrich_snapshot(
        snapshot,
        [
            DataRequest(
                requester="risk_researcher",
                dataset="factor_model",
                symbols=["600000"],
                fields=["factor_exposures"],
                reason="可选因子暴露请求。",
                required=False,
            ),
            DataRequest(
                requester="quant_research_researcher",
                dataset="valuation",
                symbols=["600000"],
                fields=["pe_ttm", "pb", "total_mv"],
                reason="估值请求。",
            ),
        ],
    )
    assert optional["ok"] is True
    assert not any("必需数据请求未满足" in error for error in optional["errors"])


def test_enrich_handles_invalid_request_and_empty_request_list(tmp_path: Path):
    provider = make_provider(tmp_path, MixedRequestFake())
    snapshot = make_snapshot(user_universe=("600000",))

    invalid = provider.enrich_snapshot(
        snapshot,
        [{"requester": "risk_researcher", "symbols": ["600000"]}],  # 缺少 dataset
    )
    assert invalid["ok"] is False
    assert invalid["results"] == []
    assert any("DataRequest 校验失败" in error for error in invalid["errors"])
    assert "处理 0 个数据请求" in invalid["summary"]

    empty = provider.enrich_snapshot(snapshot, [])
    assert empty["ok"] is False
    assert empty["results"] == []
    assert empty["errors"] == []
