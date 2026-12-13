import numpy as np
import pandas as pd

from trading_tool.volume_profile import compute_volume_profile


def _bars(n=60):
    dates = pd.date_range("2025-01-01", periods=n, freq="B")
    base = np.linspace(20, 30, n)
    return pd.DataFrame({
        "date": dates,
        "open": base - 0.2,
        "high": base + 0.8,
        "low": base - 0.8,
        "close": base + 0.2,
        "volume": np.full(n, 1000.0),
    })


def test_profile_conserves_total_volume_and_returns_70_90_value_areas():
    df = _bars()
    result = compute_volume_profile(df)
    assert result["status"] == "ok"
    assert result["algorithm_version"] == "2.4.0"
    assert result["window"] == len(df)
    assert result["data_quality"] == "not_independently_verified"
    assert result["price_basis"] == "unknown"
    assert result["volume_basis"] == "unknown"
    assert result["data_start_date"] == "2025-01-01"
    assert result["data_end_date"] == df["date"].iloc[-1].strftime("%Y-%m-%d")
    assert len(result["bins"]) == 48
    assert np.isclose(sum(x["volume"] for x in result["bins"]), df["volume"].sum())
    a70, a90 = result["value_areas"]["70"], result["value_areas"]["90"]
    assert a70["val"] <= a70["poc"] <= a70["vah"]
    assert a90["val"] <= a70["val"]
    assert a90["vah"] >= a70["vah"]
    assert a70["included_volume_pct"] >= 70
    assert a90["included_volume_pct"] >= 90


def test_high_volume_price_cluster_moves_poc_toward_cluster():
    df = _bars(80)
    df.loc[40:59, ["low", "high", "open", "close"]] = [24.0, 24.5, 24.1, 24.4]
    df.loc[40:59, "volume"] = 10000
    result = compute_volume_profile(df)
    assert result["status"] == "ok"
    assert 24.0 <= result["poc"] <= 24.5


def test_invalid_ohlcv_is_rejected_instead_of_silently_compressed():
    df = _bars()
    df.loc[10, "high"] = np.nan
    result = compute_volume_profile(df)
    assert result["status"] == "insufficient"
    assert "缺失" in result["reason"]


def test_zero_range_and_zero_volume_rows_are_handled_without_losing_volume():
    df = _bars()
    df.loc[0, ["low", "high", "open", "close"]] = [25.0, 25.0, 25.0, 25.0]
    df.loc[0, "volume"] = 5000
    df.loc[1, "volume"] = 0
    result = compute_volume_profile(df)
    assert result["status"] == "ok"
    assert np.isclose(sum(x["volume"] for x in result["bins"]), df["volume"].sum())


def test_short_history_and_invalid_price_range_return_empty_schema():
    assert compute_volume_profile(_bars(10))["status"] == "insufficient"
    df = _bars()
    df[["open", "high", "low", "close"]] = 25.0
    assert compute_volume_profile(df)["status"] == "insufficient"



def test_profile_reports_vendor_adjustment_provenance_without_claiming_verified_basis():
    df = _bars(80)
    df.attrs.update({
        "price_basis": "qfq_vendor",
        "volume_basis": "provider_reported_volume_basis_unverified",
        "data_source": "tencent",
    })
    result = compute_volume_profile(df)
    assert result["status"] == "ok"
    assert result["price_basis"] == "qfq_vendor"
    assert result["profile_price_basis"] == "qfq_vendor"
    assert result["volume_basis"] == "provider_reported_volume_basis_unverified"
    assert result["data_source"] == "tencent"
    assert result["data_quality"] == "not_independently_verified"
    assert "按实施日期统一历史成交量单位" in result["source_note"]


def test_profile_uses_profile_volume_without_mutating_strategy_volume():
    df = _bars(80)
    df["profile_volume"] = df["volume"] * 2.0
    original_strategy_volume = df["volume"].copy()
    result = compute_volume_profile(df)
    assert result["status"] == "ok"
    assert np.isclose(result["total_volume"], df["profile_volume"].sum())
    pd.testing.assert_series_equal(df["volume"], original_strategy_volume)


def test_profile_does_not_mutate_input_dataframe_or_its_metadata():
    df = _bars(80)
    df.attrs["price_basis"] = "raw"
    before = df.copy(deep=True)
    before_attrs = dict(df.attrs)
    compute_volume_profile(df)
    pd.testing.assert_frame_equal(df, before)
    assert df.attrs == before_attrs


def test_profile_history_extension_requires_same_latest_bar_and_data_basis():
    from trading_tool.volume_profile import is_compatible_profile_history

    reference = _bars(300)
    candidate = _bars(500)
    candidate["date"] = pd.bdate_range(
        end=reference["date"].iloc[-1], periods=len(candidate)
    )
    candidate.loc[candidate.index[-len(reference):], ["open", "high", "low", "close", "volume"]] = (
        reference.loc[:, ["open", "high", "low", "close", "volume"]].to_numpy()
    )
    basis = {
        "data_source": "yahoo_chart",
        "price_basis": "adjusted",
        "volume_basis": "provider_reported_raw_shares",
    }
    reference.attrs.update(basis)
    candidate.attrs.update(basis)
    assert is_compatible_profile_history(candidate, reference)

    different_source = candidate.copy()
    different_source.attrs["data_source"] = "stooq"
    assert not is_compatible_profile_history(different_source, reference)

    different_basis = candidate.copy()
    different_basis.attrs["volume_basis"] = "unknown"
    assert not is_compatible_profile_history(different_basis, reference)

    different_date = candidate.copy()
    different_date.loc[different_date.index[-1], "date"] += pd.Timedelta(days=1)
    assert not is_compatible_profile_history(different_date, reference)

    different_overlap = candidate.copy()
    different_overlap.loc[different_overlap.index[-1], "close"] += 0.5
    assert not is_compatible_profile_history(different_overlap, reference)


def test_sina_split_heuristic_adjusts_historical_volume_to_current_share_units():
    from trading_tool.data_fetcher import DataFetcher

    raw = pd.DataFrame({
        "date": pd.to_datetime(["2025-01-01", "2025-01-02", "2025-01-03"]),
        "open": [100.0, 50.0, 51.0],
        "high": [101.0, 51.0, 52.0],
        "low": [99.0, 49.0, 50.0],
        "close": [100.0, 50.0, 51.0],
        "volume": [1000.0, 2000.0, 1500.0],
    })
    adjusted = DataFetcher._adjust_cn_splits(raw)
    assert adjusted["close"].tolist() == [50.0, 50.0, 51.0]
    assert adjusted["volume"].tolist() == [1000.0, 2000.0, 1500.0]
    assert adjusted["profile_volume"].tolist() == [2000.0, 2000.0, 1500.0]
    assert adjusted.attrs["volume_basis"] == "split_adjusted_estimate"


def test_yahoo_split_adjusted_ohlc_and_volume_are_not_adjusted_twice():
    from trading_tool.data_fetcher import _parse_yahoo_chart_frame

    timestamps = [
        int(pd.Timestamp("2025-01-02T15:00:00Z").timestamp()),
        int(pd.Timestamp("2025-01-03T15:00:00Z").timestamp()),
    ]
    split_timestamp = int(pd.Timestamp("2025-01-03T15:00:00Z").timestamp())
    payload = {
        "meta": {"exchangeTimezoneName": "America/New_York"},
        "timestamp": timestamps,
        "indicators": {
            "quote": [{
                "open": [49.0, 50.0], "high": [51.0, 51.0],
                "low": [48.0, 49.0], "close": [50.0, 50.0],
                "volume": [2000.0, 2000.0],
            }],
            "adjclose": [{"adjclose": [50.0, 50.0]}],
        },
        "events": {
            "splits": {
                "2025-01-03": {
                    "date": split_timestamp, "numerator": 2, "denominator": 1,
                    "splitRatio": "2:1",
                }
            }
        },
    }
    frame = _parse_yahoo_chart_frame(payload)
    assert frame["volume"].tolist() == [2000.0, 2000.0]
    assert frame["profile_close"].tolist() == [50.0, 50.0]
    assert frame["profile_open"].tolist() == [49.0, 50.0]
    assert frame.attrs["profile_price_basis"] == "yahoo_split_adjusted_ohlc"
    assert frame.attrs["split_events_observed"] == 1
    assert frame.attrs["volume_basis"] == "yahoo_split_adjusted_shares"



def test_profile_is_scale_invariant_when_split_prices_and_volumes_are_normalized():
    original = _bars(80)
    normalized = original.copy()
    for column in ("open", "high", "low", "close"):
        normalized[column] = normalized[column] / 2.0
    normalized["volume"] = normalized["volume"] * 2.0

    before = compute_volume_profile(original)
    after = compute_volume_profile(normalized)
    assert before["status"] == after["status"] == "ok"
    assert np.isclose(after["poc"], before["poc"] / 2.0)
    assert np.isclose(after["total_volume"], before["total_volume"] * 2.0)
    before_shares = [item["share_pct"] for item in before["bins"]]
    after_shares = [item["share_pct"] for item in after["bins"]]
    assert np.allclose(before_shares, after_shares)


def test_yahoo_cash_dividend_event_does_not_change_historical_volume():
    from trading_tool.data_fetcher import _parse_yahoo_chart_frame

    timestamps = [
        int(pd.Timestamp("2025-01-02T15:00:00Z").timestamp()),
        int(pd.Timestamp("2025-01-03T15:00:00Z").timestamp()),
    ]
    payload = {
        "meta": {"exchangeTimezoneName": "America/New_York"},
        "timestamp": timestamps,
        "indicators": {
            "quote": [{
                "open": [100.0, 99.0], "high": [101.0, 100.0],
                "low": [99.0, 98.0], "close": [100.0, 99.0],
                "volume": [1000.0, 1200.0],
            }],
            "adjclose": [{"adjclose": [99.0, 99.0]}],
        },
        "events": {
            "dividends": {
                "2025-01-03": {
                    "date": timestamps[1], "amount": 1.0,
                }
            }
        },
    }
    frame = _parse_yahoo_chart_frame(payload)
    assert frame["volume"].tolist() == [1000.0, 1200.0]
    # Main strategy keeps dividend-adjusted closes; the profile uses raw prices
    # because a cash dividend does not change the traded share count.
    assert frame["close"].tolist() == [99.0, 99.0]
    assert frame["profile_close"].tolist() == [100.0, 99.0]
    assert frame.attrs["profile_price_basis"] == "yahoo_split_adjusted_ohlc"
    assert frame.attrs["split_events_observed"] == 0
    assert frame.attrs["volume_basis"] == "yahoo_split_adjusted_shares"



def test_volume_profile_prefers_split_only_prices_when_available():
    df = _bars(80)
    df["profile_open"] = df["open"]
    df["profile_high"] = df["high"]
    df["profile_low"] = df["low"]
    df["profile_close"] = df["close"]
    # Simulate cash-dividend-adjusted main strategy prices.
    for column in ("open", "high", "low", "close"):
        df[column] = df[column] * 0.90
    df.attrs.update({
        "price_basis": "dividend_adjusted",
        "profile_price_basis": "yahoo_split_adjusted_ohlc",
        "volume_basis": "yahoo_split_adjusted_shares",
        "data_source": "yahoo_chart",
    })
    result = compute_volume_profile(df)
    assert result["status"] == "ok"
    assert result["price_basis"] == "yahoo_split_adjusted_ohlc"
    assert result["profile_price_basis"] == "yahoo_split_adjusted_ohlc"
    assert np.isclose(result["current_price"], df["profile_close"].iloc[-1])
    assert np.isclose(result["price_low"], df["profile_low"].min())


def test_profile_history_requires_matching_split_only_price_series():
    from trading_tool.volume_profile import is_compatible_profile_history

    reference = _bars(300)
    candidate = _bars(500)
    candidate["date"] = pd.bdate_range(end=reference["date"].iloc[-1], periods=len(candidate))
    candidate.loc[candidate.index[-len(reference):], ["open", "high", "low", "close", "volume"]] = (
        reference.loc[:, ["open", "high", "low", "close", "volume"]].to_numpy()
    )
    for frame in (reference, candidate):
        for name in ("open", "high", "low", "close"):
            frame[f"profile_{name}"] = frame[name]
        frame["profile_volume"] = frame["volume"] * 1.5
        frame.attrs.update({
            "data_source": "yahoo_chart",
            "price_basis": "adjusted",
            "profile_price_basis": "yahoo_split_adjusted_ohlc",
            "volume_basis": "split_adjusted_to_latest_shares",
        })
    assert is_compatible_profile_history(candidate, reference)
    mismatch = candidate.copy()
    mismatch.loc[mismatch.index[-1], "profile_close"] += 1
    assert not is_compatible_profile_history(mismatch, reference)
    volume_mismatch = candidate.copy()
    volume_mismatch.loc[volume_mismatch.index[-1], "profile_volume"] += 1
    assert not is_compatible_profile_history(volume_mismatch, reference)
    date_mismatch = candidate.copy()
    date_mismatch.loc[date_mismatch.index[-5], "date"] += pd.Timedelta(days=1)
    assert not is_compatible_profile_history(date_mismatch, reference)



def test_empty_profile_keeps_versioned_cache_metadata_schema():
    result = compute_volume_profile(_bars(10))
    assert result["status"] == "insufficient"
    assert result["algorithm_version"] == "2.4.0"
    assert result["profile_price_basis"] == "unknown"


def test_cn_share_action_parser_uses_only_implemented_bonus_and_transfer_ratios():
    from trading_tool.data_fetcher import _parse_cn_share_action_events

    events = _parse_cn_share_action_events([
        {
            "EX_DIVIDEND_DATE": "2025-01-03",
            "BONUS_RATIO": 3,
            "IT_RATIO": 2,
            "BONUS_IT_RATIO": 5,
            "ASSIGN_PROGRESS": "实施",
            "NOTICE_DATE": "2025-01-01",
        },
        {
            "EX_DIVIDEND_DATE": "2025-02-03",
            "BONUS_RATIO": 0,
            "IT_RATIO": 0,
            "PRETAX_BONUS_RMB": 1.5,
            "ASSIGN_PROGRESS": "实施",
        },
        {
            "EX_DIVIDEND_DATE": "2025-03-03",
            "BONUS_RATIO": 5,
            "IT_RATIO": 0,
            "ASSIGN_PROGRESS": "预案",
        },
        {
            "EX_DIVIDEND_DATE": "2025-04-03",
            "BONUS_RATIO": 5,
            "IT_RATIO": 0,
            "ASSIGN_PROGRESS": "未实施",
        },
        {
            "EX_DIVIDEND_DATE": "2025-05-03",
            "BONUS_RATIO": 3,
            "IT_RATIO": None,
            "BONUS_IT_RATIO": 5,
            "ASSIGN_PROGRESS": "实施",
        },
        {
            "EX_DIVIDEND_DATE": "2025-06-03",
            "BONUS_RATIO": 0,
            "IT_RATIO": 0,
            "BONUS_IT_RATIO": 5,
            "ASSIGN_PROGRESS": "实施",
        },
    ])
    assert len(events) == 3
    assert events[0]["ex_date"] == "2025-01-03"
    assert np.isclose(events[0]["share_factor"], 1.5)
    assert events[1]["ex_date"] == "2025-05-03"
    assert np.isclose(events[1]["share_factor"], 1.5)
    assert events[2]["ex_date"] == "2025-06-03"
    assert np.isclose(events[2]["share_factor"], 1.5)


def test_cn_share_actions_normalize_pre_event_volume_without_mutating_strategy_volume():
    from trading_tool.data_fetcher import _apply_cn_share_action_adjustments

    frame = pd.DataFrame({
        "date": pd.to_datetime(["2025-01-01", "2025-01-02", "2025-01-03", "2025-01-06"]),
        "open": [100.0, 101.0, 67.0, 68.0],
        "high": [102.0, 103.0, 69.0, 70.0],
        "low": [99.0, 100.0, 66.0, 67.0],
        "close": [101.0, 102.0, 68.0, 69.0],
        "volume": [1000.0, 1200.0, 1300.0, 1400.0],
    })
    original_volume = frame["volume"].copy()
    events = [{"ex_date": "2025-01-03", "share_factor": 1.5, "source": "fixture"}]

    adjusted = _apply_cn_share_action_adjustments(frame, events, adjust_prices=False)
    assert adjusted["profile_volume"].tolist() == [1500.0, 1800.0, 1300.0, 1400.0]
    pd.testing.assert_series_equal(adjusted["volume"], original_volume)
    pd.testing.assert_series_equal(frame["volume"], original_volume)
    assert adjusted.attrs["share_action_count"] == 1
    assert adjusted.attrs["volume_basis"] == "corporate_action_adjusted_to_current_share_units"


def test_sina_prices_and_profile_volume_use_same_verified_share_action_factor():
    from trading_tool.data_fetcher import DataFetcher

    raw = pd.DataFrame({
        "date": pd.to_datetime(["2025-01-01", "2025-01-02", "2025-01-03"]),
        "open": [100.0, 101.0, 68.0],
        "high": [102.0, 103.0, 69.0],
        "low": [99.0, 100.0, 67.0],
        "close": [101.0, 102.0, 68.0],
        "volume": [1000.0, 1200.0, 1300.0],
    })
    adjusted = DataFetcher._adjust_cn_splits(
        raw,
        share_actions=[{"ex_date": "2025-01-03", "share_factor": 1.5, "source": "fixture"}],
    )
    assert np.isclose(adjusted.loc[0, "close"], 101.0 / 1.5)
    assert np.isclose(adjusted.loc[1, "close"], 102.0 / 1.5)
    assert adjusted.loc[2, "close"] == 68.0
    assert adjusted["profile_volume"].tolist() == [1500.0, 1800.0, 1300.0]
    assert adjusted.attrs["price_basis"] == "corporate_action_adjusted_share_units"


def test_cn_fund_split_parser_supports_forward_and_reverse_share_conversions():
    from trading_tool.data_fetcher import _parse_cn_fund_split_events

    payload = 'var jjcf = [["159880","有色ETF","2025-03-03","份额分拆","2.0",""]];var jjcf_jjgs = 1;'
    events = _parse_cn_fund_split_events(payload, "159880")
    assert len(events) == 1
    assert events[0]["ex_date"] == "2025-03-03"
    assert np.isclose(events[0]["share_factor"], 2.0)

    reverse_payload = 'var jjcf = [["159880","有色ETF","2025-04-03","份额折算","0.01",""]];var jjcf_jjgs = 1;'
    reverse = _parse_cn_fund_split_events(reverse_payload, "159880")
    assert np.isclose(reverse[0]["share_factor"], 0.01)


def test_cn_stock_share_action_lookup_uses_eastmoney_implemented_event_records_and_cache():
    import trading_tool.data_fetcher as data_module
    from trading_tool.data_fetcher import DataFetcher

    class FakeResponse:
        status_code = 200

        def json(self):
            return {
                "result": {
                    "data": [{
                        "EX_DIVIDEND_DATE": "2025-01-03",
                        "BONUS_RATIO": 3,
                        "IT_RATIO": 2,
                        "ASSIGN_PROGRESS": "实施",
                    }]
                }
            }

    class FakeSession:
        def __init__(self):
            self.calls = 0

        def get(self, *args, **kwargs):
            self.calls += 1
            return FakeResponse()

    data_module._CN_SHARE_ACTION_CACHE.pop("600519", None)
    fetcher = DataFetcher()
    fetcher.session = FakeSession()
    frame = _bars(5)
    events = fetcher._fetch_cn_share_actions("600519", frame)
    assert len(events) == 1
    assert np.isclose(events[0]["share_factor"], 1.5)
    assert fetcher.session.calls == 1
    assert fetcher._fetch_cn_share_actions("600519", frame) == events
    assert fetcher.session.calls == 1


def test_cn_fund_share_action_lookup_uses_complete_yearly_split_list():
    import trading_tool.data_fetcher as data_module
    from trading_tool.data_fetcher import DataFetcher

    class FakeResponse:
        status_code = 200
        text = 'var jjcf = [["159880","有色ETF","2025-03-03","份额分拆","2.0",""]];var jjcf_jjgs = 1;'

    class FakeSession:
        def __init__(self):
            self.calls = []

        def get(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            return FakeResponse()

    data_module._CN_FUND_SPLIT_CACHE.pop(2025, None)
    fetcher = DataFetcher()
    fetcher.session = FakeSession()
    frame = pd.DataFrame({
        "date": pd.to_datetime(["2025-01-02", "2025-03-04"]),
        "volume": [100.0, 200.0],
    })
    events = fetcher._fetch_cn_share_actions("159880", frame)
    assert len(events) == 1
    assert np.isclose(events[0]["share_factor"], 2.0)
    assert fetcher.session.calls[0][1]["params"]["page"] == "-1"


def test_cn_fund_split_parser_accepts_a_valid_empty_year():
    from trading_tool.data_fetcher import _parse_cn_fund_split_events

    assert _parse_cn_fund_split_events("var jjcf = [];var jjcf_jjgs = 0;", "159880") == []


def test_verified_no_action_window_does_not_apply_price_or_volume_guess():
    from trading_tool.data_fetcher import DataFetcher

    frame = pd.DataFrame({
        "date": pd.to_datetime(["2025-01-01", "2025-01-02", "2025-01-03"]),
        "open": [100.0, 101.0, 102.0],
        "high": [101.0, 102.0, 103.0],
        "low": [99.0, 100.0, 101.0],
        "close": [100.5, 101.5, 102.5],
        "volume": [1000.0, 1200.0, 1300.0],
    })
    adjusted = DataFetcher._adjust_cn_splits(frame, share_actions=[])
    pd.testing.assert_series_equal(adjusted["close"], frame["close"])
    assert adjusted["profile_volume"].tolist() == frame["volume"].tolist()
    assert adjusted.attrs["price_basis"] == "raw_no_share_action_in_window"


def test_share_action_helper_uses_separate_profile_volume_when_present():
    from trading_tool.data_fetcher import _apply_cn_share_action_adjustments

    frame = pd.DataFrame({
        "date": pd.to_datetime(["2025-01-01", "2025-01-02", "2025-01-03"]),
        "open": [100.0, 101.0, 51.0],
        "high": [102.0, 103.0, 52.0],
        "low": [99.0, 100.0, 50.0],
        "close": [101.0, 102.0, 51.5],
        "volume": [500.0, 600.0, 700.0],
        "profile_volume": [1000.0, 1200.0, 1400.0],
    })
    adjusted = _apply_cn_share_action_adjustments(
        frame,
        [{"ex_date": "2025-01-03", "share_factor": 2.0, "source": "fixture"}],
    )
    assert adjusted["profile_volume"].tolist() == [2000.0, 2400.0, 1400.0]
    assert adjusted["volume"].tolist() == [500.0, 600.0, 700.0]


def test_tencent_raw_volume_fetch_reads_unadjusted_day_rows():
    from trading_tool.data_fetcher import DataFetcher

    class FakeResponse:
        status_code = 200
        text = (
            'var kline = {"data":{"sh600519":{"day":['
            '["2025-01-01","100","101","102","99","1000"],'
            '["2025-01-02","101","102","103","100","1200"]'
            ']}}}'
        )

    class FakeSession:
        def get(self, *args, **kwargs):
            return FakeResponse()

    fetcher = DataFetcher()
    fetcher.session = FakeSession()
    raw = fetcher._fetch_cn_raw_volume("tencent", "sh600519", 2)
    assert raw["volume"].tolist() == [1000.0, 1200.0]


def test_qfq_share_action_path_uses_same_provider_raw_volume_and_applies_factor_once():
    from trading_tool.data_fetcher import DataFetcher

    qfq = pd.DataFrame({
        "date": pd.to_datetime(["2025-01-01", "2025-01-02", "2025-01-03"]),
        "open": [50.0, 50.5, 51.0],
        "high": [51.0, 51.5, 52.0],
        "low": [49.0, 50.0, 50.5],
        "close": [50.5, 51.0, 51.5],
        # Simulate a provider series whose historical volume is already adjusted.
        "volume": [2000.0, 2000.0, 2000.0],
    })
    qfq.attrs.update({"data_source": "tencent", "provider_symbol": "sh600519"})
    raw_volume = pd.DataFrame({
        "date": pd.to_datetime(["2025-01-01", "2025-01-02", "2025-01-03"]),
        "volume": [1000.0, 1000.0, 2000.0],
    })

    fetcher = DataFetcher()
    fetcher._fetch_tencent_qfq_kline = lambda symbol, days: qfq.copy()
    fetcher._fetch_cn_share_actions = lambda symbol, frame: [
        {"ex_date": "2025-01-03", "share_factor": 2.0, "source": "fixture"}
    ]
    fetcher._fetch_cn_raw_volume = lambda source, provider_symbol, days: raw_volume.copy()
    fetcher._fetch_em_listing_date = lambda symbol: None

    result = fetcher.fetch_cn_stock("600519", days=3)
    assert result["profile_volume"].tolist() == [2000.0, 2000.0, 2000.0]
    assert result["volume"].tolist() == [2000.0, 2000.0, 2000.0]
    assert result.attrs["volume_basis"] == "corporate_action_adjusted_to_current_share_units"


def test_qfq_share_action_path_does_not_guess_when_raw_volume_cannot_be_fetched():
    from trading_tool.data_fetcher import DataFetcher

    qfq = pd.DataFrame({
        "date": pd.to_datetime(["2025-01-01", "2025-01-02", "2025-01-03"]),
        "open": [50.0, 50.5, 51.0],
        "high": [51.0, 51.5, 52.0],
        "low": [49.0, 50.0, 50.5],
        "close": [50.5, 51.0, 51.5],
        "volume": [1000.0, 1000.0, 2000.0],
    })
    qfq.attrs.update({"data_source": "tencent", "provider_symbol": "sh600519"})

    fetcher = DataFetcher()
    fetcher._fetch_tencent_qfq_kline = lambda symbol, days: qfq.copy()
    fetcher._fetch_cn_share_actions = lambda symbol, frame: [
        {"ex_date": "2025-01-03", "share_factor": 2.0, "source": "fixture"}
    ]
    fetcher._fetch_cn_raw_volume = lambda source, provider_symbol, days: None
    fetcher._fetch_em_listing_date = lambda symbol: None

    result = fetcher.fetch_cn_stock("600519", days=3)
    assert result["profile_volume"].tolist() == [1000.0, 1000.0, 2000.0]
    assert result.attrs["volume_basis"] == "provider_volume_action_basis_unverified"


def test_eastmoney_raw_volume_fetch_uses_unadjusted_kline_endpoint():
    from trading_tool.data_fetcher import DataFetcher

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"data": {"klines": ["2025-01-02,10,10.5,11,9.8,12345,67890"]}}

    class FakeSession:
        def __init__(self):
            self.kwargs = None

        def get(self, *args, **kwargs):
            self.kwargs = kwargs
            return FakeResponse()

    fetcher = DataFetcher()
    fetcher.session = FakeSession()
    raw = fetcher._fetch_cn_raw_volume("eastmoney", "sh600519", 1)
    assert raw["volume"].tolist() == [12345.0]
    assert fetcher.session.kwargs["params"]["fqt"] == "0"
