import numpy as np
import pandas as pd
import pytest

from research.long_term_trend_v3.features import (
    close_to_close_volume_participation,
    pullback_quality,
    trend_episodes,
    trend_persistence,
)


def bars(close, high=None, low=None, volume=None):
    close = np.asarray(close, dtype=float)
    n = len(close)
    high = np.asarray(high if high is not None else close + 1, dtype=float)
    low = np.asarray(low if low is not None else close - 1, dtype=float)
    volume = np.asarray(volume if volume is not None else np.full(n, 100.0), dtype=float)
    return pd.DataFrame({
        "date": pd.date_range("2020-01-03", periods=n, freq="W-FRI"),
        "high": high, "low": low, "close": close, "volume": volume,
    })


def test_persistence_uses_close_to_close_returns_and_counts_runs():
    result = trend_persistence(bars([10, 11, 12, 11, 10, 11, 12, 13]), periods=7)
    assert result["positive_week_share"] == pytest.approx(4 / 7)
    assert result["negative_week_share"] == pytest.approx(3 / 7)
    assert result["longest_positive_run"] == 2
    assert result["longest_negative_run"] == 2


def test_persistence_returns_null_when_history_is_insufficient():
    result = trend_persistence(bars([10, 11, 12]), periods=5)
    assert result["positive_week_share"] is None
    assert result["observed_weeks"] == 2


def test_pullback_quality_measures_current_drawdown_and_duration():
    frame = bars([10, 11, 12, 11, 10, 10.5], high=[11, 12, 13, 12, 11, 11])
    result = pullback_quality(frame, periods=5, atr_periods=5)
    assert result["drawdown_from_trailing_high"] == pytest.approx(10.5 / 13 - 1)
    assert result["weeks_since_trailing_high"] == 4
    assert result["recovery_from_trailing_low"] == pytest.approx(10.5 / 9 - 1)


def test_volume_participation_uses_close_to_close_direction_not_candle_body():
    frame = bars([10, 11, 10, 12], volume=[100, 200, 300, 400])
    # Deliberately set candle bodies opposite to close-to-close direction.
    frame["open"] = [10, 12, 9, 13]
    result = close_to_close_volume_participation(frame, periods=3)
    assert result["up_down_volume_ratio"] == pytest.approx(200 / 300)
    assert result["volume_observations"] == 3


def test_volume_missing_or_zero_down_volume_does_not_invent_ratio():
    frame = bars([10, 11, 12], volume=[100, np.nan, 300])
    result = close_to_close_volume_participation(frame, periods=2)
    assert result["up_down_volume_ratio"] is None


def test_episode_grouping_collapses_adjacent_eligible_states():
    states = pd.DataFrame({
        "symbol": ["AAA"] * 7,
        "as_of": pd.date_range("2022-01-07", periods=7, freq="W-FRI"),
        "confirmed_phase": ["RANGE", "FORMING", "CONTINUING", "ACCELERATING", "DECELERATING", "CONTINUING", "BROKEN"],
    })
    result = trend_episodes(states)
    assert len(result) == 2
    assert result.iloc[0]["signal_count"] == 3
    assert result.iloc[0]["first_phase"] == "FORMING"
    assert result.iloc[0]["last_phase"] == "ACCELERATING"
    assert result.iloc[1]["signal_count"] == 1


def test_episode_gap_sensitivity_is_explicit():
    states = pd.DataFrame({
        "symbol": ["AAA"] * 4,
        "as_of": pd.to_datetime(["2022-01-07", "2022-01-14", "2022-01-28", "2022-02-04"]),
        "confirmed_phase": ["CONTINUING", "RANGE", "CONTINUING", "CONTINUING"],
    })
    base = trend_episodes(states, reentry_gap_weeks=0)
    merged = trend_episodes(states, reentry_gap_weeks=1)
    assert len(base) == 2
    assert len(merged) == 1


def test_episode_grouping_keeps_symbols_separate():
    states = pd.DataFrame({
        "symbol": ["AAA", "BBB", "AAA", "BBB"],
        "as_of": pd.to_datetime(["2022-01-07", "2022-01-07", "2022-01-14", "2022-01-14"]),
        "confirmed_phase": ["CONTINUING"] * 4,
    })
    result = trend_episodes(states)
    assert set(result["symbol"]) == {"AAA", "BBB"}
    assert len(result) == 2
