"""V3 research-only trend-quality features; no production integration."""
from __future__ import annotations

import numpy as np
import pandas as pd


def _ordered_bars(weekly: pd.DataFrame) -> pd.DataFrame:
    frame = weekly.copy()
    if "date" in frame.columns:
        frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
        if frame["date"].isna().any():
            raise ValueError("weekly bars contain invalid dates")
        frame = frame.sort_values("date")
        if frame["date"].duplicated().any():
            raise ValueError("weekly bars contain duplicate dates")
    elif not isinstance(frame.index, pd.DatetimeIndex):
        raise ValueError("weekly bars require a date column or DatetimeIndex")
    else:
        if frame.index.hasnans:
            raise ValueError("weekly bars contain invalid dates")
        frame = frame.sort_index()
        if frame.index.has_duplicates:
            raise ValueError("weekly bars contain duplicate dates")
    required = {"high", "low", "close"}
    missing = required.difference(frame.columns)
    if missing:
        raise ValueError(f"weekly bars missing columns: {sorted(missing)}")
    return frame


def _weekly_close_returns(bars: pd.DataFrame) -> pd.Series:
    """Close-to-close returns only across normal weekly bar spacing.

    A missing weekly bar must not be interpreted as one unusually large
    weekly move. Holiday weeks of 5–9 calendar days remain valid.
    """
    close = pd.to_numeric(bars["close"], errors="coerce")
    close = close.where(close > 0)
    changes = close.pct_change(fill_method=None)
    dates = (
        pd.to_datetime(bars["date"])
        if "date" in bars.columns else pd.Series(pd.to_datetime(bars.index), index=bars.index)
    )
    gaps = dates.diff().dt.days
    return changes.where(gaps.between(5, 9)).replace([np.inf, -np.inf], np.nan)


def trend_persistence(weekly: pd.DataFrame, periods: int = 26) -> dict:
    """As-of persistence from close-to-close weekly returns; no future bars."""
    if periods < 2:
        raise ValueError("periods must be >= 2")
    bars = _ordered_bars(weekly)
    returns = _weekly_close_returns(bars).tail(periods).dropna()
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
    close_values = pd.to_numeric(window["close"], errors="coerce").to_numpy(dtype=float, copy=True)
    low_values = pd.to_numeric(window["low"], errors="coerce").to_numpy(dtype=float)
    valid_ohlc = (
        np.isfinite(highs) & np.isfinite(low_values) & np.isfinite(close_values)
        & (highs > 0) & (low_values > 0) & (close_values > 0)
        & (highs >= low_values) & (close_values >= low_values)
        & (close_values <= highs)
    )
    valid_highs = np.flatnonzero(valid_ohlc)
    if not len(valid_highs) or not valid_ohlc[-1]:
        peak_pos = None
        peak = close = low_since_peak = None
        elapsed = None
        recovery = None
    else:
        peak = float(np.max(highs[valid_highs]))
        # If the trailing high is retested, age it from the most recent touch.
        peak_pos = int(np.flatnonzero(valid_ohlc & (highs == peak))[-1])
        close = float(close_values[-1])
        lows_after_peak = low_values[peak_pos:]
        valid_lows = lows_after_peak[valid_ohlc[peak_pos:]]
        low_since_peak = float(valid_lows.min()) if len(valid_lows) else None
        if "date" in window.columns:
            observation_dates = pd.to_datetime(window["date"]).reset_index(drop=True)
        else:
            observation_dates = pd.Series(pd.to_datetime(window.index))
        elapsed_days = (observation_dates.iloc[-1] - observation_dates.iloc[peak_pos]).days
        elapsed = max(0, int(round(elapsed_days / 7.0)))
        recovery = (
            close / low_since_peak - 1.0
            if low_since_peak is not None and low_since_peak > 0 else None
        )

    high_series = pd.to_numeric(bars["high"], errors="coerce")
    low_series = pd.to_numeric(bars["low"], errors="coerce")
    close_series = pd.to_numeric(bars["close"], errors="coerce")
    previous_close = close_series.shift(1)
    # A zero, negative, or infinite prior close is not a valid reference.
    # Fall back to the current bar's high-low range instead of letting bad
    # prior data inflate true range.
    previous_close = previous_close.where(
        np.isfinite(previous_close) & previous_close.gt(0)
    )
    true_range = pd.concat([
        high_series - low_series,
        (high_series - previous_close).abs(),
        (low_series - previous_close).abs(),
    ], axis=1).max(axis=1)
    # Never calculate a partial true range from a malformed OHLC bar.
    valid_ohl = (
        np.isfinite(high_series) & np.isfinite(low_series) & np.isfinite(close_series)
        & high_series.gt(0) & low_series.gt(0) & close_series.gt(0)
        & high_series.ge(low_series)
        & close_series.ge(low_series) & close_series.le(high_series)
    )
    true_range = true_range.where(valid_ohl)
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
    change = _weekly_close_returns(bars)
    volume = pd.to_numeric(bars["volume"], errors="coerce")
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
    if frame["symbol"].isna().any():
        raise ValueError("states contain missing symbols")
    frame["as_of"] = pd.to_datetime(frame["as_of"], errors="coerce")
    if frame["as_of"].isna().any():
        raise ValueError("states contain invalid as_of dates")
    if frame.duplicated(["symbol", "as_of"]).any():
        raise ValueError("states contain duplicate symbol/as_of observations")
    frame = frame.sort_values(["symbol", "as_of"])
    rows = []
    for symbol, group in frame.groupby("symbol", sort=False):
        records = group.to_dict("records")
        current = []
        last_eligible_position = None
        for position, row in enumerate(records):
            if row[phase_column] not in eligible_phases:
                continue
            should_split = False
            if current:
                intervening = position - last_eligible_position - 1
                elapsed_days = (row["as_of"] - current[-1]["as_of"]).days
                # Adjacent weekly observations can span 5–9 calendar days
                # because of holidays. A missing bar must not be mistaken for
                # an explicitly observed non-eligible week.
                allowed_intervening = intervening <= reentry_gap_weeks
                expected_max_days = 9 + 7 * max(intervening, 0)
                cadence_ok = 5 <= elapsed_days <= expected_max_days
                intervening_rows_ok = all(
                    records[k][phase_column] not in eligible_phases
                    for k in range(last_eligible_position + 1, position)
                )
                should_split = not (
                    allowed_intervening and cadence_ok and intervening_rows_ok
                )
            if should_split:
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
            last_eligible_position = position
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



def relative_strength(
    stock_weekly: pd.DataFrame,
    benchmark_weekly: pd.DataFrame,
    periods: tuple[int, ...] = (13, 26, 52),
) -> dict:
    """As-of stock return outperformance versus a broad-market/sector benchmark.

    Benchmark bars are backward-aligned to each stock bar; future benchmark
    observations are never used. Returns are expressed as percentage-point
    excess return, not as a predictive probability.
    """
    if not periods or any(int(p) < 1 for p in periods):
        raise ValueError("periods must contain positive weekly lookbacks")
    stock = _ordered_bars(stock_weekly)
    benchmark = _ordered_bars(benchmark_weekly)
    stock_dates = pd.Series(
        pd.to_datetime(stock["date"]).to_numpy() if "date" in stock.columns
        else pd.to_datetime(stock.index).to_numpy()
    )
    benchmark_dates = (
        pd.to_datetime(benchmark["date"]) if "date" in benchmark.columns
        else pd.to_datetime(benchmark.index)
    )
    left = pd.DataFrame({
        "date": stock_dates.to_numpy(),
        "stock_close": pd.to_numeric(stock["close"], errors="coerce").to_numpy(),
    }).sort_values("date")
    right = pd.DataFrame({
        "date": benchmark_dates.to_numpy(),
        "benchmark_close": pd.to_numeric(benchmark["close"], errors="coerce").to_numpy(),
    }).sort_values("date")
    aligned = pd.merge_asof(left, right, on="date", direction="backward", tolerance=pd.Timedelta(days=10))
    aligned = aligned.replace([np.inf, -np.inf], np.nan)
    aligned.loc[aligned["stock_close"] <= 0, "stock_close"] = np.nan
    aligned.loc[aligned["benchmark_close"] <= 0, "benchmark_close"] = np.nan
    valid_pairs = aligned["stock_close"].notna() & aligned["benchmark_close"].notna()
    result = {"benchmark_coverage": float(valid_pairs.mean())}
    stock_gap_days = stock_dates.diff().dt.days
    for period in periods:
        p = int(period)
        if len(aligned) <= p or not stock_gap_days.iloc[-p:].between(5, 9).all():
            result[f"excess_return_{p}w"] = None
            result[f"relative_wealth_change_{p}w"] = None
            continue
        stock_now, stock_then = aligned["stock_close"].iloc[-1], aligned["stock_close"].iloc[-p - 1]
        bench_now, bench_then = aligned["benchmark_close"].iloc[-1], aligned["benchmark_close"].iloc[-p - 1]
        if (
            pd.isna(stock_now) or pd.isna(stock_then) or pd.isna(bench_now)
            or pd.isna(bench_then) or stock_now <= 0 or stock_then <= 0
            or bench_now <= 0 or bench_then <= 0
        ):
            excess = relative = None
        else:
            stock_return = float(stock_now / stock_then - 1.0)
            benchmark_return = float(bench_now / bench_then - 1.0)
            excess = stock_return - benchmark_return
            relative = (1.0 + stock_return) / (1.0 + benchmark_return) - 1.0 if benchmark_return > -1 else None
        result[f"excess_return_{p}w"] = excess
        result[f"relative_wealth_change_{p}w"] = relative
    return result
