"""
成交量收敛三角形（日 / 周 / 月）
================================
对成交量序列做上沿/下沿包络拟合，判断是否形成收敛三角形，
并给出斜率、夹角、振幅收缩比，供详情页示意绘制。
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

def _local_extrema(y: np.ndarray, order: int = 2) -> tuple:
    """简单局部峰/谷（不依赖 scipy）。"""
    n = len(y)
    peaks, troughs = [], []
    for i in range(order, n - order):
        window = y[i - order : i + order + 1]
        if y[i] >= window.max() and y[i] > 0:
            peaks.append(i)
        if y[i] <= window.min():
            troughs.append(i)
    # 端点参与包络，避免点太少
    if 0 not in peaks and 0 not in troughs:
        if n > 1 and y[0] >= y[1]:
            peaks.insert(0, 0)
        else:
            troughs.insert(0, 0)
    last = n - 1
    if last not in peaks and last not in troughs:
        if n > 1 and y[last] >= y[last - 1]:
            peaks.append(last)
        else:
            troughs.append(last)
    return peaks, troughs


def _fit_line(idxs: List[int], vals: np.ndarray) -> tuple:
    """最小二乘 y = a + b*x，返回 (intercept, slope)。点不足则用首尾连线。"""
    if len(idxs) < 2:
        return 0.0, 0.0
    x = np.array(idxs, dtype=float)
    y = np.array([vals[i] for i in idxs], dtype=float)
    if len(idxs) == 2 or np.allclose(x, x[0]):
        b = (y[-1] - y[0]) / (x[-1] - x[0] + 1e-12)
        a = y[0] - b * x[0]
        return float(a), float(b)
    b, a = np.polyfit(x, y, 1)  # slope, intercept
    return float(a), float(b)


def _angle_deg(slope_u: float, slope_l: float) -> float:
    """两直线夹角（度），用斜率差近似 atan。"""
    # 线方向向量 (1, slope)
    a1 = math.atan(slope_u)
    a2 = math.atan(slope_l)
    return abs(math.degrees(a1 - a2))


def analyze_volume_series(volumes: List[float], timeframe: str = "D", lookback: int = 40) -> Dict[str, Any]:
    """
    对成交量包络做几何分类。注意：成交量形态不推断股价看涨/看跌。
    只有上下轨均有足够真实摆动点、边界不交叉且宽度持续收窄时才确认收敛。
    """
    label = {"D": "日线", "W": "周线", "M": "月线"}.get(timeframe, timeframe)
    empty = {
        "timeframe": timeframe, "label": label, "status": "数据不足",
        "converging": False, "geometry_valid": False, "pattern": "insufficient",
        "pattern_label": "形态不足", "direction_bias": "not_inferable_from_volume",
        "upper_slope": 0.0, "lower_slope": 0.0, "angle_deg": 0.0,
        "amplitude_ratio": 1.0, "amplitude_shrink_pct": 0.0, "score": 0,
        "summary": "暂无评分",
        "quality_components": {},
        "vols": [], "upper_line": [], "lower_line": [],
    }
    if volumes is None:
        return empty
    try:
        raw = pd.to_numeric(pd.Series(volumes), errors="coerce").to_numpy(dtype=float)
    except (TypeError, ValueError):
        return empty
    # Missing/invalid bars must not be silently removed: doing so compresses
    # the time axis and can manufacture false slopes or convergence.
    if len(raw) < 12 or not np.isfinite(raw).all() or np.any(raw < 0):
        return empty

    raw = raw[-max(12, int(lookback)):]
    # 成交量跨周期常呈偏态分布；log1p 降低极端放量柱对拟合的支配。
    logged = np.log1p(raw)
    lo, hi = float(np.min(logged)), float(np.max(logged))
    if hi - lo < 1e-8:
        return {**empty, "status": "中性", "summary": "暂无评分"}
    y = (logged - lo) / (hi - lo)
    n = len(y)
    order = max(2, min(3, n // 12))
    peaks, troughs = _local_extrema(y, order=order)

    # 端点不算独立的摆动确认；避免用首尾极值硬凑出两条趋势线。
    min_separation = max(2, int(n * 0.08))
    peaks = [i for i in peaks if i not in (0, n - 1)]
    troughs = [i for i in troughs if i not in (0, n - 1)]
    peaks = [i for j, i in enumerate(peaks) if j == 0 or i - peaks[j - 1] >= min_separation]
    troughs = [i for j, i in enumerate(troughs) if j == 0 or i - troughs[j - 1] >= min_separation]
    if len(peaks) < 2 or len(troughs) < 2:
        return {**empty, "status": "形态不足", "summary": "暂无评分"}

    # 用摆动点估计斜率，再平移截距形成真实包络；不人为扭曲或拉开交叉线。
    _, b_u = _fit_line(peaks, y)
    _, b_l = _fit_line(troughs, y)
    x = np.arange(n, dtype=float)
    a_u = float(np.max(y - b_u * x))
    a_l = float(np.min(y - b_l * x))
    upper = a_u + b_u * x
    lower = a_l + b_l * x
    width = upper - lower

    # 包络须覆盖合理的价格区间，且不能在观测区间内交叉/塌陷。
    if np.any(width <= 1e-6):
        return {**empty, "status": "形态无效", "summary": "暂无评分"}
    # 以首尾 20% 区间平均宽度衡量收缩，降低单根异常成交量的影响。
    band = max(2, n // 5)
    width_start = float(np.median(width[:band]))
    width_end = float(np.median(width[-band:]))
    ratio = width_end / max(width_start, 1e-9)
    shrink_pct = (1.0 - ratio) * 100.0
    angle = _angle_deg(b_u, b_l)

    # 斜率均在归一化 log-volume / bar 空间；eps 仅用于区分近水平线。
    eps = 0.002
    if b_u < -eps and b_l > eps:
        pattern, pattern_label = "symmetrical_triangle", "对称收敛"
    elif abs(b_u) <= eps and b_l > eps:
        pattern, pattern_label = "ascending_triangle", "上沿近水平、下沿抬高"
    elif b_u < -eps and abs(b_l) <= eps:
        pattern, pattern_label = "descending_triangle", "上沿下压、下沿近水平"
    elif b_u > eps and b_l > b_u + eps:
        pattern, pattern_label = "rising_wedge", "量能上移收敛"
    elif b_u < -eps and b_l < -eps and b_l > b_u + eps:
        pattern, pattern_label = "falling_wedge", "量能下移收敛"
    else:
        pattern, pattern_label = "non_convergent_channel", "通道/形态不明确"

    # The displayed graphic is specifically a convergence triangle, not any
    # narrowing wedge/channel. Match the price-triangle rule: upper edge down,
    # lower edge up, with sufficient width contraction.
    converging = pattern == "symmetrical_triangle" and ratio <= 0.78
    expanding = ratio >= 1.20
    quality_components = {}
    if converging:
        status = "收敛中"
        # 形态质量分：只评价成交量结构，不代表突破概率或收益概率。
        contraction_quality = float(np.clip((1.0 - ratio) / 0.65 * 100.0, 0.0, 100.0))
        slope_abs_u, slope_abs_l = abs(float(b_u)), abs(float(b_l))
        slope_balance = (
            min(slope_abs_u, slope_abs_l) / max(slope_abs_u, slope_abs_l) * 100.0
            if max(slope_abs_u, slope_abs_l) > 1e-12 else 0.0
        )
        median_width = max(float(np.median(width)), 1e-9)
        upper_error = np.abs(y[peaks] - upper[peaks])
        lower_error = np.abs(y[troughs] - lower[troughs])
        fit_error = float(np.median(np.concatenate([upper_error, lower_error]))) / median_width
        envelope_fit = float(np.clip(100.0 * (1.0 - fit_error), 0.0, 100.0))
        peak_coverage = (max(peaks) - min(peaks)) / max(n - 1, 1)
        trough_coverage = (max(troughs) - min(troughs)) / max(n - 1, 1)
        swing_coverage = float(np.clip((peak_coverage + trough_coverage) * 50.0, 0.0, 100.0))
        quality_components = {
            "contraction": round(contraction_quality, 1),
            "slope_balance": round(slope_balance, 1),
            "envelope_fit": round(envelope_fit, 1),
            "swing_coverage": round(swing_coverage, 1),
        }
        score = int(round(
            contraction_quality * 0.35
            + slope_balance * 0.20
            + envelope_fit * 0.25
            + swing_coverage * 0.20
        ))
        score = int(np.clip(score, 0, 100))
        summary = f"{score}分"
    elif expanding:
        status, score = "扩张中", 0
        summary = "暂无评分"
    else:
        status, score = "中性", 0
        summary = "暂无评分"

    return {
        "timeframe": timeframe, "label": label, "status": status,
        "converging": bool(converging), "geometry_valid": bool(converging),
        "pattern": pattern, "pattern_label": pattern_label,
        "direction_bias": "not_inferable_from_volume",
        "upper_slope": round(float(b_u), 5), "lower_slope": round(float(b_l), 5),
        "angle_deg": round(float(angle), 2),
        "amplitude_ratio": round(float(ratio), 3),
        "amplitude_shrink_pct": round(float(shrink_pct), 1),
        "score": score, "summary": summary,
        "quality_components": quality_components,
        # Match price-triangle behavior: only a confirmed converging shape may draw.
        "vols": [round(float(v), 4) for v in y.tolist()] if converging else [],
        "upper_line": [round(float(v), 4) for v in upper.tolist()] if converging else [],
        "lower_line": [round(float(v), 4) for v in lower.tolist()] if converging else [],
        "lookback": n,
    }

def _resample_ohlcv(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Resample one-row-per-session daily OHLCV; reject corrupt rows and duplicate dates."""
    if df is None or len(df) == 0 or "volume" not in df.columns or "date" not in df.columns:
        return pd.DataFrame()

    wanted = [c for c in ("date", "open", "high", "low", "close", "volume") if c in df.columns]
    x = df.loc[:, wanted].copy()
    x["date"] = pd.to_datetime(x["date"], errors="coerce")
    x["volume"] = pd.to_numeric(x["volume"], errors="coerce")
    x = x.replace([np.inf, -np.inf], np.nan)
    x = x.dropna(subset=["date", "volume"])
    x = x.loc[x["volume"] >= 0]

    ohlc = [c for c in ("open", "high", "low", "close") if c in x.columns]
    for col in ohlc:
        x[col] = pd.to_numeric(x[col], errors="coerce")
    # If full OHLC is present, a corrupt candle must not contaminate price geometry.
    if all(c in x.columns for c in ("open", "high", "low", "close")):
        x = x.dropna(subset=["open", "high", "low", "close"])
        x = x.loc[
            (x["open"] > 0) & (x["high"] > 0) & (x["low"] > 0) & (x["close"] > 0)
            & (x["high"] >= x["low"])
            & (x["high"] >= x[["open", "close"]].max(axis=1))
            & (x["low"] <= x[["open", "close"]].min(axis=1))
        ]
    if x.empty:
        return pd.DataFrame()

    # Daily bars should be unique per session. Duplicate rows are data duplication,
    # not additional trading sessions; keep the latest source row deterministically.
    x = x.sort_values("date").drop_duplicates(subset=["date"], keep="last")
    x = x.set_index("date")
    x["trading_sessions"] = 1
    agg = {
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
        "trading_sessions": "sum",
    }
    cols_agg = {key: value for key, value in agg.items() if key in x.columns}
    try:
        out = x.resample(rule).agg(cols_agg)
        out = out.dropna(subset=["close"] if "close" in cols_agg else ["volume"])
    except (TypeError, ValueError, KeyError):
        return pd.DataFrame()
    if "volume" in out.columns and "trading_sessions" in out.columns:
        out["avg_daily_volume"] = out["volume"] / out["trading_sessions"].clip(lower=1)
    return out.reset_index()

