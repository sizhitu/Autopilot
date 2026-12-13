"""Research-only monthly/weekly trend engine.

This module is intentionally isolated from the production strategy engine.
Inputs must contain completed OHLCV bars. It never reads news, analyst ratings,
social sentiment, or future bars. No live trading or production integration.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any, Dict, Optional

import numpy as np
import pandas as pd


REQUIRED = ("open", "high", "low", "close", "volume")


@dataclass(frozen=True)
class TrendConfig:
    pivot_left: int = 2
    pivot_right: int = 2
    efficiency_period: int = 13
    atr_period: int = 14
    min_monthly_bars: int = 24
    min_weekly_bars: int = 52
    high_score_threshold: int = 85
    max_extension_atr: float = 4.0


@dataclass
class TrendResult:
    direction: str
    phase: str
    score: Optional[int]
    tier: str
    monthly_structure: str
    weekly_structure: str
    efficiency_ratio: Optional[float]
    atr: Optional[float]
    support: Optional[float]
    resistance: Optional[float]
    extension_atr: Optional[float]
    participation: str
    reasons: list[str]
    risks: list[str]
    as_of: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _bars(frame: pd.DataFrame, name: str) -> pd.DataFrame:
    if not isinstance(frame, pd.DataFrame):
        raise TypeError(f"{name} must be a pandas DataFrame")
    missing = [c for c in REQUIRED if c not in frame.columns]
    if missing:
        raise ValueError(f"{name} missing columns: {', '.join(missing)}")
    df = frame.copy()
    if "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"], errors="coerce")
        df = df.dropna(subset=["date"]).sort_values("date").set_index("date")
    else:
        df.index = pd.to_datetime(df.index, errors="coerce")
        df = df.loc[~df.index.isna()].sort_index()
    for col in REQUIRED:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    df = df.dropna(subset=list(REQUIRED))
    if df.index.has_duplicates:
        raise ValueError(f"{name} contains duplicate bar dates")
    if (df[["high", "low", "open", "close"]] <= 0).any().any():
        raise ValueError(f"{name} contains non-positive prices")
    # Floating-point adjustment/resampling can create sub-ULP OHLC differences.
    # Tolerate numerical noise, but still reject economically meaningful violations.
    tolerance = np.maximum(1e-8, df[["open", "high", "low", "close"]].abs().max(axis=1) * 1e-10)
    if (df["high"] + tolerance < df[["open", "low", "close"]].max(axis=1)).any():
        raise ValueError(f"{name} has invalid high values")
    if (df["low"] - tolerance > df[["open", "high", "close"]].min(axis=1)).any():
        raise ValueError(f"{name} has invalid low values")
    return df


def _confirmed_pivots(values: pd.Series, left: int, right: int, kind: str):
    """Return (pivot_position, pivot_value, confirmation_position); no look-ahead."""
    arr = values.to_numpy(dtype=float)
    found = []
    for pivot_pos in range(left, len(arr) - right):
        window = arr[pivot_pos-left:pivot_pos+right+1]
        value = arr[pivot_pos]
        if kind == "high" and value == np.max(window) and np.count_nonzero(window == value) == 1:
            found.append((pivot_pos, float(value), pivot_pos + right))
        elif kind == "low" and value == np.min(window) and np.count_nonzero(window == value) == 1:
            found.append((pivot_pos, float(value), pivot_pos + right))
    return found


def _structure(df: pd.DataFrame, cfg: TrendConfig) -> dict:
    highs = _confirmed_pivots(df["high"], cfg.pivot_left, cfg.pivot_right, "high")
    lows = _confirmed_pivots(df["low"], cfg.pivot_left, cfg.pivot_right, "low")
    # A pivot is usable only after its right-hand confirmation bars have closed.
    end = len(df) - 1
    highs = [p for p in highs if p[2] <= end]
    lows = [p for p in lows if p[2] <= end]
    hh = len(highs) >= 2 and highs[-1][1] > highs[-2][1]
    hl = len(lows) >= 2 and lows[-1][1] > lows[-2][1]
    lh = len(highs) >= 2 and highs[-1][1] < highs[-2][1]
    ll = len(lows) >= 2 and lows[-1][1] < lows[-2][1]
    current_close = float(df["close"].iloc[-1])
    bullish_broken = hh and hl and lows and current_close <= lows[-1][1]
    bearish_broken = lh and ll and highs and current_close >= highs[-1][1]
    state = (
        "BROKEN" if bullish_broken or bearish_broken
        else "BULLISH" if hh and hl
        else "BEARISH" if lh and ll
        else "MIXED"
    )
    return {
        "state": state,
        "broken": bool(bullish_broken or bearish_broken),
        "last_high": highs[-1][1] if highs else None,
        "last_low": lows[-1][1] if lows else None,
        "highs": highs,
        "lows": lows,
    }


def _efficiency_ratio(close: pd.Series, period: int) -> Optional[float]:
    if len(close) <= period:
        return None
    change = abs(float(close.iloc[-1] - close.iloc[-1-period]))
    volatility = float(close.diff().abs().iloc[-period:].sum())
    return change / volatility if volatility > 0 else 0.0


def _atr(df: pd.DataFrame, period: int) -> Optional[float]:
    if len(df) < period + 1:
        return None
    prev = df["close"].shift(1)
    tr = pd.concat([
        df["high"] - df["low"],
        (df["high"] - prev).abs(),
        (df["low"] - prev).abs(),
    ], axis=1).max(axis=1)
    value = tr.rolling(period, min_periods=period).mean().iloc[-1]
    return float(value) if pd.notna(value) else None


def _volume_quality(df: pd.DataFrame) -> Optional[float]:
    if len(df) < 13 or (df["volume"] <= 0).all():
        return None
    recent = df.tail(13)
    up = recent.loc[recent["close"] >= recent["open"], "volume"]
    down = recent.loc[recent["close"] < recent["open"], "volume"]
    if up.empty or down.empty or float(down.mean()) <= 0:
        return None
    return float(up.mean() / down.mean())


def analyze(monthly: pd.DataFrame, weekly: pd.DataFrame,
            daily: Optional[pd.DataFrame] = None,
            config: Optional[TrendConfig] = None) -> TrendResult:
    """Analyze only completed monthly/weekly bars. Daily data is diagnostic only."""
    cfg = config or TrendConfig()
    m = _bars(monthly, "monthly")
    w = _bars(weekly, "weekly")
    # Never consume a monthly bar whose timestamp is later than the weekly as-of.
    if len(w):
        m = m.loc[m.index <= w.index[-1]]
    if len(m) < cfg.min_monthly_bars or len(w) < cfg.min_weekly_bars:
        return TrendResult(
            direction="INSUFFICIENT_DATA", phase="UNCONFIRMED", score=None,
            tier="NONE", monthly_structure="INSUFFICIENT_DATA",
            weekly_structure="INSUFFICIENT_DATA", efficiency_ratio=None,
            atr=None, support=None, resistance=None, extension_atr=None,
            participation="NO_SIGNAL",
            reasons=["月线或周线历史长度不足，暂不判断"],
            risks=["不得用日线信号替代中长期趋势判断"],
            as_of=str(w.index[-1].date()) if len(w) else None,
        )

    ms = _structure(m, cfg)
    ws = _structure(w, cfg)
    er = _efficiency_ratio(w["close"], cfg.efficiency_period)
    atr = _atr(w, cfg.atr_period)
    vq = _volume_quality(w)
    close = float(w["close"].iloc[-1])
    support = ws["last_low"]
    resistance = ws["last_high"]
    extension = ((close - support) / atr) if support is not None and atr and atr > 0 else None

    score = 0
    reasons, risks = [], []
    if ms["state"] == "BULLISH":
        score += 35
        reasons.append("月线高低点结构同步抬高")
    elif ms["state"] == "BEARISH":
        risks.append("月线高低点结构同步走低")
    elif ms["state"] == "BROKEN":
        risks.append("月线关键结构支撑/阻力已被收盘价破坏")
    else:
        risks.append("月线结构尚未形成明确的高低点序列")

    if ws["state"] == "BULLISH":
        score += 35
        reasons.append("周线高低点结构同步抬高")
    elif ws["state"] == "BEARISH":
        risks.append("周线高低点结构同步走低")
    elif ws["state"] == "BROKEN":
        risks.append("周线关键结构支撑/阻力已被收盘价破坏")
    else:
        risks.append("周线结构尚未形成明确的高低点序列")

    if er is not None and er >= 0.45:
        score += 20
        reasons.append(f"周线趋势效率较高（ER={er:.2f}）")
    elif er is not None and er >= 0.30:
        score += 12
        reasons.append(f"周线趋势效率中等（ER={er:.2f}）")
    else:
        risks.append("周线净位移相对路径波动偏低，趋势效率不足")

    if vq is not None and vq >= 1.15:
        score += 10
        reasons.append("上涨周平均成交量高于下跌周")
    elif vq is not None:
        score += 4
        risks.append("上涨周成交量优势不明显")
    else:
        risks.append("成交量质量数据不足，不计入评分")

    direction = "UPTREND" if ms["state"] == "BULLISH" and ws["state"] == "BULLISH" else (
        "DOWNTREND" if ms["state"] == "BEARISH" and ws["state"] == "BEARISH" else "MIXED"
    )
    overextended = extension is not None and extension > cfg.max_extension_atr
    if overextended:
        risks.append(f"价格距周线结构支撑约{extension:.1f}倍ATR，追价风险偏高")

    strict = (
        direction == "UPTREND"
        and er is not None and er >= 0.45
        and score >= cfg.high_score_threshold
        and not overextended
    )
    if direction == "UPTREND":
        phase = "EXTENDED" if overextended else "CONFIRMED"
    elif direction == "DOWNTREND":
        phase = "DECLINING"
    else:
        phase = "TRANSITION_OR_RANGE"

    tier = "HIGH_CANDIDATE" if strict else "WATCH" if direction == "UPTREND" else "NONE"
    participation = "WAIT_PULLBACK" if direction == "UPTREND" and overextended else (
        "ELIGIBLE_FOR_PAPER_TRIAL" if strict else "NO_SIGNAL"
    )
    # Do not let daily bars affect direction, score, tier, or participation.
    if daily is not None:
        _bars(daily, "daily")  # schema/quality validation only

    return TrendResult(
        direction=direction, phase=phase, score=int(score), tier=tier,
        monthly_structure=ms["state"], weekly_structure=ws["state"],
        efficiency_ratio=round(er, 4) if er is not None else None,
        atr=round(atr, 6) if atr is not None else None,
        support=support, resistance=resistance,
        extension_atr=round(extension, 4) if extension is not None else None,
        participation=participation, reasons=reasons, risks=risks,
        as_of=str(w.index[-1].date()),
    )


def walk_forward(monthly: pd.DataFrame, weekly: pd.DataFrame,
                 config: Optional[TrendConfig] = None,
                 start_after: Optional[int] = None) -> pd.DataFrame:
    """Expanding-window weekly decisions. Each row sees data only through that week."""
    cfg = config or TrendConfig()
    m = _bars(monthly, "monthly")
    w = _bars(weekly, "weekly")
    first = start_after if start_after is not None else max(cfg.min_weekly_bars, 1)
    rows = []
    for end in range(first, len(w) + 1):
        cutoff = w.index[end - 1]
        # Monthly bars after the weekly as-of date are never visible.
        m_slice = m.loc[m.index <= cutoff]
        if len(m_slice) < cfg.min_monthly_bars:
            continue
        result = analyze(m_slice, w.iloc[:end], config=cfg)
        rows.append({"date": cutoff, **result.to_dict()})
    return pd.DataFrame(rows)
