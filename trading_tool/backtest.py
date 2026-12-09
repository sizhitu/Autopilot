"""
藤本茂融合策略 - 回测引擎
=================================
基于策略引擎，模拟历史交易，评估策略表现。

核心逻辑：
  1. 遍历历史K线，逐日调用策略引擎分析
  2. 交易以策略 signal 为准：观望/等待不交易；三层一致才开/加仓；卖出原因与动作一致
  3. 开仓：三层/九转；持仓加减：藤本茂阶梯为主，叠加九转与三层高权重确认
  4. 记录交易、资金曲线、回撤与收益风险指标
"""

import sys
import os
import numpy as np
import pandas as pd
from datetime import datetime
from dataclasses import dataclass, field
from typing import List, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from strategy_engine import FujimotoStrategy, SignalType, TrendType
try:
    from nine_turn import calc_nine_turn
except Exception:
    calc_nine_turn = None


@dataclass
class Trade:
    """单笔交易记录"""
    date: str
    action: str        # "BUY" / "SELL" / "ADD"
    price: float
    shares: float
    amount: float
    reason: str


@dataclass
class BacktestResult:
    """回测结果"""
    # 统计指标
    total_return: float = 0          # 总收益率%
    annual_return: float = 0         # 年化收益率%
    max_drawdown: float = 0          # 最大回撤%
    win_rate: float = 0              # 胜率%
    sharpe_ratio: float = 0          # 夏普比率
    total_trades: int = 0            # 总交易次数
    buy_trades: int = 0
    sell_trades: int = 0
    avg_hold_days: float = 0         # 平均持仓天数

    # 曲线数据
    equity_curve: list = field(default_factory=list)      # 资金曲线
    drawdown_curve: list = field(default_factory=list)    # 回撤曲线
    trades: list = field(default_factory=list)            # 交易记录
    position_curve: list = field(default_factory=list)    # 持仓比例曲线

    # 对比
    buy_hold_return: float = 0       # 买入持有收益率%
    excess_return: float = 0         # 超额收益%

    # 配置
    config: dict = field(default_factory=dict)


class Backtester:
    """回测引擎"""

    def __init__(self, initial_capital: float = 100000,
                 risk_per_trade: float = 0.02,
                 max_position: float = 0.70,
                 commission: float = 0.0003,  # 手续费万三
                 warmup: int = 60):
        """
        Args:
            initial_capital: 初始资金
            risk_per_trade: 单笔风险
            max_position: 最大仓位
            commission: 手续费率
            warmup: 预热期（前N根K线不交易，用于计算均线/指标）
        """
        self.initial_capital = initial_capital
        self.risk_per_trade = risk_per_trade
        self.max_position = max_position
        self.commission = commission
        self.warmup = warmup

    def run(self, df: pd.DataFrame, entry_price: Optional[float] = None,
            initial_position_pct: float = 0.0) -> BacktestResult:
        """
        执行回测

        Args:
            df: OHLCV 数据
            entry_price: 初始建仓参考价（None则自动用第一根K线收盘价）
        Returns:
            BacktestResult
        """
        df = df.copy().reset_index(drop=True)
        n = len(df)

        if n < self.warmup + 30:
            return BacktestResult(
                config={"error": f"数据不足: 需要{self.warmup+30}根，实际{n}根"}
            )

        # 初始化状态
        cash = self.initial_capital
        shares = 0.0
        position_pct = 0.0
        first_price = entry_price or df['close'].iloc[self.warmup]
        # 工具栏「持仓%」：作为起始仓位种子（0~max_position）
        ip0 = float(initial_position_pct or 0.0)
        if ip0 > 1.0:
            ip0 = ip0 / 100.0
        ip0 = max(0.0, min(ip0, self.max_position))
        trades: List[Trade] = []
        seed_bar = self.warmup
        if ip0 > 0.001 and first_price > 0:
            inv0 = self.initial_capital * ip0
            shares = inv0 / first_price
            cash = self.initial_capital - inv0
            position_pct = ip0
            avg_cost_seed = float(first_price)
            # 写入初始 BUY，便于交易记录完整（价格=建仓价，金额=回测资金×持仓%）
            d0 = df['date'].iloc[seed_bar] if 'date' in df.columns else str(seed_bar)
            if hasattr(d0, 'strftime'):
                d0 = d0.strftime('%Y-%m-%d')
            trades.append(Trade(
                date=str(d0),
                action="BUY",
                price=round(float(first_price), 2),
                shares=round(shares, 2),
                amount=round(shares * float(first_price), 2),
                reason=f"建仓价入场·持仓{ip0*100:.0f}%（待三层/九转信号后再加仓）"
            ))

        equity_curve = []
        drawdown_curve = []
        position_curve = []
        peak_equity = self.initial_capital

        # 用于计算平均持仓天数
        buy_dates = [seed_bar] if position_pct > 0.001 else []
        last_trade_bar = seed_bar if position_pct > 0.001 else -999
        last_buy_bar = seed_bar if position_pct > 0.001 else -999
        cooldown = 10           # 操作冷却（减少频繁交易）
        min_hold_bars = 15      # 开/加仓后最少持有才允许兑现
        bear_trend_sold = False
        sold_in_bear = False
        ladder_sold_steps = set()
        avg_cost = float(first_price) if first_price else 0.0  # 持仓成本
        last_add_price = float(first_price) if (position_pct > 0.001 and first_price) else 0.0
        last_sell_price = 0.0  # 最近减仓价：加回必须明显低于此价
        last_trend = None

        # 预计算：避免循环内重复 to_datetime/strftime 与反复 new Strategy
        _closes = df["close"].to_numpy(dtype=float, copy=False)
        if "date" in df.columns:
            _dates = df["date"]
            _date_strs = []
            for _j in range(n):
                _d = _dates.iloc[_j]
                if hasattr(_d, "strftime"):
                    _date_strs.append(_d.strftime("%Y-%m-%d"))
                else:
                    _date_strs.append(str(_d)[:10])
        else:
            _date_strs = [str(j) for j in range(n)]

        strategy = FujimotoStrategy(
            total_capital=self.initial_capital,
            risk_per_trade=self.risk_per_trade,
            max_position=self.max_position,
            entry_price=first_price,
        )
        _win = max(self.warmup + 40, 180)

        for i in range(self.warmup, n):
            # 仅用最近窗口做策略分析（视图，不 reset_index，配合 analyze(_no_copy=True)）
            _w0 = max(0, i + 1 - _win)
            current_df = df.iloc[_w0:i + 1]
            close = float(_closes[i])
            date_str = _date_strs[i]

            # 冷却期内不可能成交：跳过昂贵 analyze（与成交结果无关，仅省时）
            cooled_early = (i - last_trade_bar) >= cooldown
            action = None
            trade_shares = 0
            trade_reason = ""
            if not cooled_early:
                class _Wait:
                    signal = SignalType.WAIT
                    action = "冷却中"
                    trend = last_trend if last_trend is not None else TrendType.RANGE
                    layers_consistent = {}
                    position_pct = 0.0
                result = _Wait()
                sig = SignalType.WAIT
                action_txt = ""
                layers = {}
                all_pass = False
                sys_ok = tool_ok = time_ok = False
                high_weight_buy = False
                _wait_txt = True
                nt_buy = nt_sell = False
                _nt_cache = None
            else:
                strategy.entry_price = (avg_cost if shares > 0 and avg_cost > 0 else first_price)
                result = strategy.analyze(
                    current_df, current_position_pct=position_pct,
                    _no_copy=True, _lite=True,
                )
                sig = result.signal
                action_txt = (result.action or "")[:80]
                layers = getattr(result, "layers_consistent", None) or {}
            if cooled_early:
                all_pass = False
                sys_ok = tool_ok = time_ok = False
                try:
                    def _layer_ok(substrs):
                        for k, v in (layers or {}).items():
                            if not isinstance(v, dict):
                                continue
                            if any(s in str(k) for s in substrs) and v.get("通过"):
                                return True
                        return False
                    sys_ok = _layer_ok(("系统层",))
                    tool_ok = _layer_ok(("工具层", "斐波那契"))
                    time_ok = _layer_ok(("时机层", "九转"))
                    all_pass = bool(sys_ok and tool_ok and time_ok)
                except Exception:
                    all_pass = False
                if not all_pass and "三层一致" in action_txt:
                    all_pass = True
                high_weight_buy = bool(
                    all_pass
                    or time_ok
                    or (sys_ok and tool_ok)
                    or (sys_ok and time_ok)
                    or (tool_ok and time_ok)
                    or (sig in (SignalType.BUY, SignalType.ADD, SignalType.LIGHT_BUY) and any(
                        k in action_txt for k in ("买入", "加仓", "建仓", "九转", "三层", "时机主导", "试探", "试错")
                    ))
                )
                _wait_txt = "观望" in action_txt and not any(
                    k in action_txt for k in ("买入", "加仓", "建仓", "三层一致", "关注买入")
                )
                if _wait_txt or (sig == SignalType.WAIT and not all_pass and "三层一致" not in action_txt):
                    high_weight_buy = False
                # Backtest must honor the final ATR risk overlay, not bypass it via raw layer confirmations.
                if "暂停新开仓" in action_txt:
                    all_pass = False
                    high_weight_buy = False
                    _wait_txt = True

            # 相对成本的盈亏（阶梯/加仓一律用均价，避免高位加仓后仍按旧低成本「上涨45%卖出」）
            cost_basis = avg_cost if (shares > 0 and avg_cost > 0) else first_price
            pnl_from_cost = (close - cost_basis) / cost_basis if cost_basis and cost_basis > 0 else 0.0
            # 近20日高点：用于禁止追高加仓
            win = current_df['close'].iloc[-min(20, len(current_df)):]
            recent_high = float(win.max()) if len(win) else close
            near_high = recent_high > 0 and close >= recent_high * 0.97

            # 九转买卖侧：仅冷却外计算（冷却内不会交易）
            if cooled_early:
                nt_buy = False
                nt_sell = False
                try:
                    # 日线九转即可（避免 display 再算月线+周MACD）
                    if calc_nine_turn is not None:
                        _nt = calc_nine_turn(current_df, unit="天")
                        _done = bool(getattr(_nt, "is_complete", False) or getattr(_nt, "is_completing", False))
                        _dir = getattr(_nt, "direction", None)
                        if _done and _dir == "down":
                            nt_buy = True
                        if _done and _dir == "up":
                            nt_sell = True
                except Exception:
                    pass
            # 三层/策略卖侧确认（有浮盈才参与减仓，避免观望乱砍）
            layer_sell = bool(
                (sig == SignalType.SELL and not _wait_txt)
                or ("卖" in action_txt and "观望" not in action_txt and pnl_from_cost >= 0.12)
            )
            signal_sell_confirm = (nt_sell or layer_sell or (not sys_ok and time_ok and "卖" in action_txt)) and pnl_from_cost >= 0.12

            if cooled_early and getattr(result, "trend", None) == TrendType.BULL:
                bear_trend_sold = False
                sold_in_bear = False
            if cooled_early and getattr(result, "trend", None) is not None:
                last_trend = result.trend

            cooled = (i - last_trade_bar) >= cooldown
            can_sell = shares > 0 and cooled and (i - last_buy_bar) >= min_hold_bars

            # 1) 观望：不交易
            if sig == SignalType.WAIT and not all_pass:
                pass

            # 2) 减仓：藤本茂阶梯（相对成本），每档只触发一次；浮亏不卖
            #    +35%/-20% 第二档 → +45%/-30% → +60%/-40% → +100%清仓
            elif can_sell:
                sell_pct = 0.0
                do_sell = False

                if pnl_from_cost < 0.08:
                    do_sell = False
                else:
                    # 阶梯只允许「向上」：已在 45% 卖过，则不能再走 35%
                    # 浮盈一律相对当前均价 cost_basis（加仓后已重算）
                    _sell_ladder = (
                        (1.00, 1.00, "藤本茂阶梯清仓：上涨100%清仓"),
                        (0.80, 0.50, "藤本茂阶梯减仓：上涨80%卖出50%"),
                        (0.60, 0.40, "藤本茂阶梯减仓：上涨60%卖出40%"),
                        (0.45, 0.30, "藤本茂阶梯减仓：上涨45%卖出30%"),
                        (0.35, 0.20, "藤本茂第二档减仓：上涨35%卖出20%"),
                    )
                    # 仅数值档参与 max（信号减仓标记 0.25 也计入，避免重复）
                    _num_steps = [x for x in ladder_sold_steps if isinstance(x, (int, float))]
                    max_tier_done = max(_num_steps) if _num_steps else 0.0
                    below_last_add = (
                        last_add_price > 0 and close < last_add_price * 0.998
                    )
                    # 九转/三层卖侧：相当于浮盈判定上浮约 8%，可提前一档阶梯
                    eff_pnl = pnl_from_cost + (0.08 if signal_sell_confirm else 0.0)
                    if below_last_add:
                        do_sell = False
                    else:
                        for thr, pct, reason in _sell_ladder:
                            if thr <= max_tier_done + 1e-9:
                                continue
                            if eff_pnl >= thr:
                                do_sell = True
                                sell_pct = pct
                                extra = ""
                                if signal_sell_confirm and pnl_from_cost < thr:
                                    extra = "·九转/三层卖侧提前确认"
                                trade_reason = (
                                    f"{reason}{extra}（成本{cost_basis:.2f}，浮盈{pnl_from_cost*100:.0f}%）"
                                )
                                ladder_sold_steps.add(thr)
                                break
                        # 有浮盈 + 九转/三层卖侧，但未到任何阶梯：小幅减仓一次
                        if (
                            not do_sell and signal_sell_confirm
                            and pnl_from_cost >= 0.18 and 0.25 not in ladder_sold_steps
                        ):
                            do_sell = True
                            sell_pct = 0.15
                            tag = "九转卖点" if nt_sell else "三层/策略卖侧"
                            trade_reason = (
                                f"{tag}确认减仓15%（成本{cost_basis:.2f}，浮盈{pnl_from_cost*100:.0f}%）"
                            )
                            ladder_sold_steps.add(0.25)
                        main_done = all(x in ladder_sold_steps for x in (0.35, 0.45, 0.60))
                        if (
                            main_done and 0.999 not in ladder_sold_steps
                            and pnl_from_cost >= 0.20 and not below_last_add
                        ):
                            do_sell = True
                            sell_pct = 1.0
                            trade_reason = (
                                f"藤本茂阶梯收尾清仓（主档已兑现，余仓出清；"
                                f"成本{cost_basis:.2f}，浮盈{pnl_from_cost*100:.0f}%）"
                            )
                            ladder_sold_steps.add(0.999)

                if do_sell and sell_pct > 0:

                    trade_shares = shares * min(sell_pct, 1.0)
                    if trade_shares > 0:
                        proceeds = trade_shares * close * (1 - self.commission)
                        cash += proceeds
                        shares -= trade_shares
                        position_pct = max(0.0, position_pct * (1.0 - min(sell_pct, 1.0)))
                        if shares < 1e-8 or position_pct < 0.005:
                            shares = 0.0
                            position_pct = 0.0
                            first_price = close
                            avg_cost = close
                            ladder_sold_steps = set()
                            last_add_price = 0.0
                        action = "SELL"
                        last_trade_bar = i
                        last_sell_price = float(close)

            # 3) 买/加仓：空仓可用三层建仓；已有仓默认持有，仅九转买点或成本下/深回调才加
            if action is None and cooled and "暂停新开仓" not in action_txt and "暂停加仓" not in action_txt and (sig != SignalType.WAIT or high_weight_buy or all_pass):
                buy_pct = 0.0
                do_buy = False
                min_trade_pct = 0.001 if sig == SignalType.LIGHT_BUY else 0.01
                is_flat = position_pct < min_trade_pct

                # 九转下跌买侧（完成或临近）
                # nt_buy 已在本 bar 顶部计算

                below_cost = cost_basis > 0 and close <= cost_basis * 0.98
                deep_dip = pnl_from_cost <= -0.12  # 相对成本跌超 12%
                off_high = recent_high > 0 and close <= recent_high * 0.90
                # 与上次加仓价相差至少 5%（避免同价带连加）
                price_gap_ok = (last_add_price <= 0) or (abs(close - last_add_price) / last_add_price >= 0.05)

                if is_flat:
                    # 九转买入、时机层、或三层中任意高权重组合通过即可建仓
                    nt_entry = bool(nt_buy)
                    if (high_weight_buy or nt_entry) and not _wait_txt:
                        buy_pct = float(result.position_pct or 0)
                        if sig == SignalType.LIGHT_BUY:
                            # 轻仓试错必须保留 ATR 已折半的仓位，不套用常规建仓最低仓位。
                            do_buy = buy_pct > 0
                            buy_pct = min(max(buy_pct, 0.0), self.max_position * 0.15)
                        else:
                            do_buy = True
                            if buy_pct < 0.05:
                                buy_pct = min(self.max_position, max(0.12, self.max_position * 0.4))
                            buy_pct = min(max(buy_pct, 0.05), self.max_position)
                        # 震荡/时机主导略减仓
                        if "时机主导" in action_txt or "轻仓" in action_txt:
                            buy_pct = min(buy_pct, self.max_position * 0.35)
                        parts = []
                        try:
                            for k, v in (layers or {}).items():
                                if isinstance(v, dict) and v.get("通过"):
                                    parts.append(str(k).split("（")[0])
                        except Exception:
                            parts = []
                        if nt_entry and "九转" not in "".join(parts):
                            parts.append("九转买点")
                        layer_txt = "+".join(parts) if parts else ("九转买点" if nt_entry else "策略买侧")
                        base_reason = action_txt or ("九转下跌买点建仓" if nt_entry else "高权重因子建仓")
                        trade_reason = f"{base_reason}·建仓({layer_txt}|信号价{close:.2f})"
                else:
                    # 已有仓加仓（通用逻辑，非单标特例）：
                    # A) 藤本茂第二档：相对成本 -25%
                    # B) 高位减仓后回撤加回：曾触发过阶梯卖，且较近高回撤≥15%，
                    #    或价格从更高回落至约 +35% 成本区
                    # 注意：满仓(100%)时 room=0 无法加，须先卖出腾出仓位/现金
                    allow_add = price_gap_ok and (i - last_buy_bar) >= cooldown and not near_high
                    room = max(0.0, self.max_position - position_pct)
                    second_tier_add = pnl_from_cost <= -0.25
                    had_ladder_sell = bool(ladder_sold_steps) or last_sell_price > 0
                    pullback_from_high = recent_high > 0 and close <= recent_high * 0.85
                    # 回落到成本 +35% 一带（从更高位置回来）
                    zone35 = cost_basis * 1.35 if cost_basis > 0 else 0
                    revisit_35 = (
                        zone35 > 0 and recent_high >= cost_basis * 1.50
                        and close <= zone35 * 1.08 and close >= zone35 * 0.90
                    )
                    # 关键：加回价必须低于最近减仓价（禁止 426 卖完 429 再加）
                    below_last_sell = (
                        last_sell_price <= 0
                        or close <= last_sell_price * 0.98
                    )
                    readd_ok = (
                        had_ladder_sell and (pullback_from_high or revisit_35)
                        and room > 0.02 and below_last_sell
                    )

                    # 九转/三层买侧加仓：需回调或低于成本附近，且低于最近卖价
                    layer_buy_add = (
                        (nt_buy or (time_ok and high_weight_buy) or all_pass)
                        and below_last_sell
                        and not near_high
                        and (pnl_from_cost <= -0.08 or pullback_from_high)
                    )
                    if allow_add and room > 0.02:
                        if second_tier_add:
                            do_buy = True
                            buy_pct = min(0.25, room)
                            tag = "·叠加九转买点" if nt_buy else ""
                            trade_reason = (
                                f"藤本茂第二档加仓：下跌25%增持{tag}（成本{cost_basis:.2f}）"
                            )
                        elif layer_buy_add:
                            do_buy = True
                            buy_pct = min(0.12, room)
                            parts = []
                            if nt_buy:
                                parts.append("九转买点")
                            if time_ok:
                                parts.append("时机层")
                            if all_pass:
                                parts.append("三层一致")
                            elif high_weight_buy:
                                parts.append("高权重因子")
                            trade_reason = (
                                f"{'+'.join(parts) or '买侧信号'}加仓"
                                f"（成本{cost_basis:.2f}，现价相对成本{pnl_from_cost*100:.0f}%）"
                            )
                        elif readd_ok:
                            do_buy = True
                            buy_pct = min(0.15, room)
                            if revisit_35:
                                trade_reason = (
                                    f"高位减仓后回落至+35%区加回（成本{cost_basis:.2f}，"
                                    f"现价相对成本{pnl_from_cost*100:.0f}%）"
                                )
                            else:
                                trade_reason = (
                                    f"高位减仓后回撤加回（近高回撤≥15%，成本{cost_basis:.2f}）"
                                )

                if do_buy and buy_pct > min_trade_pct and cash > 0:
                    room = max(0.0, self.max_position - position_pct)
                    buy_pct = min(buy_pct, room)
                    invest = min(self.initial_capital * buy_pct, cash * 0.99)
                    if invest > 1 and buy_pct > min_trade_pct:
                        trade_shares = invest / close
                        cost = trade_shares * close * (1 + self.commission)
                        if cost <= cash:
                            if shares > 0:
                                avg_cost = (avg_cost * shares + close * trade_shares) / (shares + trade_shares)
                                # 加仓后成本变了：藤本茂涨跌幅按新均价重计，阶梯档位清零
                                ladder_sold_steps = set()
                            else:
                                avg_cost = close
                                first_price = close
                                ladder_sold_steps = set()
                            cash -= cost
                            shares += trade_shares
                            was_flat = is_flat
                            position_pct = min(self.max_position, position_pct + buy_pct)
                            action = "BUY" if was_flat else "ADD"
                            if action == "ADD":
                                trade_reason = (trade_reason or "加仓") + f"（新成本{avg_cost:.2f}）"
                            buy_dates.append(i)
                            last_trade_bar = i
                            last_buy_bar = i
                            last_add_price = close

            if action:
                trades.append(Trade(
                    date=date_str,
                    action=action,
                    price=round(close, 2),
                    shares=round(trade_shares, 2),
                    amount=round(trade_shares * close, 2),
                    reason=trade_reason
                ))

            # 记录每日权益
            equity = cash + shares * close
            equity_curve.append({
                "date": date_str,
                "equity": round(equity, 2),
                "close": round(close, 2),
            })

            if equity > peak_equity:
                peak_equity = equity
            drawdown = (equity - peak_equity) / peak_equity * 100 if peak_equity > 0 else 0
            drawdown_curve.append({
                "date": date_str,
                "drawdown": round(drawdown, 2)
            })

            position_curve.append({
                "date": date_str,
                "position": round(position_pct * 100, 1)
            })

        # 最终结算
        final_equity = cash + shares * df['close'].iloc[-1]
        total_return = (final_equity - self.initial_capital) / self.initial_capital * 100

        # 买入持有收益
        buy_hold_shares = self.initial_capital / first_price * (1 - self.commission)
        buy_hold_final = buy_hold_shares * df['close'].iloc[-1] * (1 - self.commission)
        buy_hold_return = (buy_hold_final - self.initial_capital) / self.initial_capital * 100

        # 年化收益率
        trading_days = len(equity_curve)
        years = trading_days / 252
        annual_return = ((final_equity / self.initial_capital) ** (1 / years) - 1) * 100 if years > 0 else 0

        # 最大回撤
        max_dd = min(d['drawdown'] for d in drawdown_curve) if drawdown_curve else 0

        # 胜率：卖出时是否盈利
        sell_trades = [t for t in trades if t.action == "SELL"]
        buy_trades = [t for t in trades if t.action in ("BUY", "ADD")]
        wins = 0
        total_sells = 0
        avg_cost = 0
        total_shares_held = 0

        # 简化胜率计算：每次卖出对比加权平均成本
        for t in trades:
            if t.action in ("BUY", "ADD"):
                if total_shares_held > 0:
                    avg_cost = (avg_cost * total_shares_held + t.price * t.shares) / (total_shares_held + t.shares)
                else:
                    avg_cost = t.price
                total_shares_held += t.shares
            elif t.action == "SELL":
                if total_shares_held > 0:
                    total_sells += 1
                    if t.price > avg_cost:
                        wins += 1
                    total_shares_held -= t.shares
                    if total_shares_held <= 0:
                        total_shares_held = 0
                        avg_cost = 0

        win_rate = (wins / total_sells * 100) if total_sells > 0 else 0

        # 夏普比率（日收益率）
        equities = [d['equity'] for d in equity_curve]
        if len(equities) > 1:
            daily_returns = [(equities[i] - equities[i-1]) / equities[i-1]
                            for i in range(1, len(equities)) if equities[i-1] > 0]
            if daily_returns:
                mean_ret = np.mean(daily_returns)
                std_ret = np.std(daily_returns)
                sharpe = (mean_ret / std_ret * np.sqrt(252)) if std_ret > 0 else 0
            else:
                sharpe = 0
        else:
            sharpe = 0

        # 平均持仓天数
        # 平均持仓：从「空仓→有仓」到「有仓→空仓」的交易日数；期末仍持有则计到最后一根
        hold_days_list = []
        in_pos = False
        entry_i = None
        # 用成交序列还原持仓生命周期（比 buy_dates 间隔更准确）
        bar_by_date = {}
        if 'date' in df.columns:
            for bi in range(len(df)):
                d = df['date'].iloc[bi]
                if hasattr(d, 'strftime'):
                    d = d.strftime('%Y-%m-%d')
                bar_by_date[str(d)] = bi
        pos_shares = 0.0
        entry_i = None
        for t in trades:
            bi = bar_by_date.get(str(t.date))
            if bi is None:
                continue
            if t.action in ("BUY", "ADD"):
                if pos_shares <= 1e-8:
                    entry_i = bi
                pos_shares += float(t.shares or 0)
            elif t.action == "SELL":
                pos_shares = max(0.0, pos_shares - float(t.shares or 0))
                if pos_shares <= 1e-6 and entry_i is not None:
                    hold_days_list.append(max(1, bi - entry_i))
                    entry_i = None
                    pos_shares = 0.0
        # 期末仍持有
        if entry_i is not None and pos_shares > 1e-8:
            hold_days_list.append(max(1, (n - 1) - entry_i))
        # 兜底：仅有买入、无完整卖出周期时，用最后买到期末
        if not hold_days_list and buy_dates:
            hold_days_list.append(max(1, (n - 1) - int(buy_dates[0])))
        avg_hold = float(np.mean(hold_days_list)) if hold_days_list else 0.0

        return BacktestResult(
            total_return=round(total_return, 2),
            annual_return=round(annual_return, 2),
            max_drawdown=round(abs(max_dd), 2),
            win_rate=round(win_rate, 1),
            sharpe_ratio=round(sharpe, 2),
            total_trades=len(trades),
            buy_trades=len(buy_trades),
            sell_trades=len(sell_trades),
            avg_hold_days=round(avg_hold, 1),
            equity_curve=equity_curve,
            drawdown_curve=drawdown_curve,
            trades=[{
                "date": t.date, "action": t.action, "price": t.price,
                "shares": t.shares, "amount": t.amount, "reason": t.reason
            } for t in trades],
            position_curve=position_curve,
            buy_hold_return=round(buy_hold_return, 2),
            excess_return=round(total_return - buy_hold_return, 2),
            config={
                "initial_capital": self.initial_capital,
                "risk_per_trade": self.risk_per_trade,
                "max_position": self.max_position,
                "commission": self.commission,
                "warmup": self.warmup,
                "start_date": equity_curve[0]["date"] if equity_curve else "",
                "end_date": equity_curve[-1]["date"] if equity_curve else "",
                "trading_days": trading_days,
                "final_equity": round(final_equity, 2),
            }
        )


def result_to_dict(result: BacktestResult) -> dict:
    """转JSON"""
    return {
        "total_return": result.total_return,
        "annual_return": result.annual_return,
        "max_drawdown": result.max_drawdown,
        "win_rate": result.win_rate,
        "sharpe_ratio": result.sharpe_ratio,
        "total_trades": result.total_trades,
        "buy_trades": result.buy_trades,
        "sell_trades": result.sell_trades,
        "avg_hold_days": result.avg_hold_days,
        "equity_curve": result.equity_curve,
        "drawdown_curve": result.drawdown_curve,
        "trades": result.trades,
        "position_curve": result.position_curve,
        "buy_hold_return": result.buy_hold_return,
        "excess_return": result.excess_return,
        "config": result.config,
    }


# ================================================================
#  测试
# ================================================================
if __name__ == "__main__":
    from data_fetcher import DataFetcher

    fetcher = DataFetcher()

    print("=== 回测: A股 600519 贵州茅台 ===")
    df = fetcher.fetch('600519', 300)
    print(f"数据: {len(df)}根K线, {df.iloc[0]['date'].strftime('%Y-%m-%d')} ~ {df.iloc[-1]['date'].strftime('%Y-%m-%d')}")

    bt = Backtester(initial_capital=100000, warmup=60)
    result = bt.run(df)

    print(f"\n总收益率: {result.total_return}%")
    print(f"年化收益: {result.annual_return}%")
    print(f"最大回撤: {result.max_drawdown}%")
    print(f"夏普比率: {result.sharpe_ratio}")
    print(f"胜率: {result.win_rate}%")
    print(f"总交易: {result.total_trades}次 (买{result.buy_trades}/卖{result.sell_trades})")
    print(f"平均持仓: {result.avg_hold_days}天")
    print(f"买入持有: {result.buy_hold_return}%")
    print(f"超额收益: {result.excess_return}%")

    print(f"\n--- 交易记录(前10笔) ---")
    for t in result.trades[:10]:
        print(f"  {t['date']} {t['action']:4s} @{t['price']:.2f} x{t['shares']:.1f} = {t['amount']:.0f} | {t['reason']}")
