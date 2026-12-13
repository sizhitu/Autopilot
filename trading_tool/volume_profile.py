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
        "algorithm_version": "2.4.0",
        "window": 0,
        "lookback": 0,
        "data_start_date": None,
        "data_end_date": None,
        "price_basis": "unknown",
        "profile_price_basis": "unknown",
        "volume_basis": "unknown",
        "data_source": "unknown",
        "data_quality": "not_independently_verified",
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
    required = ("open", "high", "low", "close", "volume")
    if df is None or not isinstance(df, pd.DataFrame) or len(df) < 20:
        return _empty("至少需要20根日线")
    if any(col not in df.columns for col in required):
        return _empty("缺少OHLCV字段")

    profile_columns = ("profile_open", "profile_high", "profile_low", "profile_close")
    use_profile_prices = all(col in df.columns for col in profile_columns)
    profile_volume_column = "profile_volume" if "profile_volume" in df.columns else "volume"
    try:
        source_columns = (
            list(profile_columns) + [profile_volume_column]
            if use_profile_prices
            else ["open", "high", "low", "close", profile_volume_column]
        )
        data = df.loc[:, source_columns].copy()
        data.columns = list(required)
        data = data.apply(pd.to_numeric, errors="coerce")
        values = data.to_numpy(dtype=float)
    except (TypeError, ValueError):
        return _empty("OHLCV数据无效")
    if not np.isfinite(values).all():
        return _empty("OHLCV存在缺失或非有限值")

    open_price = values[:, 0]
    high = values[:, 1]
    low = values[:, 2]
    close = values[:, 3]
    volume = values[:, 4]
    if (
        np.any(low <= 0)
        or np.any(high < low)
        or np.any(open_price < low)
        or np.any(open_price > high)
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
            hist[first] += float(bar_volume)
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
    attrs = getattr(df, "attrs", {}) or {}
    selected_price_basis = attrs.get("profile_price_basis") if use_profile_prices else attrs.get("price_basis")
    price_basis = str(selected_price_basis or "unknown")
    volume_basis = str(attrs.get("volume_basis") or "unknown")
    data_source = str(attrs.get("data_source") or "unknown")
    data_start_date = data_end_date = None
    if "date" in df.columns:
        dates = pd.to_datetime(df["date"], errors="coerce").dropna()
        if not dates.empty:
            data_start_date = dates.iloc[0].strftime("%Y-%m-%d")
            data_end_date = dates.iloc[-1].strftime("%Y-%m-%d")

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
        "algorithm_version": "2.4.0",
        "window": int(len(data)),
        "lookback": int(len(data)),
        "data_start_date": data_start_date,
        "data_end_date": data_end_date,
        "price_basis": price_basis,
        "profile_price_basis": price_basis,
        "volume_basis": volume_basis,
        "data_source": data_source,
        "data_quality": "not_independently_verified",
        "price_low": price_low,
        "price_high": price_high,
        "current_price": current,
        "current_position": position,
        "current_position_label": position_label,
        "total_volume": total,
        "poc": areas["70"]["poc"],
        "value_areas": areas,
        "bins": distribution,
        "source_note": "日线OHLCV区间均匀分配估算；非逐笔成交分布，不代表真实持仓成本。可识别的A股送股、转增及基金份额拆分按实施日期统一历史成交量单位；有公司行为时优先回取同源不复权成交量，避免重复调整。",
    }


def is_compatible_profile_history(candidate: pd.DataFrame, reference: pd.DataFrame) -> bool:
    """Only extend the profile window when the final bar and all data bases match."""
    if (not isinstance(candidate, pd.DataFrame) or not isinstance(reference, pd.DataFrame)
            or len(candidate) <= len(reference) or "date" not in candidate.columns
            or "date" not in reference.columns):
        return False
    candidate_dates = pd.to_datetime(candidate["date"], errors="coerce")
    reference_dates = pd.to_datetime(reference["date"], errors="coerce")
    if (candidate_dates.isna().any() or reference_dates.isna().any()
            or not candidate_dates.is_monotonic_increasing
            or not reference_dates.is_monotonic_increasing
            or candidate_dates.duplicated().any() or reference_dates.duplicated().any()
            or candidate_dates.iloc[-1] != reference_dates.iloc[-1]):
        return False
    candidate_attrs = getattr(candidate, "attrs", {}) or {}
    reference_attrs = getattr(reference, "attrs", {}) or {}
    overlap = len(reference)
    columns = ["open", "high", "low", "close", "volume"]
    profile_columns = ("profile_open", "profile_high", "profile_low", "profile_close")
    candidate_has_profile = all(column in candidate.columns for column in profile_columns)
    reference_has_profile = all(column in reference.columns for column in profile_columns)
    candidate_has_profile_volume = "profile_volume" in candidate.columns
    reference_has_profile_volume = "profile_volume" in reference.columns
    if (candidate_has_profile != reference_has_profile
            or candidate_has_profile_volume != reference_has_profile_volume):
        return False
    basis_keys = ["data_source", "price_basis", "volume_basis"]
    if candidate_has_profile:
        basis_keys.append("profile_price_basis")
        columns.extend(profile_columns)
    if candidate_has_profile_volume:
        columns.append("profile_volume")
    for key in basis_keys:
        candidate_value = candidate_attrs.get(key)
        reference_value = reference_attrs.get(key)
        if not candidate_value or candidate_value != reference_value:
            return False
    if any(column not in candidate.columns or column not in reference.columns for column in columns):
        return False
    candidate_date_tail = candidate_dates.tail(overlap).reset_index(drop=True)
    reference_date_tail = reference_dates.tail(overlap).reset_index(drop=True)
    if not candidate_date_tail.equals(reference_date_tail):
        return False
    candidate_tail = candidate.tail(overlap).reset_index(drop=True)
    reference_tail = reference.tail(overlap).reset_index(drop=True)
    if not np.allclose(
        candidate_tail.loc[:, list(columns)].to_numpy(dtype=float),
        reference_tail.loc[:, list(columns)].to_numpy(dtype=float),
        rtol=1e-6, atol=1e-8, equal_nan=False,
    ):
        return False
    return True
