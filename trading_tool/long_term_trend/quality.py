"""Non-invasive V2 trend-quality diagnostics.

These continuous diagnostics supplement, but never alter, V2 direction, phase,
score, or signal decisions. Input must contain completed weekly OHLCV bars.
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd


def _prepare_weekly(weekly: pd.DataFrame) -> pd.DataFrame:
    if weekly is None or weekly.empty:
        raise ValueError("weekly bars are empty")
    frame = weekly.copy()
    if "date" in frame.columns:
        frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
        if frame["date"].isna().any():
            raise ValueError("weekly bars contain invalid dates")
        frame = frame.sort_values("date").set_index("date")
    else:
        if not isinstance(frame.index, pd.DatetimeIndex):
            raise ValueError("weekly bars require a date column or DatetimeIndex")
        if frame.index.hasnans:
            raise ValueError("weekly bars contain invalid dates")
        frame = frame.sort_index()
    if frame.index.has_duplicates:
        raise ValueError("weekly bars contain duplicate dates")

    required = {"open", "high", "low", "close"}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError(f"weekly bars missing columns: {sorted(missing)}")
    for column in required:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
    values = frame[["open", "high", "low", "close"]].to_numpy(dtype=float)
    valid = np.isfinite(values).all(axis=1) & (values > 0).all(axis=1)
    if not valid.all():
        raise ValueError("weekly bars contain missing, non-finite, or non-positive OHLC")
    tolerance = np.maximum(1e-8, np.max(np.abs(values), axis=1) * 1e-10)
    high = frame["high"].to_numpy(dtype=float)
    low = frame["low"].to_numpy(dtype=float)
    if (high + tolerance < np.max(values[:, [0, 2, 3]], axis=1)).any():
        raise ValueError("weekly bars contain invalid high values")
    if (low - tolerance > np.min(values[:, [0, 2, 3]], axis=1)).any():
        raise ValueError("weekly bars contain invalid low values")

    gaps = frame.index.to_series().diff().dt.days.dropna()
    if not gaps.between(5, 9).all():
        raise ValueError("weekly bars contain a missing or irregular weekly interval")
    return frame


def analyze_trend_quality(
    weekly: pd.DataFrame,
    periods: int = 26,
    min_volume_observations_per_side: int = 3,
) -> dict[str, Any]:
    """Return as-of quality diagnostics using only the supplied completed bars.

    The current bar is included in drawdown/recovery, but excluded from the
    historical median-range baseline. Close-to-close volume direction is used
    instead of candle-body direction. No composite score or trading signal is
    produced.
    """
    if periods < 4:
        raise ValueError("periods must be >= 4")
    if min_volume_observations_per_side < 1:
        raise ValueError("min_volume_observations_per_side must be >= 1")
    bars = _prepare_weekly(weekly)
    empty = {
        "as_of": str(bars.index[-1].date()),
        "status": "INSUFFICIENT_DATA",
        "periods": int(periods),
        "observed_weekly_returns": 0,
        "close_to_close_up_down_volume_ratio": None,
        "up_volume_observations": 0,
        "down_volume_observations": 0,
        "drawdown_from_trailing_high": None,
        "weeks_since_trailing_high": None,
        "recovery_from_low_since_high": None,
        "current_true_range_to_prior_median": None,
        "range_baseline_observations": 0,
    }
    if len(bars) < periods + 1:
        return empty

    window = bars.tail(periods + 1)
    previous_close = window["close"].shift(1)
    returns = (window["close"] / previous_close - 1.0).iloc[1:]
    valid_returns = returns.replace([np.inf, -np.inf], np.nan).dropna()

    result = dict(empty)
    result["observed_weekly_returns"] = int(len(valid_returns))
    if "volume" in window.columns:
        volume = pd.to_numeric(window["volume"], errors="coerce").iloc[1:]
        frame = pd.DataFrame({"return": returns, "volume": volume}).replace(
            [np.inf, -np.inf], np.nan
        ).dropna()
        frame = frame.loc[frame["volume"] > 0]
        up = frame.loc[frame["return"] > 0, "volume"]
        down = frame.loc[frame["return"] < 0, "volume"]
        result["up_volume_observations"] = int(len(up))
        result["down_volume_observations"] = int(len(down))
        if (
            len(up) >= min_volume_observations_per_side
            and len(down) >= min_volume_observations_per_side
            and float(down.mean()) > 0
        ):
            result["close_to_close_up_down_volume_ratio"] = float(up.mean() / down.mean())

    recent = bars.tail(periods)
    highs = recent["high"].to_numpy(dtype=float)
    peak = float(np.max(highs))
    peak_positions = np.flatnonzero(highs == peak)
    peak_position = int(peak_positions[-1])
    current_close = float(recent["close"].iloc[-1])
    low_since_peak = float(recent["low"].iloc[peak_position:].min())
    elapsed_days = (recent.index[-1] - recent.index[peak_position]).days

    result["drawdown_from_trailing_high"] = current_close / peak - 1.0
    result["weeks_since_trailing_high"] = int(round(elapsed_days / 7.0))
    result["recovery_from_low_since_high"] = (
        current_close / low_since_peak - 1.0 if low_since_peak > 0 else None
    )

    high = bars["high"]
    low = bars["low"]
    close = bars["close"]
    prev = close.shift(1)
    true_range = pd.concat(
        [high - low, (high - prev).abs(), (low - prev).abs()], axis=1
    ).max(axis=1)
    # Compare the current completed bar with the preceding distribution only.
    baseline = true_range.iloc[-(periods + 1):-1].replace(
        [np.inf, -np.inf], np.nan
    ).dropna()
    median_range = float(baseline.median()) if len(baseline) else math.nan
    current_range = float(true_range.iloc[-1])
    result["range_baseline_observations"] = int(len(baseline))
    if np.isfinite(median_range) and median_range > 0:
        result["current_true_range_to_prior_median"] = current_range / median_range

    result["status"] = "OK"
    return result
