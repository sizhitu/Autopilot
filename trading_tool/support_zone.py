"""High-quality daily demand/support-zone detection using completed OHLCV bars."""
from __future__ import annotations
from typing import Any, Dict, List
import numpy as np
import pandas as pd


def support_score_grade(score: int) -> str:
    """Descriptive structure-quality band; never a probability or trading signal."""
    value = max(0, min(100, int(score)))
    if value >= 85:
        return "强结构"
    if value >= 75:
        return "较强结构"
    if value >= 62:
        return "一般结构"
    return "未达展示标准"


def _empty() -> Dict[str, Any]:
    return {"active": False, "status": "未识别", "label": "暂无有效支撑区",
            "lower": None, "upper": None, "score": None, "score_grade": None, "distance_pct": None,
            "retests": 0, "swing_touches": 0, "formed_date": None, "detail": "",
            "price_path": [], "zone_top": None, "zone_bottom": None, "current_y": None}


def _swing_lows(values: np.ndarray, order: int = 3) -> List[int]:
    found = []
    for i in range(order, len(values) - order):
        window = values[i-order:i+order+1]
        if values[i] <= np.min(window) and np.count_nonzero(values[i] == window) == 1:
            found.append(i)
    return found


def detect_support_zone(df: pd.DataFrame, lookback: int = 180) -> Dict[str, Any]:
    """Identify a compact base + volume-confirmed impulse demand zone; no trading signal."""
    out = _empty()
    required = ("open", "high", "low", "close", "volume")
    if df is None or not isinstance(df, pd.DataFrame) or len(df) < 80:
        return out
    if any(c not in df.columns for c in required):
        return out
    data = df.tail(min(max(int(lookback), 80), len(df))).copy().reset_index(drop=True)
    try:
        arr = data[list(required)].astype(float).to_numpy()
    except (TypeError, ValueError):
        return out
    if not np.isfinite(arr).all() or np.any(arr[:, :4] <= 0) or np.any(arr[:, 4] < 0):
        return out
    op, high, low, close, volume = (arr[:, i] for i in range(5))
    if np.any(high < low) or np.any(op < low) or np.any(op > high) or np.any(close < low) or np.any(close > high):
        return out
    n = len(data)
    prev = np.r_[close[0], close[:-1]]
    tr = np.maximum(high-low, np.maximum(np.abs(high-prev), np.abs(low-prev)))
    atr = pd.Series(tr).rolling(14, min_periods=10).mean().to_numpy()
    pivots = _swing_lows(low, 3)
    current = float(close[-1])
    candidates = []

    # Find compact 2-5 bar bases followed by a decisive, volume-supported advance.
    for start in range(max(20, n-145), n-8):
        for width in range(2, 6):
            end = start + width - 1
            impulse_end = min(n, end+6)
            if end+2 >= n or impulse_end <= end+1:
                continue
            av = float(np.nanmedian(atr[max(0, start-10):end+1]))
            if not np.isfinite(av) or av <= 0:
                continue
            base_hi = float(np.max(high[start:end+1]))
            base_lo = float(np.min(low[start:end+1]))
            if base_hi-base_lo > 1.8*av:
                continue
            if start >= 5 and close[start-1] < close[start-5]-av:
                continue
            sl = slice(end+1, impulse_end)
            impulse_rows = arr[sl]
            displacement = (float(np.max(high[sl]))-base_hi)/av
            if displacement < 1.6 or float(np.max(close[sl])) < base_hi+0.8*av:
                continue
            candle_range = np.maximum(impulse_rows[:, 1]-impulse_rows[:, 2], 1e-9)
            close_location = (impulse_rows[:, 3]-impulse_rows[:, 2])/candle_range
            if float(np.max(close_location)) < 0.65:
                continue
            prior_vol = volume[max(0, start-20):start]
            if len(prior_vol) < 10:
                continue
            baseline = float(np.median(prior_vol))
            if baseline <= 0:
                continue
            volume_ratio = float(np.mean(volume[sl]))/baseline
            if volume_ratio < 1.15:
                continue

            zone_low = base_lo
            zone_high = min(base_hi, float(np.max(np.maximum(op[start:end+1], close[start:end+1]))))
            if zone_high <= zone_low or (zone_high-zone_low)/av > 1.5:
                continue
            later = close[impulse_end:]
            if len(later) and np.any(later < zone_low-0.20*av):
                continue
            if current < zone_low-0.20*av:
                continue
            distance = max(0.0, (current-zone_high)/current*100.0)
            if distance > 35:
                continue

            # Count distinct retest episodes that close back above the zone.
            retests, unresolved, last_end = 0, False, impulse_end-1
            j = impulse_end
            while j < n:
                touched = low[j] <= zone_high+0.20*av and high[j] >= zone_low
                if not touched:
                    j += 1
                    continue
                episode_end = min(n-1, j+3)
                reaction = any(close[k] > zone_high for k in range(j+1, episode_end+1))
                if reaction and j > last_end:
                    retests += 1
                    last_end = episode_end
                elif j >= n-4:
                    unresolved = True
                j = max(j+1, episode_end+1)

            swing_touches = sum(1 for idx in pivots
                if start-100 <= idx < start
                and low[idx] <= zone_high+0.45*av
                and low[idx] >= zone_low-0.75*av)
            compact = max(0.0, 1.0-(zone_high-zone_low)/av/1.8)
            move = min(1.0, displacement/4.0)
            vol = min(1.0, max(0.0, (volume_ratio-1.0)/1.5))
            swing = min(1.0, swing_touches/2.0)
            retest = min(1.0, retests/2.0)
            age = n-1-end
            recency = max(0.0, 1.0-age/145.0)
            proximity = max(0.0, 1.0-distance/35.0)
            score = int(round(22*move+18*vol+15*compact+14*swing+16*retest+10*recency+5*proximity))
            if retests > 4:
                score -= min(15, (retests-4)*5)
            if score < 62:
                continue
            candidates.append({"score": max(0,min(100,score)), "lower": zone_low, "upper": zone_high,
                "distance": distance, "retests": retests, "swings": swing_touches,
                "start": start, "age": age, "testing": unresolved})

    if not candidates:
        return out
    z = max(candidates, key=lambda x: (x["score"]-x["distance"]*0.35-x["age"]*0.015, -x["distance"], x["score"]))
    recent = max(0, n-36)
    plot_low = min(float(np.min(low[recent:])), float(z["lower"]))
    plot_high = max(float(np.max(high[recent:])), float(z["upper"]))
    span = max(plot_high-plot_low, max(current*0.01, 1e-6))
    norm = lambda v: round(0.08+(float(v)-plot_low)/span*0.84, 4)
    path = [norm(v) for v in close[recent:]]
    date_value = data.iloc[int(z["start"])].get("date")
    try:
        formed = pd.to_datetime(date_value).strftime("%Y-%m-%d") if date_value is not None else None
    except Exception:
        formed = str(date_value)[:10] if date_value is not None else None
    status = "测试中" if z["testing"] else "有效"
    return {"active": True, "status": status, "label": "潜在支撑区",
        "lower": round(float(z["lower"]), 4), "upper": round(float(z["upper"]), 4),
        "score": int(z["score"]), "score_grade": support_score_grade(z["score"]), "distance_pct": round(float(z["distance"]), 1),
        "retests": int(z["retests"]), "swing_touches": int(z["swings"]),
        "formed_date": formed,
        "detail": "由紧凑整理区后的放量上行识别，形成于 " + (formed or "日期未知")
            + f"；后续确认回踩 {z['retests']} 次，附近历史摆动低点 {z['swings']} 个，距现价约 {z['distance']:.1f}%。"
            + "该区域是历史需求结构，不代表价格必然反弹；跌破区间下沿后应视为失效。",
        "price_path": path, "zone_top": norm(z["upper"]), "zone_bottom": norm(z["lower"]),
        "current_y": norm(current)}
