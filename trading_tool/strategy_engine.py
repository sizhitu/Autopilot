"""
藤本茂交易哲学融合策略引擎
=======================================
三层一体：系统层(趋势+指标) + 工具层(斐波那契) + 时机层(九转+量价)
藤本茂阶梯仅作仓位建议，不参与「通过/不通过」门槛。

独立模块，不含 GUI，可被任何前端调用。
"""

import numpy as np
import pandas as pd
import os
import time


def _strategy_perf_call(stage: str, fn, *args, **kwargs):
    """Opt-in timing for expensive strategy sub-stages; logs no symbol or payload."""
    if (os.getenv("API_PERF_LOGGING") or "").strip().lower() not in ("1", "true", "yes", "on"):
        return fn(*args, **kwargs)
    started = time.perf_counter()
    outcome = "ok"
    try:
        return fn(*args, **kwargs)
    except Exception:
        outcome = "error"
        raise
    finally:
        print(
            f"strategy_stage stage={stage} outcome={outcome} "
            f"duration_ms={(time.perf_counter() - started) * 1000:.2f}",
            flush=True,
        )
from dataclasses import dataclass, field
from typing import Optional
from enum import Enum

try:
    from nine_turn import calc_nine_turn
except Exception:  # pragma: no cover
    calc_nine_turn = None

try:
    from volume_price_divergence import detect_volume_price_divergence, volume_supports_side
except Exception:  # pragma: no cover
    detect_volume_price_divergence = None
    volume_supports_side = None

try:
    from volume_convergence import compute_volume_convergence
except Exception:  # pragma: no cover
    compute_volume_convergence = None

try:
    from price_triangle import detect_price_triangle
except Exception:  # pragma: no cover
    detect_price_triangle = None

try:
    from support_zone import detect_support_zone
except Exception:  # pragma: no cover
    detect_support_zone = None


class SignalType(Enum):
    BUY = "买入"
    SELL = "卖出"
    HOLD = "持有"
    WAIT = "观望"
    ADD = "加仓"
    LIGHT_BUY = "轻仓试错"


ATR_HIGH_PCT = 5.0
ATR_EXTREME_PCT = 8.0


def _volume_convergence_display(item):
    """Preserve the volume algorithm's score state; missing data is not a zero score."""
    if not isinstance(item, dict):
        return {"summary": "暂无评分", "score": 0}
    summary = item.get("summary")
    if not summary or summary == "暂无评分":
        return {"summary": "暂无评分", "score": 0}
    try:
        score = int(item.get("score"))
    except (TypeError, ValueError):
        return {"summary": "暂无评分", "score": 0}
    return {"summary": str(summary), "score": score}




def _apply_atr_risk_overlay(signal, action: str, atr_pct, current_position_pct: float):
    """Reconcile valid buy/add signals with elevated volatility, without treating ATR as a sell trigger."""
    if signal not in (SignalType.BUY, SignalType.ADD) or atr_pct is None or atr_pct <= ATR_HIGH_PCT:
        return signal, action, 1.0, None
    if current_position_pct > 0:
        return SignalType.HOLD, "高波动约束：暂停加仓，已有仓位持有观察", 0.0, "add_blocked"
    if atr_pct > ATR_EXTREME_PCT:
        return SignalType.WAIT, "高波动约束：暂停新开仓，等待波动回落", 0.0, "extreme"
    return SignalType.LIGHT_BUY, "高波动约束：轻仓试错，严格控制仓位", 0.5, "high"


class TrendType(Enum):
    BULL = "多头趋势"
    BEAR = "空头趋势"
    RANGE = "震荡"


def classify_trend_label(trend: TrendType, trend_detail: str, mas: dict, close: float) -> str:
    """Return the shared four-character trend label used by analysis and watchlist."""
    if trend == TrendType.BEAR:
        return "空头趋势"
    if trend == TrendType.RANGE:
        return "区间震荡"
    try:
        ma5 = float(mas.get(5)) if mas.get(5) is not None else None
        ma10 = float(mas.get(10)) if mas.get(10) is not None else None
        price = float(close)
    except (TypeError, ValueError):
        ma5 = ma10 = None
        price = 0.0
    # Confirmed short-term deterioration inside a medium-term bull trend.
    if ma5 is not None and ma10 is not None and ma5 < ma10 and price < ma10:
        return "多头回调"
    if "强多头" in (trend_detail or ""):
        return "强势多头"
    return "震荡多头"


@dataclass
class IndicatorResult:
    """单个指标计算结果"""
    name: str
    value: float
    signal: str       # "看多" / "看空" / "中性"
    detail: str = ""


@dataclass
class FibLevel:
    level: float      # 0.382, 0.5, 0.618, 0.786
    price: float
    tested: bool = False       # 价格是否触及
    reacted: bool = False      # 是否有市场反应确认
    reaction_signal: str = ""  # 反应类型描述
    signal_date: Optional[str] = None  # 触发反应的实际交易日


@dataclass
class StrategyResult:
    """策略完整输出"""
    trend: TrendType
    signal: SignalType
    action: str               # 人类可读操作建议
    position_pct: float       # 建议仓位百分比
    entry_price: Optional[float]
    stop_loss: Optional[float]
    target_prices: list       # 目标价列表
    fib_levels: list          # FibLevel 列表
    indicators: list          # IndicatorResult 列表
    layers_consistent: dict   # 三层一致性检验
    trend_label: str = "区间震荡"
    risk_warning: str = ""
    chart_data: dict = field(default_factory=dict)


class FujimotoStrategy:
    """藤本茂融合策略引擎"""

    # 藤本茂阶梯规则
    BUY_LADDER = [
        (-0.05, 0.00, "下跌5%不操作（噪音区间）"),
        (-0.15, 0.10, "下跌15%增持10%"),
        (-0.25, 0.25, "下跌25%增持25%"),
    ]
    SELL_LADDER = [
        (0.05, 0.00, "上涨5%继续持有"),
        (0.15, 0.00, "上涨15%继续持有"),
        (0.25, 0.10, "上涨25%卖出10%"),
        (0.35, 0.20, "上涨35%卖出20%"),
        (0.45, 0.30, "上涨45%卖出30%"),
        (0.60, 0.40, "上涨60%卖出40%"),
        (1.00, 1.00, "上涨100%清仓"),
    ]

    MA_PERIODS = [5, 10, 20, 30, 50, 100, 120, 150, 200, 250]

    def __init__(self, total_capital: float = 100000,
                 risk_per_trade: float = 0.02,
                 max_position: float = 0.70,
                 entry_price: Optional[float] = None):
        """
        Args:
            total_capital: 总资金
            risk_per_trade: 单笔最大风险比例
            max_position: 最大总仓位比例
            entry_price: 初始建仓价（用于追踪涨跌幅）
        """
        self.total_capital = total_capital
        self.risk_per_trade = risk_per_trade
        self.max_position = max_position
        self.entry_price = entry_price

    # ================================================================
    #  系统层：均线与指标
    # ================================================================

    def _calc_ma(self, df: pd.DataFrame, periods: Optional[list] = None) -> dict:
        """计算均线（周期可自适应）"""
        if periods is None:
            periods = self.MA_PERIODS
        mas = {}
        for p in periods:
            if len(df) >= p:
                mas[p] = df['close'].rolling(p).mean().iloc[-1]
            else:
                mas[p] = None
        return mas

    def _calc_vwma(self, df: pd.DataFrame, period: int = 20) -> Optional[float]:
        """成交量加权均线（周期自适应）"""
        period = min(period, max(5, len(df) // 2))
        if len(df) < period:
            return None
        subset = df.tail(period)
        if subset['volume'].sum() == 0:
            return None
        return (subset['close'] * subset['volume']).sum() / subset['volume'].sum()

    def _strong_gap_threshold(self, atr_pct: Optional[float]) -> float:
        """
        「>>」相对 MA120 的最小偏离，随标的波动自适应。
        - 稳健低波（日 ATR% 较低）：约 3%~5%
        - 波动抬升：阈值逐步上调
        - 高波：至少约 20%，可再上浮
        atr_pct: ATR/收盘价*100，例如 1.5 表示 1.5%。
        """
        if atr_pct is None or atr_pct <= 0:
            return 0.05
        a = float(atr_pct)
        if a < 1.0:
            thr = 0.03
        elif a < 1.5:
            # 1.0→3%, 1.5→5%
            thr = 0.03 + (a - 1.0) * 0.04
        elif a < 2.5:
            # 1.5→5%, 2.5→12%
            thr = 0.05 + (a - 1.5) * 0.07
        elif a < 4.0:
            # 2.5→12%, 4.0→20%
            thr = 0.12 + (a - 2.5) * (0.08 / 1.5)
        else:
            # 高波：≥20%，随 ATR 再缓增，封顶 35%
            thr = 0.20 + (a - 4.0) * 0.025
        return float(min(0.35, max(0.03, thr)))

    def _judge_trend(self, mas: dict, vwma: Optional[float], close: float,
                     short_periods: list, long_periods: list,
                     atr_pct: Optional[float] = None) -> tuple:
        """
        均线趋势判断（权重核心）。
        强多头参考：MA5>MA10>MA20>MA30 且相对 MA120「>>」
        （偏离阈值随 ATR 波动自适应：稳 3%~5%，高波 ≥20%）。
        """
        def _m(p):
            v = mas.get(p)
            return float(v) if v is not None else None

        m5, m10, m20, m30 = _m(5), _m(10), _m(20), _m(30)
        m50, m100, m120, m200 = _m(50), _m(100), _m(120) or _m(100), _m(200)

        # 纠缠：短均线挤在一起
        short_chain = [x for x in (m5, m10, m20, m30) if x is not None]
        if len(short_chain) >= 3 and close > 0:
            spread = (max(short_chain) - min(short_chain)) / close
            if spread < 0.01:
                return TrendType.RANGE, "短期均线纠缠（差异<1%），趋势不明"

        # 标准多头/空头排列：5>10>20>30 / 反向
        stack_bull = (
            m5 is not None and m10 is not None and m20 is not None and m30 is not None
            and m5 > m10 > m20 > m30
        )
        stack_bear = (
            m5 is not None and m10 is not None and m20 is not None and m30 is not None
            and m5 < m10 < m20 < m30
        )
        # 退化：至少 5>10>20
        soft_bull = (
            m5 is not None and m10 is not None and m20 is not None
            and m5 > m10 > m20 and not stack_bear
        )
        soft_bear = (
            m5 is not None and m10 is not None and m20 is not None
            and m5 < m10 < m20 and not stack_bull
        )

        # >>120：偏离阈值随波动自适应（稳约3%~5%，高波≥20%）
        gap_thr = self._strong_gap_threshold(atr_pct)
        strong_above_120 = False
        strong_below_120 = False
        gap = 0.0
        if m120 is not None and m30 is not None and m120 > 0:
            gap = (m30 - m120) / m120
            strong_above_120 = gap >= gap_thr
            strong_below_120 = gap <= -gap_thr

        vwma_bull = vwma is not None and close > vwma
        vwma_bear = vwma is not None and close < vwma
        price_above_30 = m30 is not None and close > m30
        price_below_30 = m30 is not None and close < m30

        # 强上涨：5>10>20>30 >> 120，价在短均线上方
        if stack_bull and strong_above_120 and (vwma_bull or price_above_30):
            gap_pct = (m30 - m120) / m120 * 100 if m120 else 0
            return (
                TrendType.BULL,
                f"强多头排列 MA5>10>20>30 且 MA30 高于 MA120 约 {gap_pct:.1f}%"
                f"（>>阈值 {gap_thr*100:.0f}%·ATR约{atr_pct if atr_pct is not None else '—'}%）"
                + ("，VWMA 确认" if vwma_bull else ""),
            )
        if stack_bear and strong_below_120 and (vwma_bear or price_below_30):
            gap_pct = (m120 - m30) / m120 * 100 if m120 else 0
            return (
                TrendType.BEAR,
                f"强空头排列 MA5<10<20<30 且 MA30 低于 MA120 约 {gap_pct:.1f}%"
                f"（>>阈值 {gap_thr*100:.0f}%·ATR约{atr_pct if atr_pct is not None else '—'}%）"
                + ("，VWMA 确认" if vwma_bear else ""),
            )

        # 普通多头：完整或软排列 + 价/VWMA 配合
        if stack_bull and (vwma_bull or price_above_30):
            note = "（相对 120 日线未拉开）" if m120 and not strong_above_120 else ""
            return TrendType.BULL, "多头排列 MA5>10>20>30" + note
        if soft_bull and (vwma_bull or (m20 is not None and close > m20)):
            return TrendType.BULL, "偏多排列 MA5>10>20（未齐 30）"
        if stack_bear and (vwma_bear or price_below_30):
            return TrendType.BEAR, "空头排列 MA5<10<20<30"
        if soft_bear and (vwma_bear or (m20 is not None and close < m20)):
            return TrendType.BEAR, "偏空排列 MA5<10<20"

        return TrendType.RANGE, "均线未形成稳定多空排列"

    def _system_layer_score(self, trend: TrendType, indicators: list) -> tuple:
        """
        系统层加权评分（非等权四票）。
        MACD 动量 > RSI > VOL 量能 > ATR 波动（ATR 偏风控，权重最低）。
        趋势市中：RSI 超买/超卖的逆向信号降权（强趋势里超买常见，不视为否决）。
        """
        weights = {"MACD": 0.40, "RSI": 0.30, "VOL": 0.20, "ATR": 0.10}
        score = 0.0
        parts = []
        for ind in indicators:
            w = weights.get(ind.name, 0.15)
            sig = ind.signal
            # 趋势跟随语境：多头里 RSI 超买、空头里 RSI 超卖 → 按中性处理（半权惩罚最多）
            if ind.name == "RSI":
                if trend == TrendType.BULL and sig == "看空":
                    score -= w * 0.25
                    parts.append(f"RSI超买降权")
                    continue
                if trend == TrendType.BEAR and sig == "看多":
                    score += w * 0.25
                    parts.append(f"RSI超卖降权")
                    continue
            # ATR 过高仅作轻量风险扣分，不对称否决趋势
            if ind.name == "ATR" and sig == "看空":
                score -= w * 0.5
                parts.append(f"ATR波动偏高")
                continue
            if sig == "看多":
                score += w
                parts.append(f"{ind.name}多×{w:.2f}")
            elif sig == "看空":
                score -= w
                parts.append(f"{ind.name}空×{w:.2f}")
            else:
                parts.append(f"{ind.name}中")

        sys_bull = trend == TrendType.BULL and score >= 0.15
        sys_bear = trend == TrendType.BEAR and score <= -0.15
        detail = f"加权分={score:+.2f}（" + "，".join(parts) + "）"
        return sys_bull, sys_bear, score, detail

    def _system_pass(self, trend: TrendType, trend_detail: str, indicators: list) -> tuple:
        """结合均线趋势与加权指标，返回 sys_bull, sys_bear, status_extra"""
        sys_bull, sys_bear, score, wdetail = self._system_layer_score(trend, indicators)
        # 强排列：均线已是主证据，允许指标接近中性
        if trend == TrendType.BULL and "强多头" in (trend_detail or "") and score >= -0.15:
            sys_bull = True
        if trend == TrendType.BEAR and "强空头" in (trend_detail or "") and score <= 0.15:
            sys_bear = True
        return sys_bull, sys_bear, wdetail

    def _calc_rsi(self, df: pd.DataFrame, period: int = 14) -> IndicatorResult:
        """RSI 指标"""
        if len(df) < period + 1:
            return IndicatorResult("RSI", 0, "中性", "数据不足")

        delta = df['close'].diff()
        gain = delta.where(delta > 0, 0).rolling(period).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(period).mean()
        rs = gain / loss.replace(0, np.nan)
        rsi = 100 - (100 / (1 + rs))
        rsi_val = rsi.iloc[-1]

        if pd.isna(rsi_val):
            return IndicatorResult("RSI", 0, "中性", "计算异常")

        if rsi_val < 30:
            sig = "看多"
            detail = f"RSI={rsi_val:.1f} 超卖，反弹可能"
        elif rsi_val > 70:
            sig = "看空"
            detail = f"RSI={rsi_val:.1f} 超买，回调风险"
        else:
            sig = "中性"
            detail = f"RSI={rsi_val:.1f} 正常区间"
        return IndicatorResult("RSI", rsi_val, sig, detail)

    def _calc_macd(self, df: pd.DataFrame,
                   fast: int = 12, slow: int = 26, signal: int = 9) -> IndicatorResult:
        """MACD 指标"""
        if len(df) < slow + signal:
            return IndicatorResult("MACD", 0, "中性", "数据不足")

        ema_fast = df['close'].ewm(span=fast, adjust=False).mean()
        ema_slow = df['close'].ewm(span=slow, adjust=False).mean()
        dif = ema_fast - ema_slow
        dea = dif.ewm(span=signal, adjust=False).mean()
        hist = dif - dea

        dif_val, dea_val, hist_val = dif.iloc[-1], dea.iloc[-1], hist.iloc[-1]
        prev_hist = hist.iloc[-2] if len(hist) >= 2 else 0

        if dif_val > dea_val and hist_val > prev_hist:
            sig = "看多"
            detail = f"MACD金叉，柱状图扩大 DIF={dif_val:.2f}"
        elif dif_val < dea_val and hist_val < prev_hist:
            sig = "看空"
            detail = f"MACD死叉，柱状图扩大 DIF={dif_val:.2f}"
        else:
            sig = "中性"
            detail = f"MACD方向不明 DIF={dif_val:.2f} DEA={dea_val:.2f}"
        return IndicatorResult("MACD", dif_val, sig, detail)

    def _calc_atr(self, df: pd.DataFrame, period: int = 14) -> IndicatorResult:
        """ATR 波动率"""
        if len(df) < period + 1:
            return IndicatorResult("ATR", 0, "中性", "数据不足")

        high, low, close = df['high'], df['low'], df['close']
        tr1 = high - low
        tr2 = (high - close.shift()).abs()
        tr3 = (low - close.shift()).abs()
        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        atr = tr.rolling(period).mean()
        atr_val = atr.iloc[-1]
        close_val = close.iloc[-1]
        atr_pct = atr_val / close_val * 100 if close_val else 0

        if atr_pct > ATR_EXTREME_PCT:
            sig = "中性"
            detail = f"ATR={atr_val:.2f} ({atr_pct:.1f}%) 波动极高，暂停新开仓"
        elif atr_pct > ATR_HIGH_PCT:
            sig = "中性"
            detail = f"ATR={atr_val:.2f} ({atr_pct:.1f}%) 波动偏高，买入信号需降级"
        elif atr_pct < 1:
            sig = "中性"
            detail = f"ATR={atr_val:.2f} ({atr_pct:.1f}%) 波动极低，关注突破"
        else:
            sig = "看多"
            detail = f"ATR={atr_val:.2f} ({atr_pct:.1f}%) 波动正常"
        return IndicatorResult("ATR", atr_val, sig, detail)

    def _calc_volume_signal(self, df: pd.DataFrame, period: int = 10) -> IndicatorResult:
        """成交量信号"""
        if len(df) < period + 1:
            return IndicatorResult("VOL", 0, "中性", "数据不足")

        recent_vol = df['volume'].tail(period).mean()
        prev_vol = df['volume'].iloc[-period*2:-period].mean() if len(df) >= period*2 else recent_vol
        ratio = recent_vol / prev_vol if prev_vol else 1.0

        price_up = df['close'].iloc[-1] > df['close'].iloc[-period] if len(df) > period else True

        if ratio > 1.5 and price_up:
            sig = "看多"
            detail = f"放量上涨 (量比={ratio:.2f})"
        elif ratio > 1.5 and not price_up:
            sig = "看空"
            detail = f"放量下跌 (量比={ratio:.2f})"
        elif ratio < 0.6:
            sig = "中性"
            detail = f"缩量 (量比={ratio:.2f})"
        else:
            sig = "中性"
            detail = f"量能平稳 (量比={ratio:.2f})"
        return IndicatorResult("VOL", ratio, sig, detail)

    # ================================================================
    #  工具层：斐波那契
    # ================================================================

    @staticmethod
    def _is_directional_volume_confirmation(df: pd.DataFrame, idx: int, side: str) -> bool:
        """
        放量确认必须同时具备量能与价格方向证据，不能仅凭单日成交量跳升定性。
        - 量能：当日成交量 > 前 5 根（不含当日）均量的 1.2 倍；
        - 多侧：阳线、收盘高于前收，且收盘位于当日振幅上方 60%；
        - 空侧：阴线、收盘低于前收，且收盘位于当日振幅下方 40%。
        多空条件互斥；数据不足、零振幅或无效数值均不确认。
        """
        if side not in ("bullish", "bearish") or idx <= 0 or idx >= len(df):
            return False
        required = {"open", "high", "low", "close", "volume"}
        if not required.issubset(df.columns):
            return False

        candle = df.iloc[idx]
        prev = df.iloc[idx - 1]
        prior_volume = pd.to_numeric(
            df["volume"].iloc[max(0, idx - 5):idx], errors="coerce"
        ).dropna()
        values = [
            candle["open"], candle["high"], candle["low"],
            candle["close"], candle["volume"], prev["close"]
        ]
        if len(prior_volume) < 3 or not np.isfinite(np.asarray(values, dtype=float)).all():
            return False
        baseline = float(prior_volume.mean())
        day_range = float(candle["high"] - candle["low"])
        if baseline <= 0 or day_range <= 0:
            return False
        if float(candle["volume"]) <= baseline * 1.2:
            return False

        close_location = (float(candle["close"]) - float(candle["low"])) / day_range
        if side == "bullish":
            return (
                candle["close"] > candle["open"]
                and candle["close"] > prev["close"]
                and close_location >= 0.60
            )
        return (
            candle["close"] < candle["open"]
            and candle["close"] < prev["close"]
            and close_location <= 0.40
        )

    @staticmethod
    def _detect_valid_fib_swing(
        df: pd.DataFrame,
        lookback: int = 120,
        left_bars: int = 3,
        right_bars: int = 3,
        min_bars: int = 5,
        min_move_pct: float = 0.05,
        min_atr_multiple: float = 2.0,
    ) -> Optional[dict]:
        """
        Detect the latest *confirmed* impulse swing from alternating fractal pivots.

        A pivot is only knowable after right_bars have elapsed. The returned
        endpoint is therefore always confirmed using data available at the
        current row; this same function can safely be replayed on historical
        prefixes without look-ahead bias.

        Consecutive pivots of the same type are compressed to the more extreme
        one. Only the latest adjacent low->high or high->low pair is eligible.
        The move must span min_bars and exceed max(5% of its origin, 2 ATR).
        """
        required = {"high", "low", "close"}
        if df is None or not required.issubset(df.columns):
            return None
        recent = df.tail(max(int(lookback), left_bars + right_bars + 2)).copy()
        if len(recent) < left_bars + right_bars + 1:
            return None

        highs = pd.to_numeric(recent["high"], errors="coerce").to_numpy(dtype=float)
        lows = pd.to_numeric(recent["low"], errors="coerce").to_numpy(dtype=float)
        closes = pd.to_numeric(recent["close"], errors="coerce").to_numpy(dtype=float)
        if not (np.isfinite(highs).all() and np.isfinite(lows).all() and np.isfinite(closes).all()):
            return None
        if np.any(highs < lows) or np.any(closes <= 0):
            return None

        pivots = []
        start = left_bars
        stop = len(recent) - right_bars
        for i in range(start, stop):
            left_h = highs[i-left_bars:i]
            right_h = highs[i+1:i+right_bars+1]
            left_l = lows[i-left_bars:i]
            right_l = lows[i+1:i+right_bars+1]
            is_high = highs[i] > np.max(left_h) and highs[i] >= np.max(right_h)
            is_low = lows[i] < np.min(left_l) and lows[i] <= np.min(right_l)
            if is_high == is_low:
                continue
            pivot = {
                "type": "high" if is_high else "low",
                "idx": int(i + (len(df) - len(recent))),
                "price": float(highs[i] if is_high else lows[i]),
            }
            if pivots and pivots[-1]["type"] == pivot["type"]:
                more_extreme = (
                    pivot["price"] > pivots[-1]["price"]
                    if pivot["type"] == "high"
                    else pivot["price"] < pivots[-1]["price"]
                )
                if more_extreme:
                    pivots[-1] = pivot
            else:
                pivots.append(pivot)

        if len(pivots) < 2:
            return None
        first, last = pivots[-2], pivots[-1]
        bars = last["idx"] - first["idx"]
        if bars < min_bars:
            return None

        move = abs(last["price"] - first["price"])
        origin = first["price"]
        if origin <= 0:
            return None

        # ATR is calculated only from observations available at the pivot origin.
        origin_local = first["idx"]
        hist_start = max(1, origin_local - 13)
        hist = df.iloc[hist_start:origin_local + 1]
        if len(hist) >= 2:
            prev_close = pd.to_numeric(df["close"].iloc[hist_start-1:origin_local], errors="coerce").to_numpy(dtype=float)
            h = pd.to_numeric(hist["high"], errors="coerce").to_numpy(dtype=float)
            l = pd.to_numeric(hist["low"], errors="coerce").to_numpy(dtype=float)
            tr = np.maximum(h - l, np.maximum(np.abs(h - prev_close), np.abs(l - prev_close)))
            atr = float(np.nanmean(tr)) if len(tr) else 0.0
        else:
            atr = 0.0
        min_move = max(origin * min_move_pct, atr * min_atr_multiple)
        if move < min_move:
            return None

        direction = "bullish" if first["type"] == "low" and last["type"] == "high" else "bearish"
        return {
            "direction": direction,
            "start_idx": first["idx"],
            "end_idx": last["idx"],
            "start_type": first["type"],
            "end_type": last["type"],
            "start_price": first["price"],
            "end_price": last["price"],
            "bars": bars,
            "move_pct": move / origin,
            "atr_at_start": atr,
            "confirmation_idx": last["idx"] + right_bars,
        }

    @staticmethod
    def _is_fib_swing_fresh(
        df: pd.DataFrame,
        swing: Optional[dict],
        max_age_days: int = 90,
    ) -> bool:
        """
        Keep a confirmed Fib swing current for at most 90 calendar days.
        Prefer the explicit trading-date column, then a datetime-like index.
        If the input has no usable dates (e.g. synthetic unit-test frames),
        preserve the existing behavior rather than guessing from row counts.
        """
        if not swing or df is None or df.empty:
            return False
        try:
            confirmation_idx = int(swing["confirmation_idx"])
            if confirmation_idx < 0 or confirmation_idx >= len(df):
                return False
            if "date" in df.columns:
                dates = pd.to_datetime(df["date"], errors="coerce", utc=True)
                confirmed_at = dates.iloc[confirmation_idx]
                latest_at = dates.iloc[-1]
            else:
                dates = pd.to_datetime(pd.Index(df.index), errors="coerce", utc=True)
                confirmed_at = dates[confirmation_idx]
                latest_at = dates[-1]
            if pd.isna(confirmed_at) or pd.isna(latest_at):
                return False
            age_days = (latest_at.normalize() - confirmed_at.normalize()).days
            return 0 <= age_days <= max_age_days
        except (KeyError, TypeError, ValueError, IndexError, OverflowError):
            return False

    @staticmethod
    def _fib_trend_context(df: pd.DataFrame, swing_direction: str) -> dict:
        """
        Classify a Fib reaction as with-trend, counter-trend, or range/transition.
        This is descriptive context only; it never suppresses a valid local reaction.
        """
        if df is None or len(df) < 55 or swing_direction not in ("bullish", "bearish"):
            return {
                "background_trend": "insufficient_data",
                "signal_context": "趋势未确认",
            }
        close = pd.to_numeric(df["close"], errors="coerce")
        ma20 = close.rolling(20, min_periods=20).mean()
        ma50 = close.rolling(50, min_periods=50).mean()
        if close.isna().iloc[-1] or ma20.isna().iloc[-1] or ma50.isna().iloc[-1] or ma20.isna().iloc[-6]:
            return {
                "background_trend": "insufficient_data",
                "signal_context": "趋势未确认",
            }

        last_close = float(close.iloc[-1])
        last_ma20 = float(ma20.iloc[-1])
        last_ma50 = float(ma50.iloc[-1])
        ma20_rising = last_ma20 > float(ma20.iloc[-6])
        ma20_falling = last_ma20 < float(ma20.iloc[-6])

        if last_close > last_ma20 > last_ma50 and ma20_rising:
            background = "bullish"
        elif last_close < last_ma20 < last_ma50 and ma20_falling:
            background = "bearish"
        else:
            background = "range_or_transition"

        if background == "range_or_transition":
            context = "震荡/趋势转换"
        elif background == swing_direction:
            context = "顺势"
        else:
            context = "逆势"
        return {"background_trend": background, "signal_context": context}

    @staticmethod
    def _dedupe_fib_confirmations_by_candle(df: pd.DataFrame, fib_levels: list) -> list:
        """
        A single confirmation candle can span several Fib tolerance bands.
        Treat it as one reaction, assigned to the touched level nearest that
        candle's close; separate dates/episodes remain independent signals.
        """
        by_date = {}
        for fl in fib_levels:
            if fl.reacted and fl.signal_date:
                by_date.setdefault(str(fl.signal_date)[:10], []).append(fl)
        if "date" in df.columns:
            dates = pd.to_datetime(df["date"], errors="coerce").dt.strftime("%Y-%m-%d")
        else:
            dates = pd.to_datetime(pd.Index(df.index), errors="coerce").strftime("%Y-%m-%d")
        for date, group in by_date.items():
            positions = np.flatnonzero(np.asarray(dates == date))
            if not len(positions):
                continue
            close = pd.to_numeric(pd.Series([df.iloc[int(positions[-1])]["close"]]), errors="coerce").iloc[0]
            if not np.isfinite(close):
                continue
            winner = min(group, key=lambda item: abs(float(item.price) - float(close)))
            for fl in group:
                if fl is not winner:
                    fl.reacted = False
                    fl.reaction_signal = ""
                    fl.signal_date = None
        return fib_levels

    @staticmethod
    def _fib_touch_episodes(df: pd.DataFrame, price: float, anchor_confirmation_idx: int) -> list:
        """
        Return consecutive-row Fib touch episodes strictly after the confirmed
        swing anchor. Restricting the scan to this suffix is exactly equivalent
        to masking the full prefix, while avoiding rescanning rows before the
        anchor during every historical replay step.
        """
        scan_start = int(anchor_confirmation_idx) + 1
        if scan_start >= len(df):
            return []
        scan = df.iloc[scan_start:]
        near_mask = (
            (scan["low"] <= price * 1.01)
            & (scan["high"] >= price * 0.99)
        ).to_numpy()
        near_positions = np.flatnonzero(near_mask) + scan_start
        episodes = []
        for pos in near_positions:
            if not episodes or pos > episodes[-1][-1] + 1:
                episodes.append([int(pos)])
            else:
                episodes[-1].append(int(pos))
        return episodes

    @staticmethod
    def _fib_latest_episode_state(df, price, anchor_confirmation_idx, side, max_signal_age_bars=20):
        """Only the latest separated touch episode may authorize a current signal."""
        if side not in ("bullish", "bearish") or df is None or df.empty:
            return False, False, "", None
        episodes = FujimotoStrategy._fib_touch_episodes(df, price, anchor_confirmation_idx)
        if not episodes:
            return False, False, "", None
        episode = episodes[-1]
        latest = df.iloc[-1]
        latest_low = pd.to_numeric(pd.Series([latest["low"]]), errors="coerce").iloc[0]
        latest_high = pd.to_numeric(pd.Series([latest["high"]]), errors="coerce").iloc[0]
        tested = bool(
            np.isfinite(latest_low) and np.isfinite(latest_high)
            and latest_low <= price * 1.01 and latest_high >= price * 0.99
        )
        # A touch episode older than the current-signal window is historical only.
        if len(df) - 1 - episode[-1] >= max_signal_age_bars:
            return tested, False, "", None
        for idx in episode:
            if idx <= 0:
                continue
            candle, prev = df.iloc[idx], df.iloc[idx - 1]
            body = float(candle["close"]) - float(candle["open"])
            prev_body = float(prev["close"]) - float(prev["open"])
            if side == "bullish":
                if body > 0 and prev_body < 0 and candle["close"] > prev["open"] and candle["open"] < prev["close"]:
                    signal = "阳线反包确认"
                elif FujimotoStrategy._is_directional_volume_confirmation(df, idx, "bullish"):
                    signal = "放量止跌"
                else:
                    continue
            else:
                if body < 0 and prev_body > 0 and candle["close"] < prev["open"] and candle["open"] > prev["close"]:
                    signal = "阴线反包受阻"
                elif FujimotoStrategy._is_directional_volume_confirmation(df, idx, "bearish"):
                    signal = "放量受阻"
                else:
                    continue
            if len(df) - 1 - idx >= max_signal_age_bars:
                return tested, False, "", None
            raw_date = candle["date"] if "date" in df.columns else df.index[idx]
            if isinstance(raw_date, (int, float, np.integer, np.floating)):
                # Preserve the historical reaction fact for synthetic frames,
                # but leave its date absent so it cannot qualify as a live buy point.
                return tested, True, signal, None
            parsed = pd.to_datetime(raw_date, errors="coerce")
            if pd.isna(parsed):
                return tested, False, "", None
            return tested, True, signal, parsed.strftime("%Y-%m-%d")
        return tested, False, "", None

    def _calc_fibonacci(self, df: pd.DataFrame, lookback: int = 60, _swing: Optional[dict] = None) -> tuple:
        """
        计算斐波那契回撤与扩展位
        返回: (fib_levels列表, swing_high, swing_low)
        """
        recent = df.tail(lookback) if len(df) >= lookback else df
        window_high = float(recent["high"].max())
        window_low = float(recent["low"].min())
        swing = _swing if _swing is not None else self._detect_valid_fib_swing(df, lookback=max(lookback, 120))
        if (not swing or swing["direction"] != "bullish"
                or not self._is_fib_swing_fresh(df, swing)):
            return [], window_high, window_low, []
        swing_low = float(swing["start_price"])
        swing_high = float(swing["end_price"])
        anchor_confirmation_idx = int(swing["confirmation_idx"])
        diff = swing_high - swing_low

        if diff <= 0:
            return [], swing_high, swing_low, []

        levels_config = [
            (0.786, "极深回调"),
            (0.618, "黄金回调"),
            (0.500, "中等回调"),
            (0.382, "浅回调"),
        ]
        extensions = [1.272, 1.618]

        fib_levels = []
        for level, label in levels_config:
            price = swing_high - diff * level
            tested, reacted, reaction_signal, signal_date = self._fib_latest_episode_state(
                df, price, anchor_confirmation_idx, "bullish"
            )
            fib_levels.append(FibLevel(
                level=level, price=price, tested=tested,
                reacted=reacted, reaction_signal=reaction_signal,
                signal_date=signal_date
            ))

        fib_levels = self._dedupe_fib_confirmations_by_candle(df, fib_levels)

        # 扩展位作为目标
        target_prices = [swing_high + diff * (ext - 1) for ext in extensions]

        return fib_levels, swing_high, swing_low, target_prices

    def _calc_fibonacci_bearish(self, df: pd.DataFrame, lookback: int = 60, _swing: Optional[dict] = None) -> tuple:
        """
        下跌侧斐波那契反弹受阻参考信号。
        与上涨侧 _calc_fibonacci 使用相同的回看窗口、Fib 比例、1%触及区间、
        连续触及 episode 去重、首次确认、1.2 倍量能阈值和真实交易日期规则。
        独立返回，不参与现有三层决策，避免改变任何既有买卖门槛。
        返回: (fib_levels列表, swing_high, swing_low, target_prices)
        """
        recent = df.tail(lookback) if len(df) >= lookback else df
        window_high = float(recent["high"].max())
        window_low = float(recent["low"].min())
        swing = _swing if _swing is not None else self._detect_valid_fib_swing(df, lookback=max(lookback, 120))
        if (not swing or swing["direction"] != "bearish"
                or not self._is_fib_swing_fresh(df, swing)):
            return [], window_high, window_low, []
        swing_high = float(swing["start_price"])
        swing_low = float(swing["end_price"])
        anchor_confirmation_idx = int(swing["confirmation_idx"])
        diff = swing_high - swing_low

        if diff <= 0:
            return [], swing_high, swing_low, []

        levels_config = [
            (0.786, "深度反弹"),
            (0.618, "黄金反弹"),
            (0.500, "中等反弹"),
            (0.382, "浅反弹"),
        ]
        fib_levels = []
        for level, label in levels_config:
            price = swing_low + diff * level
            tested, reacted, reaction_signal, signal_date = self._fib_latest_episode_state(
                df, price, anchor_confirmation_idx, "bearish"
            )
            fib_levels.append(FibLevel(
                level=level, price=price, tested=tested,
                reacted=reacted, reaction_signal=reaction_signal,
                signal_date=signal_date
            ))

        fib_levels = self._dedupe_fib_confirmations_by_candle(df, fib_levels)

        # 下跌侧反弹阻力确认仅作参考；不改变原有目标价和交易决策。
        target_prices = [swing_low - diff * (ext - 1) for ext in (1.272, 1.618)]
        return fib_levels, swing_high, swing_low, target_prices

    @staticmethod
    def _annotate_fibonacci_current_validity(
        df: pd.DataFrame,
        events: list,
        current_swing: Optional[dict],
        max_age_trading_days: int = 20,
    ) -> list:
        """Mark current-usable events without removing or changing historical events."""
        if df is None or df.empty or not events:
            return events

        if "date" in df.columns:
            date_values = pd.to_datetime(df["date"], errors="coerce").dt.strftime("%Y-%m-%d")
        else:
            date_values = pd.Series(
                pd.to_datetime(pd.Index(df.index), errors="coerce").strftime("%Y-%m-%d")
            )
        date_positions = {
            str(value)[:10]: position
            for position, value in enumerate(date_values)
            if pd.notna(value)
        }
        latest_position = len(df) - 1

        current_wave_key = None
        if current_swing and FujimotoStrategy._is_fib_swing_fresh(df, current_swing):
            def _date_at(position):
                if position < 0 or position >= len(df):
                    return None
                raw = (
                    df.iloc[position]["date"] if "date" in df.columns
                    else df.index[position]
                )
                parsed_date = pd.to_datetime(raw, errors="coerce")
                return parsed_date.strftime("%Y-%m-%d") if not pd.isna(parsed_date) else None

            current_wave_key = (
                current_swing.get("direction"),
                _date_at(int(current_swing["start_idx"])),
                _date_at(int(current_swing["end_idx"])),
            )

        for event in events:
            event_position = date_positions.get(str(event.get("signal_date") or "")[:10])
            age_bars = (
                latest_position - event_position
                if event_position is not None and event_position <= latest_position
                else None
            )
            event_wave_key = (
                event.get("swing_direction"),
                event.get("swing_start_date"),
                event.get("swing_end_date"),
            )
            same_current_wave = bool(
                current_wave_key
                and all(event_wave_key)
                and event_wave_key == current_wave_key
            )
            event["signal_age_trading_days"] = age_bars
            event["is_recent_20d"] = bool(
                age_bars is not None and 0 <= age_bars < max_age_trading_days
            )
            event["is_current_wave"] = same_current_wave
            event["is_current_valid"] = bool(
                event["is_recent_20d"] and same_current_wave
            )
        return events

    def _build_fibonacci_signal_history(self, df: pd.DataFrame, lookback: int = 60) -> list:
        """
        从完整 K 线序列逐日重放已确认波段 Fib 算法，重建独立确认事件。
        每个交易日只使用当日及以前的数据；Pivot 必须经过右侧 K 线确认，
        因此历史回放不会提前使用未来才可确认的高低点。
        """
        events = []
        if df is None or len(df) < 2:
            return events

        _profile_enabled = (os.getenv("API_PERF_LOGGING") or "").strip().lower() in ("1", "true", "yes", "on")
        _profile = {
            "iterations": 0, "prefix_ms": 0.0, "date_parse_ms": 0.0,
            "swing_ms": 0.0, "trend_context_ms": 0.0,
            "bullish_ms": 0.0, "bearish_ms": 0.0,
        }
        _profile_total_started = time.perf_counter() if _profile_enabled else None

        for end in range(1, len(df)):
            _profile_stage_started = time.perf_counter() if _profile_enabled else None
            prefix = df.iloc[:end + 1]
            if _profile_enabled:
                _profile["prefix_ms"] += (time.perf_counter() - _profile_stage_started) * 1000
                _profile["iterations"] += 1
                _profile_stage_started = time.perf_counter()
            raw_date = (
                prefix.iloc[-1]["date"] if "date" in prefix.columns
                else prefix.index[-1]
            )
            if isinstance(raw_date, (int, float, np.integer, np.floating)):
                continue
            parsed = pd.to_datetime(raw_date, errors="coerce")
            if pd.isna(parsed):
                continue
            event_date = parsed.strftime("%Y-%m-%d")
            if _profile_enabled:
                _profile["date_parse_ms"] += (time.perf_counter() - _profile_stage_started) * 1000

            # 使用同一套已确认 Pivot 算法逐日重算锚点和信号；只收录当日首次确认。
            _profile_stage_started = time.perf_counter() if _profile_enabled else None
            swing = self._detect_valid_fib_swing(prefix, lookback=max(lookback, 120))
            if _profile_enabled:
                _profile["swing_ms"] += (time.perf_counter() - _profile_stage_started) * 1000
                _profile_stage_started = time.perf_counter()
            swing_context = self._fib_trend_context(prefix, swing["direction"]) if swing else {}
            if _profile_enabled:
                _profile["trend_context_ms"] += (time.perf_counter() - _profile_stage_started) * 1000
                _profile_stage_started = time.perf_counter()
            try:
                bullish, _, _, _ = self._calc_fibonacci(prefix, lookback=lookback, _swing=swing or {})
            except TypeError as exc:
                if "_swing" not in str(exc):
                    raise
                bullish, _, _, _ = self._calc_fibonacci(prefix, lookback=lookback)
            if _profile_enabled:
                _profile["bullish_ms"] += (time.perf_counter() - _profile_stage_started) * 1000
                _profile_stage_started = time.perf_counter()
            try:
                bearish, _, _, _ = self._calc_fibonacci_bearish(prefix, lookback=lookback, _swing=swing or {})
            except TypeError as exc:
                if "_swing" not in str(exc):
                    raise
                bearish, _, _, _ = self._calc_fibonacci_bearish(prefix, lookback=lookback)
            if _profile_enabled:
                _profile["bearish_ms"] += (time.perf_counter() - _profile_stage_started) * 1000
            for side, levels in (("bullish", bullish), ("bearish", bearish)):
                for fl in levels:
                    if not fl.reacted or not fl.reaction_signal:
                        continue
                    if str(fl.signal_date or "")[:10] != event_date:
                        continue
                    event = {
                        "side": side,
                        "level": float(fl.level),
                        "price": round(float(fl.price), 4),
                        "signal": fl.reaction_signal,
                        "signal_date": event_date,
                    }
                    if swing and swing["direction"] == side:
                        event.update(swing_context)
                        start_idx = int(swing["start_idx"])
                        end_idx = int(swing["end_idx"])
                        confirm_idx = int(swing["confirmation_idx"])
                        def _date_at(position):
                            raw = (
                                prefix.iloc[position]["date"] if "date" in prefix.columns
                                else prefix.index[position]
                            )
                            parsed_date = pd.to_datetime(raw, errors="coerce")
                            return parsed_date.strftime("%Y-%m-%d") if not pd.isna(parsed_date) else None
                        event.update({
                            "swing_direction": swing["direction"],
                            "swing_start_date": _date_at(start_idx),
                            "swing_end_date": _date_at(end_idx),
                            "swing_confirmation_date": _date_at(confirm_idx) if confirm_idx < len(prefix) else None,
                            "swing_start_price": round(float(swing["start_price"]), 4),
                            "swing_end_price": round(float(swing["end_price"]), 4),
                        })
                    events.append(event)

        # 同一方向、Fib 位、交易日、信号类型只保留一条。
        unique = {}
        for event in events:
            key = (event["side"], event["level"], event["signal_date"], event["signal"])
            unique[key] = event
        result = list(unique.values())

        # 5 日表现只使用信号日之后第 5 根交易 K 线；未走满 5 根时不计入分母。
        date_values = (
            pd.to_datetime(df["date"], errors="coerce").dt.strftime("%Y-%m-%d")
            if "date" in df.columns
            else pd.Series(pd.to_datetime(pd.Index(df.index), errors="coerce").strftime("%Y-%m-%d"))
        )
        date_positions = {}
        for position, date_value in enumerate(date_values):
            if pd.notna(date_value):
                date_positions[str(date_value)[:10]] = position
        closes = pd.to_numeric(df["close"], errors="coerce").to_numpy(dtype=float)
        bucket_stats = {}
        for event in result:
            position = date_positions.get(event["signal_date"])
            future_position = position + 5 if position is not None else len(closes)
            if (position is None or future_position >= len(closes)
                    or not np.isfinite(closes[position])
                    or not np.isfinite(closes[future_position])
                    or closes[position] <= 0):
                event.update({
                    "forward_5d_status": "pending",
                    "forward_5d_return_pct": None,
                    "forward_5d_win": None,
                })
                continue
            forward_return = (closes[future_position] / closes[position] - 1.0) * 100.0
            won = forward_return > 0 if event["side"] == "bullish" else forward_return < 0
            event.update({
                "forward_5d_status": "matured",
                "forward_5d_return_pct": round(float(forward_return), 4),
                "forward_5d_win": bool(won),
            })
            bucket = (event["side"], round(float(event["level"]), 3), event["signal"])
            stats = bucket_stats.setdefault(bucket, {"wins": 0, "samples": 0})
            stats["wins"] += int(won)
            stats["samples"] += 1

        for event in result:
            stats = bucket_stats.get((event["side"], round(float(event["level"]), 3), event["signal"]))
            samples = int(stats["samples"]) if stats else 0
            event["forward_5d_sample_size"] = samples
            event["forward_5d_win_rate"] = (
                round(stats["wins"] / samples, 4) if samples else None
            )

        # 只为近期模块标记当前可用性；历史事件和5日表现样本均完整保留。
        current_swing = self._detect_valid_fib_swing(df, lookback=max(lookback, 120))
        self._annotate_fibonacci_current_validity(df, result, current_swing)

        if _profile_enabled:
            _postprocess_ms = (time.perf_counter() - _profile_total_started) * 1000 - sum(
                _profile[key] for key in (
                    "prefix_ms", "date_parse_ms", "swing_ms", "trend_context_ms",
                    "bullish_ms", "bearish_ms",
                )
            )
            print(
                "strategy_stage stage=fibonacci_history_breakdown outcome=ok "
                f"bars={len(df)} iterations={_profile['iterations']} "
                f"prefix_ms={_profile['prefix_ms']:.2f} "
                f"date_parse_ms={_profile['date_parse_ms']:.2f} "
                f"swing_ms={_profile['swing_ms']:.2f} "
                f"trend_context_ms={_profile['trend_context_ms']:.2f} "
                f"bullish_ms={_profile['bullish_ms']:.2f} "
                f"bearish_ms={_profile['bearish_ms']:.2f} "
                f"postprocess_ms={max(0.0, _postprocess_ms):.2f}",
                flush=True,
            )
        return sorted(
            result,
            key=lambda item: (item["signal_date"], item["side"], item["level"]),
            reverse=True,
        )

    def _find_fib_buy_point(self, fib_levels: list, close: float) -> Optional[FibLevel]:
        """Select the newest current confirmation, then the nearest tested level."""
        confirmed = [fl for fl in fib_levels if fl.tested and fl.reacted and fl.signal_date]
        if confirmed:
            return max(confirmed, key=lambda fl: (str(fl.signal_date), -abs(float(fl.price) - float(close))))
        tested = [fl for fl in fib_levels if fl.tested]
        return min(tested, key=lambda fl: abs(float(fl.price) - float(close))) if tested else None

    # ================================================================
    #  仓位建议：藤本茂阶梯（不参与三层门槛）
    # ================================================================

    def _fujimoto_action(self, price_change: float, current_position: float = 0) -> tuple:
        """
        根据涨跌幅返回藤本茂操作建议
        返回: (操作描述, 仓位变动)
        """
        if price_change < 0:
            # 下跌阶梯：从最深的阈值开始匹配，确保分层正确
            for threshold, action_pct, desc in reversed(self.BUY_LADDER):
                if price_change <= threshold:
                    if action_pct == 0:
                        return desc, 0
                    else:
                        return desc, action_pct
            return "跌幅不足5%，继续持有", 0

        else:
            # 上涨阶梯：从最深的阈值开始匹配
            for threshold, action_pct, desc in reversed(self.SELL_LADDER):
                if price_change >= threshold:
                    if action_pct == 0:
                        return desc, 0
                    else:
                        return desc, -action_pct  # 负数表示卖出
            return "涨幅不足5%，继续持有", 0

    # ================================================================
    #  三层融合
    # ================================================================

    def analyze(self, df: pd.DataFrame, current_position_pct: float = 0,
                _no_copy: bool = False, _lite: bool = False,
                include_fib_history: bool = True) -> StrategyResult:
        """
        完整三层分析

        Args:
            df: OHLCV 数据 (columns: open, high, low, close, volume)
            current_position_pct: 当前持仓比例
            _no_copy: 回测热路径可 True（只读、调用方保证不共享可变状态）
            _lite: 回测加速：跳过周/月量能重采样与价格三角（最耗时，对阶梯成交影响很小）
            include_fib_history: 是否构建逐日斐波那契历史事件；看板只需当前信号时应关闭
        Returns:
            StrategyResult
        """
        if not _no_copy:
            df = df.copy()
        MIN_BARS = 10
        if len(df) < MIN_BARS:
            return StrategyResult(
                trend=TrendType.RANGE, trend_label="区间震荡", signal=SignalType.WAIT,
                action="数据不足（至少需要10根K线）",
                position_pct=0, entry_price=None, stop_loss=None,
                target_prices=[], fib_levels=[], indicators=[],
                layers_consistent={},
                risk_warning="数据量不足，无法分析"
            )

        # 数据有限标记：沙箱环境常只有十余根K线，仍可做短期分析
        data_limited = len(df) < 30

        close = df['close'].iloc[-1]

        # === 系统层 ===
        # 根据可用数据量自适应选择均线周期
        short_periods = [p for p in self.MA_PERIODS if p <= 50 and len(df) >= p]
        long_periods = [p for p in self.MA_PERIODS if p >= 100 and len(df) >= p]
        mas = self._calc_ma(df, short_periods + long_periods)
        vwma = self._calc_vwma(df, period=20)
        atr_res = self._calc_atr(df)
        atr_pct = None
        if atr_res and atr_res.value and close:
            atr_pct = float(atr_res.value) / float(close) * 100.0
        trend, trend_detail = self._judge_trend(
            mas, vwma, close, short_periods, long_periods, atr_pct=atr_pct
        )
        trend_label = classify_trend_label(trend, trend_detail, mas, close)

        rsi_res = self._calc_rsi(df)
        macd_res = self._calc_macd(df)
        vol_res = self._calc_volume_signal(df)
        indicators = [rsi_res, macd_res, atr_res, vol_res]

        # === 工具层 ===
        fib_result = _strategy_perf_call("fibonacci_bullish", self._calc_fibonacci, df)
        fib_bearish_levels, _, _, _ = _strategy_perf_call("fibonacci_bearish", self._calc_fibonacci_bearish, df)
        if len(fib_result) == 4:
            fib_levels, swing_high, swing_low, target_prices = fib_result
        else:
            fib_levels, swing_high, swing_low, target_prices = [], close, close, []

        fib_buy = self._find_fib_buy_point(fib_levels, close)

        # === 藤本茂阶梯（仅仓位建议，不参与三层门槛）===
        price_change = 0
        if self.entry_price and self.entry_price > 0:
            price_change = (close - self.entry_price) / self.entry_price
        fujimoto_desc, position_delta = self._fujimoto_action(price_change, current_position_pct)

        # === 时机层：九转确认 + 量价叠加 ===
        nt = None
        if calc_nine_turn is not None:
            try:
                nt = _strategy_perf_call("nine_turn", calc_nine_turn, df, unit="天")
            except Exception:
                nt = None

        nine_buy = bool(nt and nt.direction == "down" and (nt.is_complete or nt.is_completing))
        nine_sell = bool(nt and nt.direction == "up" and (nt.is_complete or nt.is_completing))

        # 量价背离形态
        vp_div = {"divergence": "none", "label": "未检测", "detail": "", "patterns": []}
        if detect_volume_price_divergence is not None:
            try:
                vp_div = _strategy_perf_call("volume_price_divergence", detect_volume_price_divergence, df)
            except Exception:
                pass

        vol_bull = vol_res.signal == "看多"
        vol_bear = vol_res.signal == "看空"
        # 量价支持：背离同向优先；否则至少不是反向放量
        if volume_supports_side is not None:
            vol_ok_buy = volume_supports_side(vp_div, "buy") and not vol_bear
            vol_ok_sell = volume_supports_side(vp_div, "sell") and not vol_bull
        else:
            vol_ok_buy = not vol_bear
            vol_ok_sell = not vol_bull

        # 成交量收敛三角形（周线为主，辅助时机，不单独定方向）
        conv_info = {"converging": False, "status": "未检测", "tape": "", "summary": ""}
        if (not _lite) and compute_volume_convergence is not None:
            try:
                vc = _strategy_perf_call("volume_convergence", compute_volume_convergence, df)
                w = vc.get("weekly") or {}
                tape = vc.get("weekly_tape") or {}
                display_score = _volume_convergence_display(w)
                conv_info = {
                    "converging": bool(w.get("converging")),
                    "status": w.get("status") or "—",
                    "tape": tape.get("label") or "",
                    "summary": display_score["summary"],
                    "score": display_score["score"],
                    "alignment": (vc.get("weekly_alignment") or {}).get("label", "数据不足"),
                    "breakout": (vc.get("weekly_alignment") or {}).get("breakout_state", "尚未突破"),
                }
            except Exception:
                pass

        # 价格收敛三角形（高点渐低 + 低点渐高）
        price_tri = {"forming": False, "status": "未检测", "label": "—", "breakout": "none"}
        if (not _lite) and detect_price_triangle is not None:
            try:
                price_tri = _strategy_perf_call("price_triangle", detect_price_triangle, df)
            except Exception:
                pass

        # 独立支撑区域识别：只提供结构背景，不参与策略门槛或交易信号。
        support_zone_info = None
        if (not _lite) and detect_support_zone is not None:
            try:
                support_zone_info = _strategy_perf_call("support_zone", detect_support_zone, df)
            except Exception:
                support_zone_info = None

        # —— 斐波那契纳入时机层（中等权重）——
        # 纯触及权重低；「放量止跌 / 阳线反包」在关键位是较强时机，可作独立买侧路径
        # 九转仍是主路径；Fib 放量止跌为次主路径；两者叠加时置信最高
        fib_react_buy = bool(fib_buy is not None and fib_buy.reacted)
        fib_vol_stop = bool(
            fib_react_buy
            and fib_buy.reaction_signal in ("放量止跌", "阳线反包确认")
        )
        fib_txt = "无斐波那契买点"
        if fib_buy is not None:
            lv = f"0.{int(fib_buy.level * 1000)}"
            if fib_vol_stop:
                fib_txt = f"Fib{lv}{fib_buy.reaction_signal}"
            elif fib_react_buy:
                fib_txt = f"Fib{lv}有反应({fib_buy.reaction_signal or '确认'})"
            elif fib_buy.tested:
                fib_txt = f"Fib{lv}已触及未确认"
            else:
                fib_txt = f"Fib{lv}附近"

        # 收敛辅助（不单独定方向）
        conv_boost_buy = (conv_info["converging"] or price_tri.get("forming")) and nine_buy
        conv_boost_sell = (conv_info["converging"] or price_tri.get("forming")) and nine_sell

        # 买侧路径：
        # A 九转主路径：九转到位 + 量价支持
        # B Fib 次主路径：关键位放量止跌/反包 + 量价支持（可无九转）
        nine_path_buy = nine_buy and vol_ok_buy
        fib_path_buy = fib_vol_stop and vol_ok_buy
        timing_buy = nine_path_buy or fib_path_buy
        timing_sell = nine_sell and vol_ok_sell
        # 价格三角突破强化（需九转同向）
        if price_tri.get("breakout") == "up" and nine_buy and vol_ok_buy:
            timing_buy = True
            nine_path_buy = True
        if price_tri.get("breakout") == "down" and nine_sell and vol_ok_sell:
            timing_sell = True
        timing_pass = timing_buy or timing_sell
        # 仅 Fib 路径、无九转 → 仓位略折（见后）
        fib_led_only = bool(fib_path_buy and not nine_path_buy)

        if nt and nt.count > 0:
            nine_txt = f"{'下跌' if nt.direction=='down' else '上涨' if nt.direction=='up' else ''}九转{nt.count}（{nt.status}）"
        else:
            nine_txt = "无有效九转计数"
        vol_txt = vol_res.detail or vol_res.signal
        div_txt = vp_div.get("label") or "量价—"
        conv_txt = f"周线量能{conv_info['status']}" + (f"·{conv_info['tape']}" if conv_info.get("tape") else "")
        pt_txt = price_tri.get("label") or "价格三角—"
        if price_tri.get("forming"):
            pt_txt += f"（{price_tri.get('status')}）"
        if price_tri.get("breakout") in ("up", "down"):
            pt_txt += f"·已偏{'上' if price_tri['breakout']=='up' else '下'}破"
        if timing_buy:
            path_note = ""
            if nine_path_buy and fib_vol_stop:
                path_note = "（九转+Fib放量止跌·高置信）"
            elif fib_led_only:
                path_note = "（Fib放量止跌路径·中等权重）"
            elif conv_boost_buy:
                path_note = "（收敛辅助）"
            timing_status = (
                f"买侧确认：{nine_txt} + {vol_txt}；{div_txt}；{fib_txt}；{conv_txt}；{pt_txt}{path_note}"
            )
        elif timing_sell:
            extra = "（收敛辅助）" if conv_boost_sell else ""
            timing_status = f"卖侧确认：{nine_txt} + {vol_txt}；{div_txt}；{fib_txt}；{conv_txt}；{pt_txt}{extra}"
        else:
            parts = []
            if not (nine_buy or nine_sell or fib_vol_stop):
                parts.append(f"九转未到位（{nine_txt}）")
                if fib_buy and fib_buy.tested and not fib_react_buy:
                    parts.append(f"{fib_txt}（触及未放量确认，权重不足）")
            if nine_buy and not vol_ok_buy:
                parts.append(f"量价不支持买（{vol_txt} / {div_txt}）")
            if nine_sell and not vol_ok_sell:
                parts.append(f"量价不支持卖（{vol_txt} / {div_txt}）")
            if fib_vol_stop and not vol_ok_buy:
                parts.append(f"Fib已放量止跌但量价结构仍不支持（{div_txt}）")
            if conv_info["converging"]:
                parts.append(f"{conv_txt}（量能收束，需突破确认）")
            if price_tri.get("forming"):
                parts.append(f"{pt_txt}（整理压缩，方向看收盘突破）")
            if not parts:
                parts.append(f"{nine_txt}；{vol_txt}；{div_txt}；{fib_txt}；{conv_txt}；{pt_txt}")
            timing_status = "；".join(parts)

        # === 三层一致性检验 ===
        # 系统层：均线趋势为主 + 指标加权（非四票等权）
        sys_bull, sys_bear, sys_wdetail = self._system_pass(trend, trend_detail, indicators)
        if trend_label == "多头回调":
            sys_bull = False
            sys_wdetail += "；短期均线转弱且收盘低于MA10，多头系统层暂不通过"

        # 工具层：斐波那契反应确认
        tool_confirmed = fib_buy is not None and fib_buy.reacted
        tool_tested = fib_buy is not None and fib_buy.tested

        # 震荡市：趋势不稳，时机层权重上调（九转/量价主导，趋势降权）
        is_range = trend == TrendType.RANGE
        # 工具层在震荡中可略放宽：已测试触及也算结构参考
        tool_ok_range = tool_confirmed or tool_tested

        # 系统层状态：区分「仅均线多头」与「系统层通过」
        if sys_bull or sys_bear:
            sys_status = f"趋势={trend.value}，{trend_detail}；{sys_wdetail}"
        elif trend_label == "多头回调":
            sys_status = (
                f"趋势识别=多头回调；{trend_detail}；短期均线转弱且收盘低于MA10，系统层暂不通过；{sys_wdetail}"
                "。中期多头结构尚未等同于当前买入条件。"
            )
        elif trend == TrendType.BULL:
            sys_status = (
                f"均线已偏多（{trend_detail}），但加权指标未达阈值，系统层未通过；{sys_wdetail}"
                "。看板「趋势过滤」只反映均线方向，不等于系统层打勾。"
            )
        elif trend == TrendType.BEAR:
            sys_status = (
                f"均线已偏空（{trend_detail}），但加权指标未达阈值，系统层未通过；{sys_wdetail}"
                "。看板「趋势过滤」只反映均线方向，不等于系统层打勾。"
            )
        else:
            sys_status = (
                f"趋势={trend.value}，{trend_detail}；{sys_wdetail}"
                + ("；震荡市中趋势降权，以时机层为主" if is_range else "")
            )

        layers = {
            "系统层（趋势+指标）": {
                "通过": sys_bull or sys_bear,
                "状态": sys_status
            },
            "工具层（斐波那契反应）": {
                "通过": tool_confirmed if not is_range else tool_ok_range,
                "状态": f"买点确认={tool_confirmed}，" +
                        (f"0.{int(fib_buy.level*1000)}有反应({fib_buy.reaction_signal})"
                         if fib_buy else "无有效斐波那契买点") +
                        ("（已测试但未确认反应）" if tool_tested and not tool_confirmed else "") +
                        ("；震荡市结构放宽为「触及可参考」" if is_range and tool_tested and not tool_confirmed else "")
            },
            "时机层（九转+量价+Fib）": {
                "通过": timing_pass,
                "买侧通过": timing_buy,
                "卖侧通过": timing_sell,
                "状态": timing_status + ("；震荡市权重优先" if is_range and timing_pass else "")
            },
        }

        # === 综合信号决策 ===
        all_pass = sys_bull and tool_confirmed and timing_buy
        # 震荡路径：时机买侧 + 结构参考（确认或已测试），不要求系统层多头
        range_timing_buy = is_range and timing_buy and tool_ok_range
        range_timing_sell = is_range and timing_sell
        # 藤本茂减仓：有持仓且阶梯触发时仍可提示卖出（仓位管理，非三层门槛）
        sell_trigger = position_delta < 0 and current_position_pct > 0
        range_mode = False  # 标记是否震荡时机主导（仓位打折）

        if all_pass:
            signal = SignalType.BUY if current_position_pct == 0 else SignalType.ADD
            ladder_note = f"；仓位参考：{fujimoto_desc}" if position_delta > 0 else ""
            action = f"三层一致 → {'初始建仓' if current_position_pct == 0 else '加仓'}（九转+量价确认）{ladder_note}"
        elif range_timing_buy:
            range_mode = True
            signal = SignalType.BUY if current_position_pct == 0 else SignalType.ADD
            action = (
                "震荡市·时机主导 → "
                + ("轻仓试探" if current_position_pct == 0 else "轻仓加仓")
                + "（九转+量价优先，趋势未稳，仓位折减）"
            )
        elif range_timing_sell and current_position_pct > 0:
            signal = SignalType.SELL
            action = "震荡市·时机卖侧确认，建议减仓/兑现"
        elif timing_sell and (sys_bear or tool_confirmed):
            signal = SignalType.SELL if current_position_pct > 0 else SignalType.WAIT
            action = "时机层卖侧确认" + ("，建议减仓" if current_position_pct > 0 else "，空仓观望")
        elif sell_trigger:
            signal = SignalType.SELL
            action = f"持仓阶梯减仓参考：{fujimoto_desc}"
        elif sys_bull and tool_confirmed and not timing_buy:
            signal = SignalType.HOLD if current_position_pct > 0 else SignalType.WAIT
            action = "趋势+结构到位，等待九转与量价确认"
        elif sys_bear:
            signal = SignalType.SELL if current_position_pct > 0 else SignalType.WAIT
            action = "空头趋势，" + ("减仓避险" if current_position_pct > 0 else "观望")
        elif is_range:
            signal = SignalType.WAIT
            action = "震荡市：趋势不稳，等待时机层（九转+量价）到位"
        else:
            signal = SignalType.WAIT
            action = "三层未完全一致，观望等待"

        # 最终执行前统一应用 ATR 风险约束；不改趋势/三层/九转/Fib 原始识别。
        signal, action, atr_position_multiplier, atr_overlay_reason = _apply_atr_risk_overlay(
            signal, action, atr_pct, current_position_pct
        )

        # === 仓位与风控 ===
        position_pct = 0
        stop_loss = None
        entry_price = None
        risk_warning = ""

        if signal in (SignalType.BUY, SignalType.ADD, SignalType.LIGHT_BUY):
            # ATR 动态仓位
            atr_val = atr_res.value if atr_res.value > 0 else close * 0.03
            risk_amount = self.total_capital * self.risk_per_trade
            position_pct = min(
                (risk_amount / (atr_val * 1.5)) / self.total_capital,
                self.max_position - current_position_pct
            )
            position_pct = max(position_pct, 0)
            # 若藤本茂给出加仓比例则取较小者；无建仓价/未触发阶梯时保留 ATR 仓位
            if position_delta > 0:
                position_pct = min(position_pct, position_delta)
            # 震荡市时机主导：趋势不稳，仓位折减约一半
            if range_mode:
                position_pct = position_pct * 0.5
                risk_warning = (risk_warning + "；" if risk_warning else "") + "震荡市轻仓（时机主导，仓位×0.5）"
            # 仅 Fib 放量止跌、无九转：中等权重，仓位约 70%
            elif fib_led_only:
                position_pct = position_pct * 0.7
                risk_warning = (risk_warning + "；" if risk_warning else "") + "Fib放量止跌路径（无九转，仓位×0.7）"
            if atr_position_multiplier < 1.0:
                position_pct *= atr_position_multiplier

            entry_price = close
            stop_loss = close - 1.5 * atr_val


        elif signal == SignalType.SELL:
            position_pct = position_delta  # 负数，表示应卖出比例
            if current_position_pct > 0:
                risk_warning = f"当前持仓{current_position_pct*100:.0f}%，建议卖出{abs(position_delta)*100:.0f}%"

        elif signal == SignalType.HOLD:
            position_pct = 0
            risk_warning = "持有不动，让利润奔跑"

        else:  # WAIT
            position_pct = 0
            risk_warning = "观望为主，保留现金等待三层一致信号"

        if atr_overlay_reason == "high":
            risk_warning = (risk_warning + "；" if risk_warning else "") + "ATR偏高，轻仓试错（风险预算仓位×0.5）"
        elif atr_overlay_reason == "extreme":
            risk_warning = (risk_warning + "；" if risk_warning else "") + "ATR极高，暂停新开仓"
        elif atr_overlay_reason == "add_blocked":
            risk_warning = (risk_warning + "；" if risk_warning else "") + "ATR偏高，暂停加仓；不因波动单项自动减仓"

        # 数据有限提示（沙箱常只有十余根K线）
        if data_limited:
            note = f"⚠ 数据有限（仅{len(df)}根K线），指标偏短期，结论仅供参考"
            risk_warning = (risk_warning + "；" + note) if risk_warning else note

        # 图表数据：保留有效波段锚点，并附加顺势/逆势背景，不参与交易门槛。
        fib_swing = _strategy_perf_call("fibonacci_swing_detection", self._detect_valid_fib_swing, df)
        if fib_swing and self._is_fib_swing_fresh(df, fib_swing):
            fib_swing.update(self._fib_trend_context(df, fib_swing["direction"]))
        else:
            fib_swing = None
        chart_data = {
            "swing_high": swing_high,
            "swing_low": swing_low,
            "fib_levels": fib_levels,
            "fib_bearish_levels": fib_bearish_levels,
            "fib_signal_history": (
                _strategy_perf_call("fibonacci_signal_history", self._build_fibonacci_signal_history, df)
                if include_fib_history and not _lite else []
            ),
            "fib_swing": fib_swing,
            "target_prices": target_prices,
            "mas": {p: v for p, v in mas.items() if v is not None},
            "vwma": vwma,
            "volume_price_divergence": vp_div,
            "volume_convergence_timing": conv_info,
            "price_triangle": price_tri,
            "support_zone": support_zone_info,
        }

        return StrategyResult(
            trend=trend,
            trend_label=trend_label,
            signal=signal,
            action=action,
            position_pct=position_pct,
            entry_price=entry_price,
            stop_loss=stop_loss,
            target_prices=target_prices,
            fib_levels=fib_levels,
            indicators=indicators,
            layers_consistent=layers,
            risk_warning=risk_warning,
            chart_data=chart_data
        )


# ================================================================
#  示例数据生成器（用于测试和演示）
# ================================================================

def generate_sample_data(days: int = 300, seed: int = 42) -> pd.DataFrame:
    """生成模拟K线数据"""
    np.random.seed(seed)
    dates = pd.bdate_range(start='2024-01-01', periods=days)

    # 模拟一段先跌后涨的行情
    base = 100
    trend = np.concatenate([
        np.linspace(0, -0.15, days // 3),    # 先跌15%
        np.linspace(-0.15, 0.05, days // 3), # 反弹
        np.linspace(0.05, 0.25, days - 2 * days // 3)  # 上涨25%
    ])
    noise = np.random.normal(0, 0.015, days)
    returns = np.diff(trend, prepend=0) + noise * 0.5

    prices = base * np.cumprod(1 + returns)

    df = pd.DataFrame({
        'date': dates,
        'open': prices * (1 + np.random.uniform(-0.005, 0.005, days)),
        'high': prices * (1 + np.abs(np.random.normal(0, 0.008, days))),
        'low': prices * (1 - np.abs(np.random.normal(0, 0.008, days))),
        'close': prices,
        'volume': np.random.randint(500000, 2000000, days).astype(float)
    })
    return df


if __name__ == "__main__":
    # 快速测试
    df = generate_sample_data(300)
    print(f"数据: {len(df)}根K线, 最新收盘={df['close'].iloc[-1]:.2f}")

    strategy = FujimotoStrategy(total_capital=100000, entry_price=df['close'].iloc[0])
    result = strategy.analyze(df, current_position_pct=0.3)

    print(f"\n{'='*60}")
    print(f"趋势: {result.trend.value}")
    print(f"信号: {result.signal.value}")
    print(f"操作: {result.action}")
    print(f"建议仓位: {result.position_pct*100:.1f}%")
    if result.entry_price:
        print(f"入场价: {result.entry_price:.2f}")
    if result.stop_loss:
        print(f"止损价: {result.stop_loss:.2f}")
    if result.target_prices:
        print(f"目标价: {[f'{t:.2f}' for t in result.target_prices]}")

    print(f"\n--- 指标 ---")
    for ind in result.indicators:
        print(f"  {ind.name}: {ind.detail}")

    print(f"\n--- 斐波那契 ---")
    for fl in result.fib_levels:
        print(f"  {fl.level:.3f} @ {fl.price:.2f}  测试={fl.tested}  反应={fl.reacted}  {fl.reaction_signal}")

    print(f"\n--- 三层一致性 ---")
    for layer, info in result.layers_consistent.items():
        status = "✓" if info["通过"] else "✗"
        print(f"  {status} {layer}: {info['状态']}")

    print(f"\n风控提示: {result.risk_warning}")
