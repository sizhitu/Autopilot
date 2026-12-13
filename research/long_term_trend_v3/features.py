"""V3 research-only trend-quality features; no production integration."""
from __future__ import annotations

import numpy as np
import pandas as pd


def _ordered_bars(weekly: pd.DataFrame) -> pd.DataFrame:
    frame = weekly.copy()
    if "date" in frame.columns:
        frame["date"] = pd.to_datetime(frame["date"])
        frame = frame.sort_values("date")
    elif not isinstance(frame.index, pd.DatetimeIndex):
        raise ValueError("weekly bars require a date column or DatetimeIndex")
    else:
        frame = frame.sort_index()
    required = {"high", "low", "close"}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError(f"weekly bars missing columns: {sorted(missing)}")
    return frame


def trend_persistence(weekly: pd.DataFrame, periods: int = 26) -> dict:
    """As-of persistence from close-to-close weekly returns; no future bars."""
    if periods < 2:
        raise ValueError("periods must be >= 2")
    bars = _ordered_bars(weekly)
    returns = pd.to_numeric(bars["close"], errors="coerce").pct_change().tail(periods).dropna()
    if len(returns) < periods:
        return {
            "positive_week_share": None,
            "negative_week_share": None,
            "longest_positive_run": None,
            "longest_negative_run": None,
            "observed_weeks": int(len(returns)),
        }
    signs = returns.gt(0).to_numpy()
    neg = returns.lt(0).to_numpy()

    def longest(mask: np.ndarray) -> int:
        best = run = 0
        for value in mask:
            run = run + 1 if value else 0
            best = max(best, run)
        return int(best)

    return {
        "positive_week_share": float(signs.mean()),
        "negative_week_share": float(neg.mean()),
        "longest_positive_run": longest(signs),
        "longest_negative_run": longest(neg),
        "observed_weeks": int(len(returns)),
    }


def pullback_quality(weekly: pd.DataFrame, periods: int = 26, atr_periods: int = 26) -> dict:
    """Measure drawdown, time since trailing high, recovery, and range expansion."""
    if periods < 2 or atr_periods < 2:
        raise ValueError("periods and atr_periods must be >= 2")
    bars = _ordered_bars(weekly)
    if len(bars) < max(periods, atr_periods) + 1:
        return {
            "drawdown_from_trailing_high": None,
            "weeks_since_trailing_high": None,
            "recovery_from_trailing_low": None,
            "range_to_median_range": None,
        }
    window = bars.tail(periods)
    peak_pos = int(np.nanargmax(pd.to_numeric(window["high"], errors="coerce").to_numpy()))
    peak = float(window["high"].iloc[peak_pos])
    close = float(window["close"].iloc[-1])
    low_since_peak = float(window["low"].iloc[peak_pos:].min())
    elapsed = int(len(window) - 1 - peak_pos)
    recovery = (close / low_since_peak - 1.0) if low_since_peak > 0 else None

    previous_close = pd.to_numeric(bars["close"], errors="coerce").shift(1)
    true_range = pd.concat([
        pd.to_numeric(bars["high"], errors="coerce") - pd.to_numeric(bars["low"], errors="coerce"),
        (pd.to_numeric(bars["high"], errors="coerce") - previous_close).abs(),
        (pd.to_numeric(bars["low"], errors="coerce") - previous_close).abs(),
    ], axis=1).max(axis=1)
    recent_range = true_range.tail(atr_periods)
    median_range = float(recent_range.median())
    current_range = float(true_range.iloc[-1])
    range_ratio = current_range / median_range if median_range > 0 else None
    return {
        "drawdown_from_trailing_high": close / peak - 1.0 if peak > 0 else None,
        "weeks_since_trailing_high": elapsed,
        "recovery_from_trailing_low": recovery,
        "range_to_median_range": range_ratio,
    }


def close_to_close_volume_participation(weekly: pd.DataFrame, periods: int = 26) -> dict:
    """Compare mean volume on positive/negative close-to-close weeks."""
    if periods < 2:
        raise ValueError("periods must be >= 2")
    bars = _ordered_bars(weekly)
    if "volume" not in bars.columns:
        return {"up_down_volume_ratio": None, "volume_observations": 0}
    close = pd.to_numeric(bars["close"], errors="coerce")
    volume = pd.to_numeric(bars["volume"], errors="coerce")
    change = close.pct_change()
    frame = pd.DataFrame({"change": change, "volume": volume}).tail(periods)
    frame = frame.replace([np.inf, -np.inf], np.nan).dropna()
    frame = frame.loc[frame["volume"] > 0]
    up = frame.loc[frame["change"] > 0, "volume"]
    down = frame.loc[frame["change"] < 0, "volume"]
    ratio = float(up.mean() / down.mean()) if len(up) and len(down) and float(down.mean()) > 0 else None
    return {"up_down_volume_ratio": ratio, "volume_observations": int(len(frame))}


def trend_episodes(
    states: pd.DataFrame,
    phase_column: str = "confirmed_phase",
    eligible_phases: tuple[str, ...] = ("FORMING", "CONTINUING", "ACCELERATING"),
    reentry_gap_weeks: int = 0,
) -> pd.DataFrame:
    """Collapse contiguous eligible weekly states into distinct episodes per symbol."""
    if reentry_gap_weeks < 0:
        raise ValueError("reentry_gap_weeks must be >= 0")
    columns = ["symbol", "episode_start", "episode_end", "signal_count", "first_phase", "last_phase"]
    if states is None or states.empty:
        return pd.DataFrame(columns=columns)
    if phase_column not in states or "as_of" not in states:
        raise ValueError("states require as_of and the selected phase column")
    frame = states.copy()
    if "symbol" not in frame:
        frame["symbol"] = "UNKNOWN"
    frame["as_of"] = pd.to_datetime(frame["as_of"])
    frame = frame.sort_values(["symbol", "as_of"])
    rows = []
    for symbol, group in frame.groupby("symbol", sort=False):
        current = []
        previous_date = None
        for row in group.to_dict("records"):
            date = row["as_of"]
            eligible = row[phase_column] in eligible_phases
            gap = ((date - previous_date).days / 7.0) if previous_date is not None else None
            if not eligible or (current and gap is not None and gap > 1.8 + reentry_gap_weeks):
                if current:
                    rows.append({
                        "symbol": symbol,
                        "episode_start": current[0]["as_of"].date().isoformat(),
                        "episode_end": current[-1]["as_of"].date().isoformat(),
                        "signal_count": len(current),
                        "first_phase": current[0][phase_column],
                        "last_phase": current[-1][phase_column],
                    })
                    current = []
            if eligible:
                current.append(row)
            previous_date = date
        if current:
            rows.append({
                "symbol": symbol,
                "episode_start": current[0]["as_of"].date().isoformat(),
                "episode_end": current[-1]["as_of"].date().isoformat(),
                "signal_count": len(current),
                "first_phase": current[0][phase_column],
                "last_phase": current[-1][phase_column],
            })
    return pd.DataFrame(rows, columns=columns)
