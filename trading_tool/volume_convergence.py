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
    # Missing/invalid bars must not be silently removed: that compresses time
    # and can manufacture false slopes or convergence.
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
    x = x.replace([np.inf, -np.inf], np.nan).dropna(subset=["date", "volume"])
    x = x.loc[x["volume"] >= 0]

    for col in ("open", "high", "low", "close"):
        if col in x.columns:
            x[col] = pd.to_numeric(x[col], errors="coerce")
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

    # Daily bars should be unique per session; duplicates are not extra sessions.
    x = x.sort_values("date").drop_duplicates(subset=["date"], keep="last")
    x = x.set_index("date")
    x["trading_sessions"] = 1
    agg = {
        "open": "first", "high": "max", "low": "min", "close": "last",
        "volume": "sum", "trading_sessions": "sum",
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


def _drop_incomplete_period(
    df: pd.DataFrame, timeframe: str, last_observed_date=None, as_of_date=None
) -> pd.DataFrame:
    """Drop only a still-open trailing period; retain elapsed periods when the final session was a holiday."""
    if df is None or df.empty or "date" not in df.columns:
        return pd.DataFrame() if df is None else df
    out = df.copy()
    dates = pd.to_datetime(out["date"], errors="coerce")
    out = out.loc[dates.notna()].copy()
    if out.empty or last_observed_date is None:
        return out
    last = pd.Timestamp(last_observed_date)
    if pd.isna(last):
        return out
    as_of = pd.Timestamp(as_of_date) if as_of_date is not None else pd.Timestamp.now().normalize()
    if timeframe == "W":
        freq = "W-FRI"
        complete = last.to_period(freq) < as_of.to_period(freq) or last.weekday() == 4
    elif timeframe == "M":
        freq = "M"
        month_end = last.to_period("M").end_time.normalize()
        last_session_candidate = month_end
        while last_session_candidate.weekday() >= 5:
            last_session_candidate -= pd.Timedelta(days=1)
        complete = last.to_period("M") < as_of.to_period("M") or last.normalize() == last_session_candidate
    else:
        return out
    if not complete:
        labels = pd.to_datetime(out["date"], errors="coerce")
        out = out.loc[labels.dt.to_period(freq) != last.to_period(freq)].copy()
    return out.reset_index(drop=True)


def _classify_volume_price_tape(frame: pd.DataFrame, timeframe: str) -> Dict[str, Any]:
    """结合完整周期 OHLCV，评估量能参与度、价格推进与多空成交量分布。"""
    label = {"W": "周线", "M": "月线"}.get(timeframe, timeframe)
    empty = {
        "label": "数据不足", "code": "insufficient", "bias": "neutral",
        "detail": f"{label}完整周期样本不足，暂不形成量价结论。",
        "relative_volume": None, "volume_trend_pct": None,
        "price_change_3_pct": None, "price_change_6_pct": None,
        "up_volume_share_pct": None, "close_location_pct": None,
    }
    required = {"close", "volume"}
    if frame is None or len(frame) < 7 or not required.issubset(frame.columns):
        return empty

    x = frame.copy()
    for col in ("close", "volume", "high", "low"):
        if col not in x.columns:
            x[col] = x["close"] if col in ("high", "low") else np.nan
        x[col] = pd.to_numeric(x[col], errors="coerce")
    x = x.replace([np.inf, -np.inf], np.nan).dropna(subset=["close", "volume"])
    x = x.loc[(x["close"] > 0) & (x["volume"] >= 0)].reset_index(drop=True)
    if len(x) < 7:
        return empty

    closes = x["close"].to_numpy(dtype=float)
    # Normalize period totals by observed trading sessions; geometry still uses raw volume.
    volume_col = "avg_daily_volume" if "avg_daily_volume" in x.columns else "volume"
    vols = x[volume_col].to_numpy(dtype=float)
    highs = x["high"].to_numpy(dtype=float)
    lows = x["low"].to_numpy(dtype=float)
    last_v = float(vols[-1])
    baseline = vols[-6:-1]
    baseline_mean = float(np.mean(baseline)) if len(baseline) else 0.0
    if baseline_mean <= 0:
        return empty

    rv = last_v / baseline_mean
    recent3 = float(np.mean(vols[-3:]))
    prior3 = float(np.mean(vols[-6:-3]))
    volume_trend = (recent3 / prior3 - 1.0) * 100.0 if prior3 > 0 else 0.0
    price3 = (closes[-1] / closes[-4] - 1.0) * 100.0
    price6 = (closes[-1] / closes[-7] - 1.0) * 100.0

    # 近 8 个完整周期内，上涨周期与下跌周期的成交量分布。
    changes = np.diff(closes[-9:]) if len(closes) >= 9 else np.diff(closes)
    paired_vols = vols[-len(changes):]
    up_volume = float(np.sum(paired_vols[changes > 0]))
    down_volume = float(np.sum(paired_vols[changes < 0]))
    directional_total = up_volume + down_volume
    up_share = up_volume / directional_total if directional_total > 0 else 0.5

    bar_range = max(float(highs[-1] - lows[-1]), 0.0)
    close_location = (
        (float(closes[-1]) - float(lows[-1])) / bar_range
        if np.isfinite(highs[-1]) and np.isfinite(lows[-1]) and bar_range > 0
        else 0.5
    )
    close_location = float(np.clip(close_location, 0.0, 1.0))

    rising = price3 >= 1.0 or price6 >= 2.5
    falling = price3 <= -1.0 or price6 <= -2.5
    trend_conflict = rising and falling
    active = rv >= 1.25
    quiet = rv <= 0.80
    contracting = volume_trend <= -20.0
    expanding = volume_trend >= 20.0

    if trend_conflict:
        label_text, code, bias = "短期与中期趋势背离", "mixed_horizon_trend", "mixed"
        conclusion = "短期价格动能与较长周期方向不一致，属于反弹/回撤中的周期背离，不能简单归类为单边多空。"
        watch = "观察短期走势能否带动较长周期方向扭转，避免把技术性反弹误判为趋势反转。"
    elif rising and active and (close_location >= 0.55 or up_share >= 0.58):
        label_text, code, bias = "放量上行", "volume_confirmed_rise", "bullish"
        conclusion = "价格上行伴随成交活跃度提升，上涨周期的成交量占比也偏高，量价配合较强。"
        watch = "关注后续回调是否缩量、再上行时能否维持较高参与度。"
    elif falling and active and (close_location <= 0.45 or up_share <= 0.42):
        label_text, code, bias = "放量下行", "volume_confirmed_fall", "bearish"
        conclusion = "价格走弱同时成交明显放大，下跌周期成交量占比较高，卖压参与度偏强。"
        watch = "关注放量下跌是否延续，以及反弹时能否收复关键周期区间。"
    elif rising and quiet:
        label_text, code, bias = "缩量上行", "low_volume_rise", "neutral"
        conclusion = "价格仍在上行，但最新成交量低于近期常态，追随资金参与不足。"
        watch = "若后续不能补量，走势更容易转为震荡；回调缩量则有助于维持结构。"
    elif falling and quiet:
        label_text, code, bias = "缩量回落", "low_volume_fall", "neutral"
        conclusion = "价格回落但成交量低于近期常态，主动抛压暂未明显放大，尚不能单独视为止跌。"
        watch = "观察价格能否企稳，以及反弹时上涨周期成交量占比是否改善。"
    elif not rising and not falling and quiet:
        label_text, code, bias = "缩量整理", "quiet_consolidation", "neutral"
        conclusion = "价格波动收窄且成交参与度下降，市场进入观望或供需暂时平衡阶段。"
        watch = "若与收敛包络同步，说明量能整理较充分；后续放量方向更值得关注。"
    elif active and abs(price3) < 1.5:
        label_text, code, bias = "放量换手", "high_volume_churn", "mixed"
        conclusion = "成交显著放大但价格推进有限，说明该区间多空交换增强，暂未形成有效方向。"
        watch = "结合周期高低点观察放量后收盘位置；持续放量却无法推进，需警惕供给增加。"
    else:
        label_text, code, bias = "量价平衡", "balanced", "neutral"
        conclusion = "价格变化与成交活跃度暂未出现明显背离，量价结构处于常态区间。"
        watch = "重点观察成交量是否连续扩张，以及价格推进能否同步改善。"

    if contracting:
        volume_state = "近三期均量较此前三期收缩"
    elif expanding:
        volume_state = "近三期均量较此前三期回升"
    else:
        volume_state = "近三期均量变化不大"
    pressure = (
        "上涨周期成交量占优" if up_share >= 0.58
        else "下跌周期成交量占优" if up_share <= 0.42
        else "上涨与下跌周期成交量接近"
    )
    detail = (
        f"最近{label}涨跌 {price3:+.1f}%（近六期 {price6:+.1f}%）；"
        f"最新周期成交量为此前五期均量的 {rv:.2f} 倍，{volume_state}（{volume_trend:+.0f}%）；"
        f"{pressure}（上涨周期占 {up_share * 100:.0f}%）。{conclusion}{watch}"
    )
    return {
        "label": label_text, "code": code, "bias": bias, "detail": detail,
        "conclusion": conclusion, "watch": watch,
        "relative_volume": round(rv, 3),
        "volume_trend_pct": round(volume_trend, 1),
        "price_change_3_pct": round(price3, 2),
        "price_change_6_pct": round(price6, 2),
        "up_volume_share_pct": round(up_share * 100.0, 1),
        "close_location_pct": round(close_location * 100.0, 1),
        "volume_state": volume_state,
    }


def _detect_price_convergence(frame: pd.DataFrame, lookback: int = 60) -> Dict[str, Any]:
    """Strict same-timeframe price-convergence check; latest bar is evaluated out of sample."""
    empty = {"forming": False, "status": "数据不足", "breakout": "none", "score": 0, "summary": "暂无评分"}
    required = {"high", "low", "close"}
    if frame is None or len(frame) < 20 or not required.issubset(frame.columns):
        return empty

    x = frame.copy()
    if "date" in x.columns:
        x["date"] = pd.to_datetime(x["date"], errors="coerce")
        x = x.dropna(subset=["date"]).sort_values("date").drop_duplicates("date", keep="last")
    x = x.tail(min(max(1, int(lookback)), len(x))).copy()
    for col in ("high", "low", "close"):
        x[col] = pd.to_numeric(x[col], errors="coerce")
    values = x[["high", "low", "close"]].to_numpy(dtype=float)
    # Do not silently drop a malformed candle and compress the price time axis.
    if not np.isfinite(values).all():
        return empty
    valid = (
        (x["high"] > 0) & (x["low"] > 0) & (x["close"] > 0)
        & (x["high"] >= x["low"])
        & (x["close"] <= x["high"]) & (x["close"] >= x["low"])
    )
    if not bool(valid.all()) or len(x) < 20:
        return empty

    high = np.log(x["high"].to_numpy(dtype=float))
    low = np.log(x["low"].to_numpy(dtype=float))
    close = np.log(x["close"].to_numpy(dtype=float))
    n = len(close)
    # Fit the pattern only on bars before the latest bar. Otherwise the latest
    # breakout bar expands the envelope to contain itself, making a close-based
    # breakout mathematically impossible to detect.
    fit_n = n - 1
    fit_high, fit_low = high[:fit_n], low[:fit_n]
    order = 2 if fit_n < 36 else 3
    peaks, troughs = [], []
    for i in range(order, fit_n - order):
        if fit_high[i] >= np.max(fit_high[i - order:i + order + 1]):
            peaks.append(i)
        if fit_low[i] <= np.min(fit_low[i - order:i + order + 1]):
            troughs.append(i)

    min_separation = max(order + 1, int(fit_n * 0.06))
    peaks = [i for j, i in enumerate(peaks) if j == 0 or i - peaks[j - 1] >= min_separation]
    troughs = [i for j, i in enumerate(troughs) if j == 0 or i - troughs[j - 1] >= min_separation]
    if len(peaks) < 2 or len(troughs) < 2:
        return {**empty, "status": "摆动点不足"}

    peaks = peaks[-5:]
    troughs = troughs[-5:]
    _, upper_slope = _fit_line(peaks, fit_high)
    _, lower_slope = _fit_line(troughs, fit_low)
    eps = 1e-5
    if not (upper_slope < -eps and lower_slope > eps):
        return {**empty, "status": "未形成对称收敛"}

    fit_bars = np.arange(fit_n, dtype=float)
    bars = np.arange(n, dtype=float)
    # Build boundaries from pre-breakout bars, then project them onto the latest bar.
    upper_intercept = float(np.max(fit_high - upper_slope * fit_bars))
    lower_intercept = float(np.min(fit_low - lower_slope * fit_bars))
    upper = upper_intercept + upper_slope * bars
    lower = lower_intercept + lower_slope * bars
    width = upper - lower
    if np.any(width[:fit_n] <= 1e-6) or width[-1] <= 1e-6:
        return {**empty, "status": "边界交叉"}

    band = max(2, fit_n // 5)
    width_start = float(np.median(width[:band]))
    width_end = float(np.median(width[max(0, fit_n - band):fit_n]))
    ratio = width_end / max(width_start, 1e-9)
    if ratio > 0.92:
        return {**empty, "status": "收敛不足"}

    upper_now, lower_now = float(upper[-1]), float(lower[-1])
    breakout = "none"
    if close[-1] > upper_now + np.log(1.002):
        breakout = "up"
    elif close[-1] < lower_now - np.log(1.002):
        breakout = "down"
    # Price-shape score measures contraction and balance only; it is not
    # a breakout probability or a directional prediction.
    contraction_quality = float(np.clip((1.0 - ratio) / 0.45 * 100.0, 0.0, 100.0))
    slope_abs_u, slope_abs_l = abs(float(upper_slope)), abs(float(lower_slope))
    slope_balance = (
        min(slope_abs_u, slope_abs_l) / max(slope_abs_u, slope_abs_l) * 100.0
        if max(slope_abs_u, slope_abs_l) > 1e-12 else 0.0
    )
    score = int(round(np.clip(contraction_quality * 0.75 + slope_balance * 0.25, 0.0, 100.0)))
    return {
        "forming": True,
        "status": "收敛中",
        "breakout": breakout,
        "amplitude_ratio": round(float(ratio), 3),
        "upper_slope": round(float(upper_slope), 7),
        "lower_slope": round(float(lower_slope), 7),
        "score": score,
        "summary": f"{score}分",
    }


def _volume_price_alignment(volume_shape: Dict[str, Any], price_shape: Dict[str, Any], tape: Dict[str, Any]) -> Dict[str, Any]:
    """Combine same-timeframe price/volume structure without inferring direction from volume."""
    volume_forming = bool((volume_shape or {}).get("converging"))
    price_forming = bool((price_shape or {}).get("forming"))
    if volume_forming and price_forming:
        label = "量价同步收敛"
    elif volume_forming:
        label = "仅量能收敛"
    elif price_forming:
        label = "仅价格收敛"
    else:
        label = "未形成同步收敛"

    breakout = (price_shape or {}).get("breakout") if price_forming else "none"
    try:
        relative_volume = float((tape or {}).get("relative_volume"))
    except (TypeError, ValueError):
        relative_volume = 0.0
    if not math.isfinite(relative_volume) or relative_volume < 0:
        relative_volume = 0.0
    if breakout == "up":
        breakout_state = "放量上破候选" if relative_volume >= 1.25 else "上破待量能确认"
    elif breakout == "down":
        breakout_state = "放量下破候选" if relative_volume >= 1.25 else "下破待量能确认"
    else:
        breakout_state = "尚未突破"
    return {
        "label": label,
        "volume_forming": volume_forming,
        "price_forming": price_forming,
        "breakout": breakout or "none",
        "breakout_state": breakout_state,
    }


def compute_volume_convergence(df: pd.DataFrame) -> Dict[str, Any]:
    """基于已完成周/月 OHLCV，联合评估量能收敛与量价参与结构。"""
    empty_w = analyze_volume_series([], "W")
    empty_m = analyze_volume_series([], "M")
    insufficient = {"label": "数据不足", "code": "insufficient", "bias": "neutral",
                    "detail": "完整周期样本不足，暂无法判断。"}
    if df is None or len(df) < 60 or "volume" not in df.columns or "date" not in df.columns:
        empty_price = {"forming": False, "status": "数据不足", "breakout": "none", "score": 0, "summary": "暂无评分"}
        return {
            "weekly": empty_w, "monthly": empty_m,
            "weekly_tape": insufficient, "monthly_tape": insufficient,
            "weekly_price": empty_price, "monthly_price": empty_price,
            "weekly_alignment": _volume_price_alignment(empty_w, empty_price, insufficient),
            "monthly_alignment": _volume_price_alignment(empty_m, empty_price, insufficient),
            "overall": "历史数据不足，暂无法形成周/月量价综合判断。",
        }

    last_daily_date = pd.to_datetime(df["date"], errors="coerce").max()
    wdf = _drop_incomplete_period(_resample_ohlcv(df, "W-FRI"), "W", last_daily_date)
    # Geometry uses average daily volume, not period totals, so short holiday
    # weeks do not masquerade as volume contraction.
    w_volume_col = "avg_daily_volume" if "avg_daily_volume" in wdf.columns else "volume"
    w = analyze_volume_series(
        [float(v) for v in wdf[w_volume_col].tolist()] if len(wdf) else [], "W", lookback=36
    )
    weekly_tape = _classify_volume_price_tape(wdf, "W")
    w["volume_price"] = weekly_tape

    mdf = pd.DataFrame()
    for rule in ("ME", "M", "MS"):
        try:
            candidate = _drop_incomplete_period(_resample_ohlcv(df, rule), "M", last_daily_date)
            if len(candidate) >= 7:
                mdf = candidate
                break
        except Exception:
            mdf = pd.DataFrame()
    m_volume_col = "avg_daily_volume" if "avg_daily_volume" in mdf.columns else "volume"
    m = analyze_volume_series(
        [float(v) for v in mdf[m_volume_col].tolist()] if len(mdf) else [], "M", lookback=24
    )
    monthly_tape = _classify_volume_price_tape(mdf, "M")
    m["volume_price"] = monthly_tape

    # Price and volume are evaluated on the same completed timeframe.
    empty_price = {"forming": False, "status": "数据不足", "breakout": "none", "score": 0, "summary": "暂无评分"}
    weekly_price = _detect_price_convergence(wdf, lookback=60)
    monthly_price = _detect_price_convergence(mdf, lookback=60)
    weekly_alignment = _volume_price_alignment(w, weekly_price, weekly_tape)
    monthly_alignment = _volume_price_alignment(m, monthly_price, monthly_tape)

    wb, mb = weekly_tape.get("bias"), monthly_tape.get("bias")
    wi = weekly_tape.get("code") == "insufficient"
    mi = monthly_tape.get("code") == "insufficient"
    if wi and mi:
        overall = "周线与月线完整周期数据均不足，暂不形成量价方向判断。"
    elif wi:
        overall = f"周线数据不足；仅供参考的月线量价判断：{monthly_tape.get('label', '数据不足')}。"
    elif mi:
        overall = f"月线数据不足；仅供参考的周线量价判断：{weekly_tape.get('label', '数据不足')}。"
    elif wb == "bullish" and mb == "bullish":
        overall = "周月量价共振偏强：两个周期均出现价格上行与成交参与增强的配合，趋势确认度较高。"
    elif wb == "bearish" and mb == "bearish":
        overall = "周月量价共振偏弱：两个周期均出现价格走弱与成交参与增强，卖压信号一致。"
    elif wb == "bullish" and mb != "bearish":
        overall = "周线量价改善、月线尚未转弱：中短期参与度先行回升，长期结构仍需后续月线确认。"
    elif mb == "bullish" and wb != "bearish":
        overall = "月线量价结构偏强、周线暂时整理：长期参与度仍有支撑，短期等待重新放量推进。"
    elif wb == "bearish" and mb != "bullish":
        overall = "周线卖压增强、月线尚未同步转弱：短期风险上升，需观察月线是否出现跟随。"
    elif mb == "bearish" and wb != "bullish":
        overall = "月线量价结构偏弱、周线尚未修复：长期压力仍在，短期反弹需要成交量持续改善。"
    else:
        overall = "周月量价信号暂不一致或均处中性：当前更适合观察价格推进效率与成交参与度的变化。"

    if w.get("converging") and m.get("converging"):
        overall += " 周线与月线量能包络均收敛，代表两个周期的成交波动区间同步压缩。"
    elif w.get("converging"):
        overall += " 周线量能包络正在收敛，短中期成交波动趋于压缩。"
    elif m.get("converging"):
        overall += " 月线量能包络正在收敛，长期成交波动趋于压缩。"

    return {
        "weekly": w, "monthly": m,
        "weekly_tape": weekly_tape, "monthly_tape": monthly_tape,
        "weekly_price": weekly_price, "monthly_price": monthly_price,
        "weekly_alignment": weekly_alignment, "monthly_alignment": monthly_alignment,
        "overall": overall,
    }
