"""Event-driven paper-trial validation for the research trend engine.

Signals are observed at a completed weekly close and entered no earlier than
the next weekly open. Trials end on structural invalidation or a 2R extension;
otherwise they remain OPEN. This is research accounting, not a trading order.
"""
from __future__ import annotations

from typing import Optional

import pandas as pd

from .engine import TrendConfig, _bars, analyze


def simulate_paper_trials(monthly: pd.DataFrame, weekly: pd.DataFrame,
                          config: Optional[TrendConfig] = None,
                          reward_risk: float = 2.0) -> pd.DataFrame:
    if reward_risk <= 0:
        raise ValueError("reward_risk must be positive")
    cfg = config or TrendConfig()
    m = _bars(monthly, "monthly")
    w = _bars(weekly, "weekly")
    active = None
    trials = []
    first = max(cfg.min_weekly_bars, cfg.atr_period + 2)
    for i in range(first, len(w)):
        bar = w.iloc[i]
        date = w.index[i]
        had_active_at_bar_start = active is not None
        if active is not None:
            # Conservative OHLC convention: if both barriers are touched in one
            # weekly bar, count invalidation first (avoid optimistic sequencing).
            invalidated = float(bar["low"]) <= active["invalidation"]
            target_hit = float(bar["high"]) >= active["target"]
            if invalidated:
                exit_price = min(float(bar["open"]), active["invalidation"]) if float(bar["open"]) < active["invalidation"] else active["invalidation"]
                active.update(status="FAILED", exit_date=str(date.date()),
                              exit_price=exit_price, exit_reason="STRUCTURE_INVALIDATED")
                trials.append(active)
                active = None
            elif target_hit:
                active.update(status="SUCCESS", exit_date=str(date.date()),
                              exit_price=active["target"], exit_reason="REACHED_2R")
                trials.append(active)
                active = None
            else:
                active["bars_held"] += 1
                active["max_favorable"] = max(active["max_favorable"], float(bar["high"]))
                active["max_adverse"] = min(active["max_adverse"], float(bar["low"]))
        if active is None and not had_active_at_bar_start:
            # Signal computed with bars through the prior close; execution uses
            # this week's open, so the signal bar cannot also be the entry bar.
            signal_end = i - 1
            if signal_end < first:
                continue
            cutoff = w.index[signal_end]
            m_slice = m.loc[m.index <= cutoff]
            if len(m_slice) < cfg.min_monthly_bars:
                continue
            signal = analyze(m_slice, w.iloc[:signal_end + 1], config=cfg)
            if signal.tier != "HIGH_CANDIDATE" or signal.atr is None or signal.support is None:
                continue
            entry = float(bar["open"])
            invalidation = float(signal.support) - 0.5 * float(signal.atr)
            risk = entry - invalidation
            if risk <= 0:
                continue
            active = {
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
                "bars_held": 0,
                "max_favorable": float(bar["high"]),
                "max_adverse": float(bar["low"]),
                "signal_score": signal.score,
                "signal_er": signal.efficiency_ratio,
            }
    if active is not None:
        active["status"] = "OPEN"
        trials.append(active)
    return pd.DataFrame(trials)
