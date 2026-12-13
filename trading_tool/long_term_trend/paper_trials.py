"""Event-driven paper-trial validation for the research trend engine.

Signals are observed at a completed weekly close and entered no earlier than
the next weekly open. One trial is allowed per continuous candidate regime:
after a trial, a new trial requires the candidate to turn off and then on again.
Trials end on structural invalidation or a 2R extension; otherwise they remain
OPEN. This is research accounting, not a trading order.
"""
from __future__ import annotations

from typing import Optional

import pandas as pd

from .engine import TrendConfig, _bars, analyze


def _is_candidate(mode: str, signal, monthly_slice: pd.DataFrame,
                  weekly_slice: pd.DataFrame) -> bool:
    if mode == "full":
        return signal.tier == "HIGH_CANDIDATE"
    if mode == "structure_only":
        return signal.direction == "UPTREND"
    m_sma = monthly_slice["close"].rolling(10, min_periods=10).mean()
    w_sma = weekly_slice["close"].rolling(26, min_periods=26).mean()
    return bool(
        len(m_sma.dropna()) >= 4 and len(w_sma.dropna()) >= 4
        and float(monthly_slice["close"].iloc[-1]) > float(m_sma.iloc[-1])
        and float(weekly_slice["close"].iloc[-1]) > float(w_sma.iloc[-1])
        and float(m_sma.iloc[-1]) > float(m_sma.iloc[-4])
        and float(w_sma.iloc[-1]) > float(w_sma.iloc[-4])
    )


def _close_trial(active: dict, bar: pd.Series, date, reason: str) -> dict:
    if reason == "STRUCTURE_INVALIDATED":
        invalidation = active["invalidation"]
        exit_price = min(float(bar["open"]), invalidation) if float(bar["open"]) < invalidation else invalidation
    else:
        exit_price = active["target"]
    active.update(status="FAILED" if reason == "STRUCTURE_INVALIDATED" else "SUCCESS",
                  exit_date=str(date.date()), exit_price=exit_price, exit_reason=reason)
    return active


def simulate_paper_trials(monthly: pd.DataFrame, weekly: pd.DataFrame,
                          config: Optional[TrendConfig] = None,
                          reward_risk: float = 2.0,
                          mode: str = "full",
                          signal_cache: Optional[dict[int, object]] = None) -> pd.DataFrame:
    if reward_risk <= 0:
        raise ValueError("reward_risk must be positive")
    if mode not in {"full", "structure_only", "ma_baseline"}:
        raise ValueError("mode must be full, structure_only, or ma_baseline")
    cfg = config or TrendConfig()
    m = _bars(monthly, "monthly")
    w = _bars(weekly, "weekly")
    active = None
    armed = True
    trials = []
    first = max(cfg.min_weekly_bars, cfg.atr_period + 2)

    for i in range(first, len(w)):
        bar = w.iloc[i]
        date = w.index[i]
        had_active_at_bar_start = active is not None

        # First resolve an existing trial using this completed weekly OHLC bar.
        if active is not None:
            active["bars_held"] += 1
            active["max_favorable"] = max(active["max_favorable"], float(bar["high"]))
            active["max_adverse"] = min(active["max_adverse"], float(bar["low"]))
            invalidated = float(bar["low"]) <= active["invalidation"]
            target_hit = float(bar["high"]) >= active["target"]
            # If both barriers are touched in one weekly bar, count failure first.
            if invalidated:
                trials.append(_close_trial(active, bar, date, "STRUCTURE_INVALIDATED"))
                active = None
            elif target_hit:
                trials.append(_close_trial(active, bar, date, "REACHED_2R"))
                active = None

        # While a trial is open (or on the bar it closes), do not start another
        # event. Re-arm only after a later completed week is observed without
        # the candidate condition; this is conservative if a reset occurred
        # and recovered while the previous trial was still active.
        if had_active_at_bar_start:
            continue

        # A signal is known only from the prior completed weekly close.
        signal = None
        candidate = False
        signal_end = i - 1
        if signal_end >= first:
            cutoff = w.index[signal_end]
            m_slice = m.loc[m.index <= cutoff]
            if len(m_slice) >= cfg.min_monthly_bars:
                w_slice = w.iloc[:signal_end + 1]
                signal = (
                    signal_cache.get(signal_end)
                    if signal_cache is not None and signal_end in signal_cache
                    else analyze(m_slice, w_slice, config=cfg)
                )
                candidate = _is_candidate(mode, signal, m_slice, w_slice)

        # Re-arm only after the candidate regime has actually switched off.
        if not candidate:
            armed = True

        # Never exit and re-enter in the same bar. A persistent candidate cannot
        # create repeated dependent trials; it must reset before another entry.
        if active is None and candidate and armed:
            if signal is None or signal.atr is None or signal.support is None:
                continue
            # Consume this candidate event once, even if its risk geometry is invalid.
            armed = False
            entry = float(bar["open"])
            invalidation = float(signal.support) - 0.5 * float(signal.atr)
            risk = entry - invalidation
            # A non-positive invalidation is not an economically valid stop level.
            if invalidation <= 0 or risk <= 0:
                continue
            active = {
                "signal_mode": mode,
                "signal_date": str(cutoff.date()),
                "entry_date": str(date.date()),
                "entry_price": entry,
                "invalidation": invalidation,
                "target": entry + reward_risk * risk,
                "risk_per_share": risk,
                "status": "OPEN",
                "exit_date": None,
                "exit_price": None,
                "exit_reason": None,
                "bars_held": 1,
                "max_favorable": float(bar["high"]),
                "max_adverse": float(bar["low"]),
                "signal_score": signal.score,
                "signal_er": signal.efficiency_ratio,
            }
            # Evaluate the entry week after the next-week-open fill.
            entry_invalidated = float(bar["low"]) <= active["invalidation"]
            entry_target_hit = float(bar["high"]) >= active["target"]
            if entry_invalidated:
                trials.append(_close_trial(active, bar, date, "STRUCTURE_INVALIDATED"))
                active = None
            elif entry_target_hit:
                trials.append(_close_trial(active, bar, date, "REACHED_2R"))
                active = None

    if active is not None:
        active["status"] = "OPEN"
        trials.append(active)
    return pd.DataFrame(trials)


def summarize_trials(trials: pd.DataFrame) -> dict:
    """Summarize resolved 2R-vs-structure outcomes with a Wilson 95% interval."""
    if trials is None or trials.empty or "status" not in trials.columns:
        return {"resolved": 0, "success": 0, "failed": 0, "open": 0,
                "success_rate": None, "wilson_95_low": None, "wilson_95_high": None,
                "gross_mean_R": None, "gross_median_R": None, "gross_total_R": None}
    success = int((trials["status"] == "SUCCESS").sum())
    failed = int((trials["status"] == "FAILED").sum())
    opened = int((trials["status"] == "OPEN").sum())
    n = success + failed
    if n == 0:
        low = high = rate = None
    else:
        rate = success / n
        z = 1.959963984540054
        denom = 1 + z*z/n
        center = (rate + z*z/(2*n)) / denom
        margin = z * ((rate*(1-rate)/n + z*z/(4*n*n)) ** 0.5) / denom
        low, high = max(0.0, center-margin), min(1.0, center+margin)
    resolved_rows = trials.loc[trials["status"] != "OPEN"].copy()
    r_values = None
    if n and {"entry_price", "exit_price", "risk_per_share"}.issubset(resolved_rows.columns):
        risk = pd.to_numeric(resolved_rows["risk_per_share"], errors="coerce")
        pnl = pd.to_numeric(resolved_rows["exit_price"], errors="coerce") - pd.to_numeric(resolved_rows["entry_price"], errors="coerce")
        valid = risk > 0
        r_values = pnl[valid] / risk[valid]
    return {
        "resolved": n, "success": success, "failed": failed, "open": opened,
        "success_rate": rate, "wilson_95_low": low, "wilson_95_high": high,
        "gross_mean_R": float(r_values.mean()) if r_values is not None and len(r_values) else None,
        "gross_median_R": float(r_values.median()) if r_values is not None and len(r_values) else None,
        "gross_total_R": float(r_values.sum()) if r_values is not None and len(r_values) else None,
        "median_bars_held": (
            float(resolved_rows["bars_held"].median())
            if n and "bars_held" in resolved_rows.columns else None
        ),
    }
