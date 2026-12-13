"""Long-Term Trend Intelligence v2 — isolated research prototype.

This module produces as-of monthly/weekly trend states and forward-outcome
research labels. It is not a trading strategy, calibrated probability model,
or production signal. Daily data, news and external narratives are excluded.
"""
from __future__ import annotations

from typing import Iterable

import numpy as np
import pandas as pd

from .engine import TrendConfig, _bars, _structure


PHASES = {"FORMING", "CONTINUING", "ACCELERATING", "DECELERATING", "RANGE", "BROKEN"}


def _return_over(close: pd.Series, periods: int) -> float | None:
    if len(close) <= periods:
        return None
    base = float(close.iloc[-periods - 1])
    return float(close.iloc[-1] / base - 1.0) if base > 0 else None


def directional_efficiency_ratio(close: pd.Series, periods: int) -> float | None:
    """Signed net displacement / absolute path; range [-1, 1]."""
    if len(close) <= periods:
        return None
    path = float(close.diff().abs().iloc[-periods:].sum())
    if path <= 0:
        return 0.0
    return float((close.iloc[-1] - close.iloc[-periods - 1]) / path)


def _volume_participation(weekly: pd.DataFrame, periods: int = 26) -> float | None:
    recent = weekly.tail(periods)
    up = recent.loc[recent["close"] > recent["open"], "volume"]
    down = recent.loc[recent["close"] < recent["open"], "volume"]
    if up.empty or down.empty or float(down.mean()) <= 0:
        return None
    return float(up.mean() / down.mean())


def analyze_v2(
    monthly: pd.DataFrame,
    weekly: pd.DataFrame,
    config: TrendConfig | None = None,
) -> dict:
    """Classify the latest completed weekly snapshot using completed monthly bars."""
    cfg = config or TrendConfig()
    m = _bars(monthly, "monthly")
    w = _bars(weekly, "weekly")
    if len(w):
        m = m.loc[m.index <= w.index[-1]]
    if len(m) < max(cfg.min_monthly_bars, 13) or len(w) < max(cfg.min_weekly_bars, 26):
        return {
            "as_of": str(w.index[-1].date()) if len(w) else None,
            "phase": "RANGE",
            "direction": "INSUFFICIENT_DATA",
            "monthly_return_3m": None,
            "monthly_return_6m": None,
            "monthly_return_12m": None,
            "weekly_der_13w": None,
            "weekly_der_26w": None,
            "volume_participation_26w": None,
            "ma_baseline_eligible": False,
            "monthly_structure": "INSUFFICIENT_DATA",
            "weekly_structure": "INSUFFICIENT_DATA",
            "evidence": ["历史长度不足，暂不分类"],
        }

    r3 = _return_over(m["close"], 3)
    r6 = _return_over(m["close"], 6)
    r12 = _return_over(m["close"], 12)
    der13 = directional_efficiency_ratio(w["close"], 13)
    der26 = directional_efficiency_ratio(w["close"], 26)
    volume_ratio = _volume_participation(w, 26)
    m_sma = m["close"].rolling(10, min_periods=10).mean()
    w_sma = w["close"].rolling(26, min_periods=26).mean()
    ma_baseline = bool(
        len(m_sma.dropna()) >= 4 and len(w_sma.dropna()) >= 4
        and float(m["close"].iloc[-1]) > float(m_sma.iloc[-1])
        and float(w["close"].iloc[-1]) > float(w_sma.iloc[-1])
        and float(m_sma.iloc[-1]) > float(m_sma.iloc[-4])
        and float(w_sma.iloc[-1]) > float(w_sma.iloc[-4])
    )
    ms = _structure(m, cfg)
    ws = _structure(w, cfg)

    positive_long = r12 is not None and r12 > 0 and r6 is not None and r6 > 0
    weekly_positive = der26 is not None and der26 > 0 and float(w["close"].iloc[-1]) > float(w["close"].iloc[-27])
    short_acceleration = (
        r3 is not None and r6 is not None and r3 > 0 and r6 > 0
        and r3 / 3.0 > r6 / 6.0
        and der13 is not None and der26 is not None and der13 >= der26
    )
    # Monthly structure owns the long-term invalidation decision. A weekly
    # break is a deterioration warning, not by itself proof that the monthly
    # trend has failed.
    monthly_break = ms["state"] == "BROKEN"
    weekly_damage = ws["state"] == "BROKEN"
    if monthly_break:
        phase = "BROKEN"
    elif weekly_damage and r12 is not None and r12 > 0:
        phase = "DECELERATING"
    elif positive_long and weekly_positive and short_acceleration:
        phase = "ACCELERATING"
    elif positive_long and weekly_positive:
        phase = "CONTINUING"
    elif r3 is not None and r3 > 0 and der13 is not None and der13 > 0:
        phase = "FORMING"
    elif r12 is not None and r12 > 0 and (
        (r3 is not None and r3 <= 0) or (der13 is not None and der13 < 0)
    ):
        phase = "DECELERATING"
    else:
        phase = "RANGE"

    direction = "UP" if phase in {"FORMING", "CONTINUING", "ACCELERATING"} else (
        "DOWN" if phase == "BROKEN" or (r12 is not None and r12 < 0 and der26 is not None and der26 < 0)
        else "MIXED"
    )
    evidence = []
    if r3 is not None:
        evidence.append(f"月线3个月收益 {r3:.1%}")
    if r6 is not None:
        evidence.append(f"月线6个月收益 {r6:.1%}")
    if r12 is not None:
        evidence.append(f"月线12个月收益 {r12:.1%}")
    if der13 is not None and der26 is not None:
        evidence.append(f"周线方向效率13/26周 {der13:.2f}/{der26:.2f}")
    if volume_ratio is not None:
        evidence.append(f"上涨/下跌周成交量比 {volume_ratio:.2f}")
    evidence.append(f"月线/周线结构 {ms['state']}/{ws['state']}")
    if weekly_damage and not monthly_break:
        evidence.append("周线结构受损，月线未确认破坏；按长期趋势衰减处理")

    return {
        "as_of": str(w.index[-1].date()),
        "phase": phase,
        "direction": direction,
        "monthly_return_3m": r3,
        "monthly_return_6m": r6,
        "monthly_return_12m": r12,
        "weekly_der_13w": der13,
        "weekly_der_26w": der26,
        "volume_participation_26w": volume_ratio,
        "ma_baseline_eligible": ma_baseline,
        "monthly_structure": ms["state"],
        "weekly_structure": ws["state"],
        "evidence": evidence,
    }


def walk_forward_states(
    monthly: pd.DataFrame,
    weekly: pd.DataFrame,
    config: TrendConfig | None = None,
    confirm_weeks: int = 2,
) -> pd.DataFrame:
    """Expanding as-of evaluation with a two-week phase confirmation rule.

    BROKEN is immediate; all other phase changes require consecutive weekly
    observations. This reduces label flicker without using future information.
    """
    if confirm_weeks < 1:
        raise ValueError("confirm_weeks must be >= 1")
    cfg = config or TrendConfig()
    m, w = _bars(monthly, "monthly"), _bars(weekly, "weekly")
    first = max(cfg.min_weekly_bars, 26)
    rows: list[dict] = []
    confirmed = None
    pending = None
    pending_count = 0
    for end in range(first, len(w) + 1):
        cutoff = w.index[end - 1]
        m_slice = m.loc[m.index <= cutoff]
        if len(m_slice) < max(cfg.min_monthly_bars, 13):
            continue
        state = analyze_v2(m_slice, w.iloc[:end], config=cfg)
        raw = state["phase"]
        if raw == "BROKEN":
            confirmed, pending, pending_count = "BROKEN", None, 0
        elif raw == confirmed:
            pending, pending_count = None, 0
        elif raw == pending:
            pending_count += 1
            if pending_count >= confirm_weeks:
                confirmed, pending, pending_count = raw, None, 0
        else:
            pending, pending_count = raw, 1
            if confirm_weeks == 1:
                confirmed, pending, pending_count = raw, None, 0
        rows.append({**state, "raw_phase": raw, "confirmed_phase": confirmed or "UNCONFIRMED"})
    return pd.DataFrame(rows)


def forward_outcomes(
    monthly: pd.DataFrame,
    weekly: pd.DataFrame,
    horizons: Iterable[int] = (13, 26, 52),
    cost_bps_round_trip: float = 50.0,
    config: TrendConfig | None = None,
    state_cache: dict[str, dict] | None = None,
) -> pd.DataFrame:
    """Create forward labels from next weekly open; no future data enters features."""
    if cost_bps_round_trip < 0:
        raise ValueError("cost_bps_round_trip must be non-negative")
    hs = tuple(sorted(set(int(h) for h in horizons)))
    if not hs or min(hs) < 1:
        raise ValueError("horizons must contain positive weekly bar counts")
    cfg = config or TrendConfig()
    m, w = _bars(monthly, "monthly"), _bars(weekly, "weekly")
    max_h = max(hs)
    first = max(cfg.min_weekly_bars, 26)
    rows: list[dict] = []
    for signal_idx in range(first - 1, len(w) - max_h - 1):
        cutoff = w.index[signal_idx]
        m_slice = m.loc[m.index <= cutoff]
        if len(m_slice) < max(cfg.min_monthly_bars, 13):
            continue
        state = (
            state_cache.get(str(cutoff.date()))
            if state_cache is not None else None
        )
        if state is None:
            state = analyze_v2(m_slice, w.iloc[: signal_idx + 1], config=cfg)
        entry_idx = signal_idx + 1
        entry = float(w["open"].iloc[entry_idx])
        if entry <= 0:
            continue
        for horizon in hs:
            exit_idx = entry_idx + horizon - 1
            if exit_idx >= len(w):
                continue
            future = w.iloc[entry_idx : exit_idx + 1]
            exit_close = float(w["close"].iloc[exit_idx])
            gross = exit_close / entry - 1.0
            mae = float(future["low"].min() / entry - 1.0)
            mfe = float(future["high"].max() / entry - 1.0)
            rows.append({
                "signal_date": str(cutoff.date()),
                "entry_date": str(w.index[entry_idx].date()),
                "exit_date": str(w.index[exit_idx].date()),
                # Keep raw and confirmed classifications separately. The
                # cache contains the as-of confirmed state from walk_forward_states.
                "phase": state["phase"],  # backward-compatible alias for raw phase
                "raw_phase": state["phase"],
                "confirmed_phase": state.get("confirmed_phase", state["phase"]),
                "direction": state["direction"],
                "ma_baseline_eligible": state["ma_baseline_eligible"],
                "horizon_weeks": horizon,
                "gross_forward_return": gross,
                "net_forward_return": gross - cost_bps_round_trip / 10000.0,
                "max_adverse_excursion": mae,
                "max_favorable_excursion": mfe,
                "monthly_return_3m": state["monthly_return_3m"],
                "monthly_return_6m": state["monthly_return_6m"],
                "monthly_return_12m": state["monthly_return_12m"],
                "weekly_der_13w": state["weekly_der_13w"],
                "weekly_der_26w": state["weekly_der_26w"],
                "volume_participation_26w": state["volume_participation_26w"],
            })
    return pd.DataFrame(rows)


def summarize_forward_outcomes(outcomes: pd.DataFrame) -> pd.DataFrame:
    """Descriptive phase/horizon table; not a probability calibration report."""
    columns = [
        "phase", "horizon_weeks", "events", "symbols", "positive_net_rate",
        "mean_net_return", "median_net_return", "p10_net_return", "p90_net_return",
        "median_mae", "median_mfe",
    ]
    if outcomes is None or outcomes.empty:
        return pd.DataFrame(columns=columns)
    grouped = outcomes.groupby(["phase", "horizon_weeks"], dropna=False)
    rows = []
    for (phase, horizon), frame in grouped:
        net = pd.to_numeric(frame["net_forward_return"], errors="coerce").dropna()
        rows.append({
            "phase": phase,
            "horizon_weeks": int(horizon),
            "events": int(len(net)),
            "symbols": int(frame["symbol"].nunique()) if "symbol" in frame else None,
            "positive_net_rate": float((net > 0).mean()) if len(net) else None,
            "mean_net_return": float(net.mean()) if len(net) else None,
            "median_net_return": float(net.median()) if len(net) else None,
            "p10_net_return": float(net.quantile(0.10)) if len(net) else None,
            "p90_net_return": float(net.quantile(0.90)) if len(net) else None,
            "median_mae": float(frame["max_adverse_excursion"].median()),
            "median_mfe": float(frame["max_favorable_excursion"].median()),
        })
    return pd.DataFrame(rows, columns=columns)
