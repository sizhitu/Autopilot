"""Approximate volume-at-price profile from daily OHLCV bars.

Daily OHLCV cannot reveal the true intraday distribution of traded volume.
This module allocates each session's volume uniformly across its observed
low/high range, and exposes 70%/90% value areas as an explicitly estimated
structure aid, never as holder cost basis or a trading signal.
"""
from __future__ import annotations

from typing import Any
import numpy as np
import pandas as pd


def _empty(reason: str = "数据不足") -> dict[str, Any]:
    return {
        "status": "insufficient",
        "reason": reason,
        "method": "daily_ohlcv_uniform_range_estimate",
        "lookback": 0,
        "price_low": None,
        "price_high": None,
        "current_price": None,
        "current_position": "unknown",
        "current_position_label": "位置未知",
        "total_volume": 0.0,
        "poc": None,
        "value_areas": {},
        "bins": [],
    }


def _value_area(hist: np.ndarray, edges: np.ndarray, poc_idx: int, coverage: float) -> dict[str, float]:
    """Expand contiguously from POC, always choosing the larger adjacent bin."""
    total = float(hist.sum())
    target = total * coverage
    left = right = int(poc_idx)
    accumulated = float(hist[poc_idx])
    while accumulated < target and (left > 0 or right < len(hist) - 1):
        left_volume = float(hist[left - 1]) if left > 0 else -1.0
        right_volume = float(hist[right + 1]) if right < len(hist) - 1 else -1.0
        if left_volume >= right_volume:
            left -= 1
            accumulated += max(0.0, left_volume)
        else:
            right += 1
            accumulated += max(0.0, right_volume)
    poc_low = float(edges[poc_idx])
    poc_high = float(edges[poc_idx + 1])
    return {
        "coverage_pct": float(coverage * 100.0),
        "val": float(edges[left]),
        "vah": float(edges[right + 1]),
        "poc": (poc_low + poc_high) / 2.0,
        "poc_low": poc_low,
        "poc_high": poc_high,
        "included_volume_pct": float(accumulated / total * 100.0) if total > 0 else 0.0,
    }


def compute_volume_profile(df: pd.DataFrame, bins: int = 48) -> dict[str, Any]:
    """Estimate volume by price using uniform allocation across each daily bar range."""
    required = ("high", "low", "close", "volume")
    if df is None or not isinstance(df, pd.DataFrame) or len(df) < 20:
        return _empty("至少需要20根日线")
    if any(col not in df.columns for col in required):
        return _empty("缺少OHLCV字段")

    try:
        data = df.loc[:, list(required)].apply(pd.to_numeric, errors="coerce")
        values = data.to_numpy(dtype=float)
    except (TypeError, ValueError):
        return _empty("OHLCV数据无效")
    if not np.isfinite(values).all():
        return _empty("OHLCV存在缺失或非有限值")

    high = values[:, 0]
    low = values[:, 1]
    close = values[:, 2]
    volume = values[:, 3]
    if (
        np.any(low <= 0)
        or np.any(high < low)
        or np.any(close < low)
        or np.any(close > high)
        or np.any(volume < 0)
    ):
        return _empty("OHLCV价格或成交量范围无效")

    price_low = float(np.min(low))
    price_high = float(np.max(high))
    if price_high - price_low <= max(price_high * 1e-10, 1e-12):
        return _empty("价格区间过窄")
    count = max(24, min(80, int(bins)))
    edges = np.linspace(price_low, price_high, count + 1, dtype=float)
    hist = np.zeros(count, dtype=float)

    for bar_low, bar_high, bar_volume in zip(low, high, volume):
        if bar_volume <= 0:
            continue
        span = float(bar_high - bar_low)
        if span <= max(abs(float(bar_high)) * 1e-12, 1e-12):
            idx = int(np.searchsorted(edges, float(bar_high), side="right") - 1)
            idx = max(0, min(count - 1, idx))
            hist[idx] += float(bar_volume)
            continue
        first = max(0, int(np.searchsorted(edges, bar_low, side="right") - 1))
        last = min(count - 1, int(np.searchsorted(edges, bar_high, side="left")))
        overlaps = []
        for idx in range(first, last + 1):
            overlap = max(0.0, min(float(bar_high), float(edges[idx + 1])) - max(float(bar_low), float(edges[idx])))
            if overlap > 0:
                overlaps.append((idx, overlap))
        overlap_total = sum(width for _, width in overlaps)
        if overlap_total <= 0:
            idx = max(0, min(count - 1, int(np.searchsorted(edges, float(close[len([])]), side="right") - 1))) if False else first
            hist[idx] += float(bar_volume)
        else:
            for idx, width in overlaps:
                hist[idx] += float(bar_volume) * width / overlap_total

    total = float(hist.sum())
    if not np.isfinite(total) or total <= 0:
        return _empty("样本成交量为零")
    poc_idx = int(np.argmax(hist))
    areas = {
        "70": _value_area(hist, edges, poc_idx, 0.70),
        "90": _value_area(hist, edges, poc_idx, 0.90),
    }
    current = float(close[-1])
    area70 = areas["70"]
    if current > area70["vah"]:
        position, position_label = "above_value_area", "高于70%价值区"
    elif current < area70["val"]:
        position, position_label = "below_value_area", "低于70%价值区"
    else:
        position, position_label = "inside_value_area", "位于70%价值区"

    distribution = [
        {
            "low": float(edges[i]),
            "high": float(edges[i + 1]),
            "volume": float(hist[i]),
            "share_pct": float(hist[i] / total * 100.0),
        }
        for i in range(count)
    ]
    return {
        "status": "ok",
        "reason": "",
        "method": "daily_ohlcv_uniform_range_estimate",
        "lookback": int(len(data)),
        "price_low": price_low,
        "price_high": price_high,
        "current_price": current,
        "current_position": position,
        "current_position_label": position_label,
        "total_volume": total,
        "poc": areas["70"]["poc"],
        "value_areas": areas,
        "bins": distribution,
        "source_note": "日线OHLCV区间均匀分配估算；非逐笔成交分布，不代表真实持仓成本。",
    }
