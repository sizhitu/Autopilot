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
        "summary": "成交量样本或有效摆动点不足，暂不绘制收敛形态。",
        "vols": [], "upper_line": [], "lower_line": [],
    }
    if volumes is None:
        return empty
    raw = np.asarray(volumes, dtype=float)
    raw = raw[np.isfinite(raw) & (raw >= 0)]
    if len(raw) < 12:
        return empty

    raw = raw[-max(12, int(lookback)):]
    # 成交量跨周期常呈偏态分布；log1p 降低极端放量柱对拟合的支配。
    logged = np.log1p(raw)
    lo, hi = float(np.min(logged)), float(np.max(logged))
    if hi - lo < 1e-8:
        return {**empty, "status": "中性", "summary": "成交量几乎没有波动，不构成可识别的收敛包络。"}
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
        return {**empty, "status": "形态不足", "summary": "上下沿至少需要各两个独立摆动高点/低点；当前样本不满足，不强行拟合。"}

    # 用摆动点估计斜率，再平移截距形成真实包络；不人为扭曲或拉开交叉线。
    _, b_u = _fit_line(peaks, y)
    _, b_l = _fit_line(troughs, y)
    x = np.arange(n, dtype=float)
    a_u = float(max(y[i] - b_u * i for i in peaks))
    a_l = float(min(y[i] - b_l * i for i in troughs))
    upper = a_u + b_u * x
    lower = a_l + b_l * x
    width = upper - lower

    # 包络须覆盖合理的价格区间，且不能在观测区间内交叉/塌陷。
    if np.any(width <= 1e-6):
        return {**empty, "status": "形态无效", "summary": "拟合上下沿在观察区间内交叉或塌陷，已拒绝绘图。"}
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

    converging = pattern != "non_convergent_channel" and ratio <= 0.78
    expanding = ratio >= 1.20
    if converging:
        status = "收敛中"
        score = int(max(0, min(100, 50 + shrink_pct * 0.5)))
        summary = (
            f"{label}成交量包络呈{pattern_label}：上沿斜率 {b_u:+.4f}、下沿斜率 {b_l:+.4f}，"
            f"两轨夹角 {angle:.1f}°，末端包络宽度较起始收缩 {shrink_pct:.0f}%。"
            "这是量能结构描述，不代表股价方向；需结合价格突破及相对成交量确认。"
        )
    elif expanding:
        status, score = "扩张中", 20
        summary = f"{label}成交量包络宽度扩大约 {(ratio - 1) * 100:.0f}%，当前不属于收敛结构。"
    else:
        status, score = "中性", 35
        summary = f"{label}成交量上下沿未形成可靠收敛：{pattern_label}，包络宽度比 {ratio:.2f}。"

    return {
        "timeframe": timeframe, "label": label, "status": status,
        "converging": bool(converging), "geometry_valid": True,
        "pattern": pattern, "pattern_label": pattern_label,
        "direction_bias": "not_inferable_from_volume",
        "upper_slope": round(float(b_u), 5), "lower_slope": round(float(b_l), 5),
        "angle_deg": round(float(angle), 2),
        "amplitude_ratio": round(float(ratio), 3),
        "amplitude_shrink_pct": round(float(shrink_pct), 1),
        "score": score, "summary": summary,
        "vols": [round(float(v), 4) for v in y.tolist()],
        "upper_line": [round(float(v), 4) for v in upper.tolist()],
        "lower_line": [round(float(v), 4) for v in lower.tolist()],
        "lookback": n,
    }

def _resample_ohlcv(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    if df is None or len(df) == 0 or "volume" not in df.columns:
        return pd.DataFrame()
    if "date" not in df.columns:
        return pd.DataFrame()
    # 避免无谓整表 copy：只取需要的列
    cols = [c for c in ("date", "open", "high", "low", "close", "volume") if c in df.columns]
    x = df.loc[:, cols]
    if not pd.api.types.is_datetime64_any_dtype(x["date"].dtype):
        x = x.copy()
        x["date"] = pd.to_datetime(x["date"])
    else:
        x = x.set_index("date")
        if not x.index.is_monotonic_increasing:
            x = x.sort_index()
        # already indexed path below
        agg = {
            "open": "first",
            "high": "max",
            "low": "min",
            "close": "last",
            "volume": "sum",
        }
        cols_agg = {k: v for k, v in agg.items() if k in x.columns}
        try:
            out = x.resample(rule).agg(cols_agg).dropna(subset=["close"] if "close" in cols_agg else ["volume"])
        except Exception:
            return pd.DataFrame()
        return out.reset_index()
    x = x.set_index("date")
    if not x.index.is_monotonic_increasing:
        x = x.sort_index()
    agg = {
        "open": "first",
        "high": "max",
        "low": "min",
        "close": "last",
        "volume": "sum",
    }
    cols = {k: v for k, v in agg.items() if k in x.columns}
    try:
        out = x.resample(rule).agg(cols).dropna(subset=["close"] if "close" in cols else ["volume"])
    except Exception:
        return pd.DataFrame()
    return out.reset_index()


def _drop_incomplete_period(df: pd.DataFrame, timeframe: str, last_observed_date=None) -> pd.DataFrame:
    """Drop the trailing partial week/month using the original daily-bar date, not resample labels."""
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
    if timeframe == "W":
        complete = last.weekday() == 4  # W-FRI closes only after Friday's session/bar
        freq = "W-FRI"
    elif timeframe == "M":
        month_end = last.to_period("M").end_time.normalize()
        last_session_candidate = month_end
        while last_session_candidate.weekday() >= 5:
            last_session_candidate -= pd.Timedelta(days=1)
        complete = last.normalize() == last_session_candidate
        freq = "M"
    else:
        return out
    if not complete:
        labels = pd.to_datetime(out["date"], errors="coerce")
        out = out.loc[labels.dt.to_period(freq) != last.to_period(freq)].copy()
    return out.reset_index(drop=True)


def _classify_weekly_tape(wdf: pd.DataFrame) -> Dict[str, Any]:
    """
    周线量价状态：放量上涨 / 缩量止跌 / 放量下跌 等。
    用最近 1 周相对前 4 周均量、以及近 1～2 周涨跌判断。
    """
    empty = {
        "label": "数据不足",
        "code": "insufficient",
        "detail": "周线样本不足，暂无法判断量价状态。",
    }
    if wdf is None or len(wdf) < 5:
        return empty
    if "close" not in wdf.columns or "volume" not in wdf.columns:
        return empty

    closes = wdf["close"].astype(float).tolist()
    vols = wdf["volume"].astype(float).tolist()
    last_c, prev_c = closes[-1], closes[-2]
    last_v = vols[-1]
    base_vols = vols[-5:-1]
    avg_v = sum(base_vols) / max(len(base_vols), 1)
    if avg_v <= 0:
        return empty

    chg = (last_c - prev_c) / prev_c * 100.0 if prev_c else 0.0
    # 近两周方向（减弱单周噪声）
    if len(closes) >= 3:
        chg2 = (last_c - closes[-3]) / closes[-3] * 100.0
    else:
        chg2 = chg
    vol_ratio = last_v / avg_v

    up = chg > 0.3 or (chg > 0 and chg2 > 0.5)
    down = chg < -0.3 or (chg < 0 and chg2 < -0.5)
    flat = not up and not down
    heavy = vol_ratio >= 1.25
    light = vol_ratio <= 0.85

    if up and heavy:
        label, code = "放量上涨", "vol_up_rise"
        detail = (
            f"近周收涨约 {chg:+.1f}%，成交量为近四周均量的 {vol_ratio:.2f} 倍，偏放量推动。"
            f"若此前周线处于收敛，需看后续一两周是否放量延续、还是迅速缩量回补整理区。"
        )
    elif up and light:
        label, code = "缩量上涨", "vol_down_rise"
        detail = (
            f"近周收涨约 {chg:+.1f}%，但量能为均量的 {vol_ratio:.2f} 倍，上涨缺乏量能确认，"
            f"更像修复或弱反弹；收敛结束后若无放量，向上打开的可靠性偏低。"
        )
    elif down and heavy:
        label, code = "放量下跌", "vol_up_fall"
        detail = (
            f"近周收跌约 {chg:+.1f}%，量能为均量的 {vol_ratio:.2f} 倍，偏放量抛压。"
            f"周线收敛若被向下放量打开，优先观察是否回补失败、波动是否继续扩张。"
        )
    elif down and light:
        label, code = "缩量止跌/缩量阴跌", "vol_down_fall"
        detail = (
            f"近周收跌约 {chg:+.1f}%，量能仅均量的 {vol_ratio:.2f} 倍。"
            f"缩量下跌有时是抛压衰竭（止跌雏形），也可能是阴跌无人接；需等放量周确认方向。"
        )
    elif flat and light:
        label, code = "缩量整理", "vol_down_flat"
        detail = (
            f"近周涨跌约 {chg:+.1f}%，量能缩至均量的 {vol_ratio:.2f} 倍，典型缩量整理。"
            f"与周线收敛同向时，关键看收敛结束后第一根（或前几根）带量周K的方向与是否回补。"
        )
    elif flat and heavy:
        label, code = "放量震荡", "vol_up_flat"
        detail = (
            f"近周价格近乎走平（{chg:+.1f}%），但量能达均量的 {vol_ratio:.2f} 倍，多空交换激烈。"
            f"收敛末端若持续放量而不选择方向，突破信号需等收盘站稳再确认。"
        )
    else:
        label, code = "量价中性", "neutral"
        detail = (
            f"近周涨跌 {chg:+.1f}%，量能比 {vol_ratio:.2f}，未形成清晰的放量/缩量方向标签。"
        )

    return {
        "label": label,
        "code": code,
        "detail": detail,
        "week_change_pct": round(chg, 2),
        "vol_ratio": round(vol_ratio, 2),
    }


def compute_volume_convergence(df: pd.DataFrame) -> Dict[str, Any]:
    """
    从日线 OHLCV 计算**周 / 月**成交量收敛（日线噪声大，不再输出）。
    并给出周线量价状态一句话，便于理解关键观察点。
    """
    empty_w = analyze_volume_series([], "W")
    empty_m = analyze_volume_series([], "M")
    guide = (
        "量能收敛只描述成交量包络变窄，不预判股价方向；价格需收盘有效突破上下轨后，"
        "再结合相对成交量和回踩是否回补判断有效性。月线用于观察更长周期量能结构；日线噪声较大，已省略。"
    )
    if df is None or len(df) < 60 or "volume" not in df.columns or "date" not in df.columns:
        return {
            "weekly": empty_w,
            "monthly": empty_m,
            "weekly_tape": {"label": "数据不足", "code": "insufficient", "detail": "数据不足"},
            "overall": "数据不足",
            "guide": guide,
        }

    _last_daily_date = pd.to_datetime(df["date"], errors="coerce").max()
    wdf = _drop_incomplete_period(_resample_ohlcv(df, "W-FRI"), "W", _last_daily_date)
    w = analyze_volume_series(
        [float(v) for v in wdf["volume"].tolist()] if len(wdf) else [],
        "W",
        lookback=36,
    )
    tape = _classify_weekly_tape(wdf)

    mdf = pd.DataFrame()
    for rule in ("ME", "M", "MS"):
        try:
            mdf = _drop_incomplete_period(_resample_ohlcv(df, rule), "M", _last_daily_date)
            if len(mdf) >= 12:
                break
        except Exception:
            mdf = pd.DataFrame()
    m = analyze_volume_series(
        [float(v) for v in mdf["volume"].tolist()] if len(mdf) else [],
        "M",
        lookback=24,
    )

    # overall：围绕周+月
    parts = []
    if w.get("converging"):
        parts.append("周线量能收敛中")
    elif "扩张" in str(w.get("status") or ""):
        parts.append("周线量能扩张")
    else:
        parts.append(f"周线量能{w.get('status') or '中性'}")

    if m.get("converging"):
        parts.append("月线量能包络收敛")
    elif "扩张" in str(m.get("status") or ""):
        parts.append("月线扩张（大级别仍活跃）")
    else:
        parts.append(f"月线{m.get('status') or '中性'}")

    tape_label = tape.get("label") or ""
    overall = "；".join(parts)
    if tape_label and tape_label != "数据不足":
        overall = f"周线量价：{tape_label}。{overall}"

    return {
        "weekly": w,
        "monthly": m,
        "weekly_tape": tape,
        "overall": overall,
        "guide": guide,
    }
