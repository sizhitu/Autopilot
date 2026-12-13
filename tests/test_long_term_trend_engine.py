import numpy as np
import pandas as pd

from trading_tool.long_term_trend import TrendConfig, analyze, walk_forward
from trading_tool.long_term_trend.engine import _confirmed_pivots


def make_bars(n, freq, trend=0.8):
    if freq == "MONTH_END":
        idx = pd.date_range("2000-01-01", periods=n, freq=pd.offsets.MonthEnd())
    else:
        idx = pd.date_range("2000-01-01", periods=n, freq=freq)
    t = np.arange(n, dtype=float)
    close = 30 + trend * t + 1.4 * np.sin(t * 0.75)
    open_ = close - 0.25 * np.cos(t)
    high = np.maximum(open_, close) + 0.8
    low = np.minimum(open_, close) - 0.8
    volume = 1_000_000 + np.where(close >= open_, 250_000, 0) + (t % 7) * 1000
    return pd.DataFrame({
        "date": idx, "open": open_, "high": high, "low": low,
        "close": close, "volume": volume,
    })


def test_pivot_is_not_confirmed_until_right_bars_exist():
    values = pd.Series([1, 2, 5, 3, 2, 4, 1], dtype=float)
    not_yet_confirmed = _confirmed_pivots(values.iloc[:4], left=2, right=2, kind="high")
    assert not_yet_confirmed == []
    pivots = _confirmed_pivots(values, left=2, right=2, kind="high")
    assert pivots[0] == (2, 5.0, 4)


def test_insufficient_data_never_emits_candidate():
    result = analyze(make_bars(18, "MONTH_END"), make_bars(40, "W-FRI"))
    assert result.direction == "INSUFFICIENT_DATA"
    assert result.tier == "NONE"
    assert result.score is None


def test_daily_input_cannot_change_trend_decision():
    monthly = make_bars(48, "MONTH_END")
    weekly = make_bars(180, "W-FRI")
    daily = make_bars(500, "B")
    baseline = analyze(monthly, weekly)
    with_daily = analyze(monthly, weekly, daily=daily)
    assert baseline.to_dict() == with_daily.to_dict()


def test_walk_forward_rows_are_asof_weekly_and_never_future_dated():
    monthly = make_bars(60, "MONTH_END")
    weekly = make_bars(240, "W-FRI")
    result = walk_forward(monthly, weekly, start_after=100)
    assert not result.empty
    assert result["date"].is_monotonic_increasing
    assert (pd.to_datetime(result["date"]) <= weekly["date"].max()).all()


def test_future_append_does_not_change_past_snapshot():
    monthly = make_bars(48, "MONTH_END")
    weekly = make_bars(180, "W-FRI")
    cutoff = weekly.iloc[:130]
    asof_monthly = monthly.loc[monthly["date"] <= cutoff["date"].max()]
    snapshot = analyze(monthly, cutoff).to_dict()
    reference = analyze(asof_monthly, cutoff).to_dict()
    extended = analyze(monthly, weekly).to_dict()
    assert snapshot == reference
    assert snapshot["as_of"] < extended["as_of"]


def test_bad_ohlcv_is_rejected():
    weekly = make_bars(100, "W-FRI")
    weekly.loc[3, "high"] = weekly.loc[3, "low"] - 1
    try:
        analyze(make_bars(30, "MONTH_END"), weekly)
    except ValueError as exc:
        assert "invalid high" in str(exc)
    else:
        raise AssertionError("invalid OHLCV should be rejected")
