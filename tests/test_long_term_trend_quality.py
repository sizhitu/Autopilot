import numpy as np
import pandas as pd
import pytest

from trading_tool.long_term_trend.quality import analyze_trend_quality


def make_weekly(n=40):
    dates = pd.date_range("2020-01-03", periods=n, freq="W-FRI")
    close = 50 + np.arange(n, dtype=float) * 0.5 + np.sin(np.arange(n)) * 0.2
    open_ = close - 0.1
    high = np.maximum(open_, close) + 0.5
    low = np.minimum(open_, close) - 0.5
    volume = np.full(n, 1_000_000.0)
    volume[1::2] = 1_400_000.0
    return pd.DataFrame({
        "date": dates, "open": open_, "high": high, "low": low,
        "close": close, "volume": volume,
    })


def test_quality_returns_continuous_diagnostics_without_composite_score():
    result = analyze_trend_quality(make_weekly(), periods=26)
    assert result["status"] == "OK"
    assert result["observed_weekly_returns"] == 26
    assert result["drawdown_from_trailing_high"] <= 0
    assert result["weeks_since_trailing_high"] >= 0
    assert result["current_true_range_to_prior_median"] > 0
    assert "score" not in result and "signal" not in result and "phase" not in result


def test_volume_uses_close_to_close_direction_not_candle_body():
    bars = make_weekly()
    # Force all candle bodies green while alternating close-to-close returns.
    bars.loc[::2, "close"] = bars.loc[::2, "close"] - 0.4
    bars["open"] = bars["close"] - 0.2
    bars["high"] = bars[["open", "close"]].max(axis=1) + 0.5
    bars["low"] = bars[["open", "close"]].min(axis=1) - 0.5
    result = analyze_trend_quality(bars, periods=26, min_volume_observations_per_side=2)
    assert result["up_volume_observations"] > 0
    assert result["down_volume_observations"] > 0
    assert result["close_to_close_up_down_volume_ratio"] is not None


def test_current_range_is_compared_with_prior_bars_not_itself():
    bars = make_weekly()
    bars.loc[bars.index[-1], "high"] += 8
    bars.loc[bars.index[-1], "low"] -= 8
    result = analyze_trend_quality(bars, periods=26)
    assert result["current_true_range_to_prior_median"] > 5


def test_latest_trailing_high_retest_resets_elapsed_weeks():
    bars = make_weekly()
    bars.loc[bars.index[-1], "high"] = bars["high"].max() + 2
    bars.loc[bars.index[-1], "close"] = bars.loc[bars.index[-1], "high"] - 0.1
    result = analyze_trend_quality(bars, periods=26)
    assert result["weeks_since_trailing_high"] == 0


def test_insufficient_history_fails_closed():
    result = analyze_trend_quality(make_weekly(10), periods=26)
    assert result["status"] == "INSUFFICIENT_DATA"
    assert result["drawdown_from_trailing_high"] is None


def test_missing_weekly_interval_is_rejected():
    bars = make_weekly()
    bars = bars.drop(index=bars.index[15])
    with pytest.raises(ValueError, match="missing or irregular"):
        analyze_trend_quality(bars, periods=26)


def test_invalid_ohlc_is_rejected():
    bars = make_weekly()
    bars.loc[bars.index[-1], "high"] = bars.loc[bars.index[-1], "low"] - 1
    with pytest.raises(ValueError, match="invalid high"):
        analyze_trend_quality(bars, periods=26)


def test_future_rows_do_not_change_historical_asof_result():
    bars = make_weekly(50)
    asof = bars.iloc[:40].copy()
    expected = analyze_trend_quality(asof, periods=26)
    changed_future = bars.copy()
    changed_future.loc[40:, ["open", "high", "low", "close", "volume"]] *= 10
    actual = analyze_trend_quality(changed_future.iloc[:40], periods=26)
    assert expected == actual


def test_missing_volume_keeps_volume_feature_missing_but_other_features_work():
    bars = make_weekly().drop(columns=["volume"])
    result = analyze_trend_quality(bars, periods=26)
    assert result["status"] == "OK"
    assert result["close_to_close_up_down_volume_ratio"] is None
    assert result["drawdown_from_trailing_high"] is not None



def test_flat_price_history_keeps_zero_baseline_range_ratio_undefined():
    bars = make_weekly(40)
    bars["open"] = 100.0
    bars["high"] = 100.0
    bars["low"] = 100.0
    bars["close"] = 100.0
    result = analyze_trend_quality(bars, periods=26)
    assert result["status"] == "OK"
    assert result["range_baseline_observations"] == 26
    assert result["current_true_range_to_prior_median"] is None


@pytest.mark.parametrize("seed", range(50))
def test_randomized_ohlcv_paths_preserve_diagnostic_invariants(seed):
    rng = np.random.default_rng(seed)
    n = 80
    dates = pd.date_range("2015-01-02", periods=n, freq="W-FRI")
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.001, 0.035, n)))
    open_ = close * np.exp(rng.normal(0.0, 0.012, n))
    high = np.maximum(open_, close) * (1.0 + rng.uniform(0.001, 0.04, n))
    low = np.minimum(open_, close) * (1.0 - rng.uniform(0.001, 0.04, n))
    volume = np.exp(rng.normal(13.0, 0.8, n))
    bars = pd.DataFrame({
        "date": dates, "open": open_, "high": high, "low": low,
        "close": close, "volume": volume,
    })
    result = analyze_trend_quality(bars, periods=26)
    assert result["status"] == "OK"
    assert result["observed_weekly_returns"] == 26
    assert result["range_baseline_observations"] == 26
    assert -1.0 <= result["drawdown_from_trailing_high"] <= 0.0
    assert result["weeks_since_trailing_high"] in range(26)
    assert result["recovery_from_low_since_high"] >= 0.0
    ratio = result["close_to_close_up_down_volume_ratio"]
    assert ratio is None or (np.isfinite(ratio) and ratio > 0)
    expansion = result["current_true_range_to_prior_median"]
    assert expansion is None or (np.isfinite(expansion) and expansion > 0)
