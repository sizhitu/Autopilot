from datetime import date, datetime
from zoneinfo import ZoneInfo

import pandas as pd

import data_fetcher


def test_us_expected_session_date_uses_new_york_dst_and_close_time():
    before_close = datetime(2026, 11, 13, 15, 30, tzinfo=ZoneInfo("America/New_York"))
    after_close = datetime(2026, 11, 13, 16, 30, tzinfo=ZoneInfo("America/New_York"))

    assert data_fetcher._expected_session_date("us", before_close) == date(2026, 11, 12)
    assert data_fetcher._expected_session_date("us", after_close) == date(2026, 11, 13)
    assert before_close.utcoffset().total_seconds() == -5 * 3600


def test_us_bar_one_missed_trading_day_is_stale(monkeypatch):
    monkeypatch.setattr(data_fetcher, "_expected_session_date", lambda market="us": date(2026, 11, 12))

    assert data_fetcher._bar_is_stale(date(2026, 11, 11), "us")
    assert not data_fetcher._bar_is_stale(date(2026, 11, 12), "us")


def test_stale_yahoo_history_does_not_splice_different_provider_prices(monkeypatch):
    dates = pd.date_range(end="2026-11-11", periods=100, freq="B")
    timestamps = [int(ts.tz_localize("America/New_York").timestamp()) for ts in dates]
    quote = {
        "open": [100.0] * len(dates),
        "high": [101.0] * len(dates),
        "low": [99.0] * len(dates),
        "close": [100.0] * len(dates),
        "volume": [1000] * len(dates),
    }
    payload = {
        "chart": {
            "result": [{
                "timestamp": timestamps,
                "indicators": {"quote": [quote]},
                "meta": {},
            }],
            "error": None,
        }
    }

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return payload

    class Session:
        @staticmethod
        def get(*args, **kwargs):
            return Response()

    monkeypatch.setattr(data_fetcher, "_expected_session_date", lambda market="us": date(2026, 11, 12))
    monkeypatch.setattr(data_fetcher, "_yahoo_in_cooldown", lambda: False)
    monkeypatch.setattr(data_fetcher, "_clear_yahoo_cooldown", lambda: None)
    monkeypatch.setattr(data_fetcher, "_trigger_yahoo_cooldown", lambda: None)

    fallback = pd.DataFrame([{
        "date": pd.Timestamp("2026-11-12"),
        "open": 102.0,
        "high": 103.0,
        "low": 101.0,
        "close": 102.0,
        "volume": 1200.0,
    }])
    called = {"nasdaq": 0}

    def nasdaq(self, symbol, days):
        called["nasdaq"] += 1
        return fallback

    def stooq(self, symbol, days):
        raise RuntimeError("not available in this test")

    monkeypatch.setattr(data_fetcher.DataFetcher, "_fetch_us_stock_nasdaq", nasdaq)
    monkeypatch.setattr(data_fetcher.DataFetcher, "_fetch_stooq", stooq)

    fetcher = data_fetcher.DataFetcher()
    fetcher.session = Session()
    result = fetcher.fetch_us_stock("AAPL", days=300)

    assert called["nasdaq"] == 1
    assert data_fetcher._df_last_date(result) == date(2026, 11, 11)
    assert len(result) == 100



def test_stale_full_yahoo_history_returns_without_slow_fallback(monkeypatch):
    dates = pd.date_range(end="2026-11-11", periods=270, freq="B")
    timestamps = [int(ts.tz_localize("America/New_York").timestamp()) for ts in dates]
    quote = {
        "open": [100.0] * len(dates),
        "high": [101.0] * len(dates),
        "low": [99.0] * len(dates),
        "close": [100.0] * len(dates),
        "volume": [1000] * len(dates),
    }
    payload = {"chart": {"result": [{
        "timestamp": timestamps,
        "indicators": {"quote": [quote]},
        "meta": {},
    }], "error": None}}

    class Response:
        status_code = 200

        @staticmethod
        def json():
            return payload

    class Session:
        @staticmethod
        def get(*args, **kwargs):
            return Response()

    monkeypatch.setattr(data_fetcher, "_expected_session_date", lambda market="us": date(2026, 11, 12))
    monkeypatch.setattr(data_fetcher, "_yahoo_in_cooldown", lambda: False)
    monkeypatch.setattr(data_fetcher, "_clear_yahoo_cooldown", lambda: None)
    monkeypatch.setattr(data_fetcher, "_trigger_yahoo_cooldown", lambda: None)

    def should_not_call(*args, **kwargs):
        raise AssertionError("long Yahoo history must not wait on fallback providers")

    monkeypatch.setattr(data_fetcher.DataFetcher, "_fetch_stooq", should_not_call)
    monkeypatch.setattr(data_fetcher.DataFetcher, "_fetch_us_stock_nasdaq", should_not_call)

    fetcher = data_fetcher.DataFetcher()
    fetcher.session = Session()
    result = fetcher.fetch_us_stock("AAPL", days=300)

    assert len(result) == 270
    assert data_fetcher._df_last_date(result) == date(2026, 11, 11)


def test_stooq_long_history_is_preferred_before_short_nasdaq_fallback(monkeypatch):
    class Response:
        status_code = 429

    class Session:
        @staticmethod
        def get(*args, **kwargs):
            return Response()

    monkeypatch.setattr(data_fetcher, "_yahoo_in_cooldown", lambda: False)
    monkeypatch.setattr(data_fetcher, "_trigger_yahoo_cooldown", lambda: None)

    stooq = pd.DataFrame({
        "date": pd.date_range(end="2026-11-12", periods=270, freq="B"),
        "open": [100.0] * 270,
        "high": [101.0] * 270,
        "low": [99.0] * 270,
        "close": [100.0] * 270,
        "volume": [1000.0] * 270,
    })

    monkeypatch.setattr(data_fetcher.DataFetcher, "_fetch_stooq", lambda self, symbol, days: stooq)

    def should_not_call(*args, **kwargs):
        raise AssertionError("Nasdaq short-history fallback must not run when Stooq has long history")

    monkeypatch.setattr(data_fetcher.DataFetcher, "_fetch_us_stock_nasdaq", should_not_call)

    fetcher = data_fetcher.DataFetcher()
    fetcher.session = Session()
    result = fetcher.fetch_us_stock("AAPL", days=300)

    assert len(result) == 270
    assert data_fetcher._df_last_date(result) == date(2026, 11, 12)


def _yahoo_payload(timestamp, *, close=None, adjclose=None, regular_price=123.0,
                   regular_time=None, timezone_name="America/New_York"):
    quote = {
        "open": [120.0],
        "high": [125.0],
        "low": [119.0],
        "close": [close],
        "volume": [1000],
    }
    meta = {
        "exchangeTimezoneName": timezone_name,
        "regularMarketPrice": regular_price,
    }
    if regular_time is not None:
        meta["regularMarketTime"] = regular_time
    indicators = {"quote": [quote]}
    if adjclose is not None:
        indicators["adjclose"] = [{"adjclose": [adjclose]}]
    return {"timestamp": [timestamp], "indicators": indicators, "meta": meta}


def test_yahoo_chart_frame_preserves_datetime_date_dtype():
    bar_ts = int(datetime(2026, 12, 9, 21, 0, tzinfo=ZoneInfo("UTC")).timestamp())
    frame = data_fetcher._parse_yahoo_chart_frame(
        _yahoo_payload(bar_ts, close=120.0, adjclose=120.0)
    )

    assert pd.api.types.is_datetime64_any_dtype(frame["date"])
    assert frame["date"].iloc[0].strftime("%Y-%m-%d") == "2026-12-09"


def test_yahoo_epoch_uses_exchange_timezone_for_us_daily_bar():
    # 01:00 UTC on Dec 9 is still Dec 8 in New York (20:00 ET).
    ts = int(datetime(2026, 12, 9, 1, 0, tzinfo=ZoneInfo("UTC")).timestamp())
    assert data_fetcher._yahoo_exchange_date(ts, "America/New_York") == "2026-12-08"


def test_regular_market_price_only_fills_matching_regular_session_day():
    bar_ts = int(datetime(2026, 12, 9, 21, 0, tzinfo=ZoneInfo("UTC")).timestamp())
    matching_rmt = int(datetime(2026, 12, 9, 21, 30, tzinfo=ZoneInfo("UTC")).timestamp())
    stale_rmt = int(datetime(2026, 12, 10, 5, 30, tzinfo=ZoneInfo("UTC")).timestamp())

    matching = data_fetcher._parse_yahoo_chart_frame(
        _yahoo_payload(bar_ts, close=None, regular_time=matching_rmt)
    )
    stale = data_fetcher._parse_yahoo_chart_frame(
        _yahoo_payload(bar_ts, close=None, regular_time=stale_rmt)
    )

    assert len(matching) == 1
    assert matching.iloc[-1]["close"] == 123.0
    assert len(stale) == 0


def test_adjusted_close_missing_is_not_filled_with_unadjusted_regular_price():
    bar_ts = int(datetime(2026, 12, 9, 21, 0, tzinfo=ZoneInfo("UTC")).timestamp())
    matching_rmt = int(datetime(2026, 12, 9, 21, 30, tzinfo=ZoneInfo("UTC")).timestamp())
    payload = _yahoo_payload(
        bar_ts, close=120.0, adjclose=None, regular_price=123.0,
        regular_time=matching_rmt,
    )
    # Presence of adjclose indicator with a missing value must not be confused
    # with absence of an adjusted series.
    payload["indicators"]["adjclose"] = [{"adjclose": [None]}]
    frame = data_fetcher._parse_yahoo_chart_frame(payload)
    assert len(frame) == 0


def test_adjusted_ohlc_uses_same_adjustment_factor_as_adjusted_close():
    bar_ts = int(datetime(2026, 12, 9, 21, 0, tzinfo=ZoneInfo("UTC")).timestamp())
    payload = _yahoo_payload(bar_ts, close=100.0, adjclose=80.0)
    frame = data_fetcher._parse_yahoo_chart_frame(payload)

    assert frame.iloc[-1]["close"] == 80.0
    assert frame.iloc[-1]["open"] == 96.0
    assert frame.iloc[-1]["high"] == 100.0
    assert frame.iloc[-1]["low"] == 95.2


def test_us_overnight_and_20_to_21_pause_do_not_move_daily_session_boundary():
    zone = ZoneInfo("America/New_York")
    before_close = datetime(2026, 12, 9, 15, 59, tzinfo=zone)
    pause = datetime(2026, 12, 9, 20, 30, tzinfo=zone)
    overnight = datetime(2026, 12, 9, 22, 0, tzinfo=zone)

    assert data_fetcher._expected_session_date("us", before_close) == date(2026, 12, 8)
    assert data_fetcher._expected_session_date("us", pause) == date(2026, 12, 9)
    assert data_fetcher._expected_session_date("us", overnight) == date(2026, 12, 9)


def test_quote_analysis_cache_requires_latest_expected_session_date(monkeypatch):
    monkeypatch.setattr(
        data_fetcher, "_expected_session_date",
        lambda market="us": date(2026, 12, 9) if market == "us" else date(2026, 12, 8),
    )

    assert data_fetcher.quote_cache_is_fresh("2026-12-09", "ASTS")
    assert not data_fetcher.quote_cache_is_fresh("2026-12-08", "ASTS")
    assert data_fetcher.quote_cache_is_fresh("2026-12-08", "600519")
    assert not data_fetcher.quote_cache_is_fresh("not-a-date", "ASTS")


def test_quote_analysis_cache_freshness_uses_regular_us_close_boundary(monkeypatch):
    before_close = datetime(2026, 12, 9, 15, 59, tzinfo=ZoneInfo("America/New_York"))
    after_close = datetime(2026, 12, 9, 16, 1, tzinfo=ZoneInfo("America/New_York"))
    expected_session_date = data_fetcher._expected_session_date
    monkeypatch.setattr(
        data_fetcher, "_expected_session_date",
        lambda market="us": expected_session_date("us", before_close),
    )
    assert data_fetcher.quote_cache_is_fresh("2026-12-08", "ETN")
    monkeypatch.setattr(
        data_fetcher, "_expected_session_date",
        lambda market="us": expected_session_date("us", after_close),
    )
    assert not data_fetcher.quote_cache_is_fresh("2026-12-08", "ETN")
    assert data_fetcher.quote_cache_is_fresh("2026-12-09", "ETN")


def test_invalidate_kline_cache_clears_only_requested_symbol():
    data_fetcher._KLINE_CACHE.clear()
    data_fetcher._KLINE_CACHE_TS.clear()
    data_fetcher._KLINE_CACHE[("OUST", 300)] = pd.DataFrame({"close": [28.94]})
    data_fetcher._KLINE_CACHE_TS[("OUST", 300)] = 1.0
    data_fetcher._KLINE_CACHE[("ETN", 300)] = pd.DataFrame({"close": [350.0]})
    data_fetcher._KLINE_CACHE_TS[("ETN", 300)] = 1.0

    data_fetcher.invalidate_kline_cache("OUST")

    assert ("OUST", 300) not in data_fetcher._KLINE_CACHE
    assert ("OUST", 300) not in data_fetcher._KLINE_CACHE_TS
    assert ("ETN", 300) in data_fetcher._KLINE_CACHE
    assert ("ETN", 300) in data_fetcher._KLINE_CACHE_TS


def test_quote_handler_does_not_shadow_module_cache_invalidator():
    import ast
    from pathlib import Path

    source = Path("trading_tool/web_app.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    quote_handler = next(
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "_get_quote_unlocked"
    )
    local_imports = [
        alias.name
        for node in ast.walk(quote_handler)
        if isinstance(node, ast.ImportFrom) and node.module == "data_fetcher"
        for alias in node.names
    ]
    assert "invalidate_kline_cache" not in local_imports
