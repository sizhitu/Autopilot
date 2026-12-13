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
    returns = (
        pd.to_numeric(bars["close"], errors="coerce")
        .pct_change()
        .tail(periods)
        .replace([np.inf, -np.inf], np.nan)
        .dropna()
    )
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
    highs = pd.to_numeric(window["high"], errors="coerce").to_numpy(dtype=float)
    valid_highs = np.flatnonzero(np.isfinite(highs))
    close_values = pd.to_numeric(window["close"], errors="coerce").to_numpy(dtype=float)
    low_values = pd.to_numeric(window["low"], errors="coerce").to_numpy(dtype=float)
    if not len(valid_highs) or not np.isfinite(close_values[-1]):
        peak_pos = None
        peak = close = low_since_peak = None
        elapsed = None
        recovery = None
    else:
        peak_pos = int(valid_highs[np.argmax(highs[valid_highs])])
        peak = float(highs[peak_pos])
        close = float(close_values[-1])
        lows_after_peak = low_values[peak_pos:]
        valid_lows = lows_after_peak[np.isfinite(lows_after_peak)]
        low_since_peak = float(valid_lows.min()) if len(valid_lows) else None
        elapsed = int(len(window) - 1 - peak_pos)
        recovery = (
            close / low_since_peak - 1.0
            if low_since_peak is not None and low_since_peak > 0 else None
        )

    previous_close = pd.to_numeric(bars["close"], errors="coerce").shift(1)
    true_range = pd.concat([
        pd.to_numeric(bars["high"], errors="coerce") - pd.to_numeric(bars["low"], errors="coerce"),
        (pd.to_numeric(bars["high"], errors="coerce") - previous_close).abs(),
        (pd.to_numeric(bars["low"], errors="coerce") - previous_close).abs(),
    ], axis=1).max(axis=1)
    # Compare the latest completed bar with the preceding distribution; do not
    # let the observation being tested inflate its own reference baseline.
    prior_range = true_range.iloc[-(atr_periods + 1):-1]
    median_range = float(prior_range.median()) if prior_range.notna().any() else float("nan")
    current_range = float(true_range.iloc[-1]) if pd.notna(true_range.iloc[-1]) else float("nan")
    range_ratio = (
        current_range / median_range
        if np.isfinite(current_range) and np.isfinite(median_range) and median_range > 0
        else None
    )
    return {
        "drawdown_from_trailing_high": close / peak - 1.0 if peak is not None and peak > 0 and close is not None else None,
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
    """Collapse eligible weekly states; optionally bridge a fixed number of non-eligible weeks."""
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
    max_elapsed_weeks = 1 + reentry_gap_weeks
    for symbol, group in frame.groupby("symbol", sort=False):
        current = []
        for row in group.to_dict("records"):
            if row[phase_column] not in eligible_phases:
                continue
            date = row["as_of"]
            gap = ((date - current[-1]["as_of"]).days / 7.0) if current else None
            if current and gap > max_elapsed_weeks + 0.01:
                rows.append({
                    "symbol": symbol,
                    "episode_start": current[0]["as_of"].date().isoformat(),
                    "episode_end": current[-1]["as_of"].date().isoformat(),
                    "signal_count": len(current),
                    "first_phase": current[0][phase_column],
                    "last_phase": current[-1][phase_column],
                })
                current = []
            current.append(row)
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



def episode_forward_outcomes(
    outcomes: pd.DataFrame,
    phase_column: str = "confirmed_phase",
    eligible_phases: tuple[str, ...] = ("FORMING", "CONTINUING", "ACCELERATING"),
    reentry_gap_weeks: int = 0,
) -> pd.DataFrame:
    """Keep one next-week-open outcome per distinct eligible trend episode.

    The supplied outcomes must already be generated point-in-time, with a
    separate row for each symbol, signal date, and forward horizon. This helper
    does not recalculate labels; it removes repeated weekly snapshots by keeping
    only the first eligible observation in each episode.
    """
    required = {"symbol", "signal_date", phase_column, "horizon_weeks"}
    missing = required.difference(outcomes.columns)
    if missing:
        raise ValueError(f"outcomes missing columns: {sorted(missing)}")
    if outcomes.empty:
        return outcomes.copy()
    states = outcomes[["symbol", "signal_date", phase_column]].drop_duplicates()
    states = states.rename(columns={"signal_date": "as_of"})
    episodes = trend_episodes(
        states,
        phase_column=phase_column,
        eligible_phases=eligible_phases,
        reentry_gap_weeks=reentry_gap_weeks,
    )
    if episodes.empty:
        return outcomes.iloc[0:0].copy()
    episodes = episodes.rename(columns={"episode_start": "signal_date"})
    selected = outcomes.merge(
        episodes,
        on=["symbol", "signal_date"],
        how="inner",
        validate="many_to_one",
    )
    selected["episode_id"] = (
        selected["symbol"].astype(str) + ":" + selected["signal_date"].astype(str)
    )
    return selected.sort_values(["symbol", "signal_date", "horizon_weeks"]).reset_index(drop=True)
