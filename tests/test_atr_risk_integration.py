from types import SimpleNamespace

import pandas as pd
import pytest

import trading_tool.strategy_engine as engine


def _strategy_with_forced_buy_path(monkeypatch, atr_value=6.5, sell=False):
    strategy = engine.FujimotoStrategy(total_capital=100_000, risk_per_trade=0.02, max_position=0.70)
    fib = engine.FibLevel(
        level=0.618, price=100.0, tested=True, reacted=True,
        reaction_signal="放量止跌", signal_date="2026-12-01",
    )
    monkeypatch.setattr(strategy, "_calc_ma", lambda df, periods=None: {5: 105, 10: 104, 20: 103, 30: 102})
    monkeypatch.setattr(strategy, "_calc_vwma", lambda df, period=20: 100.0)
    monkeypatch.setattr(strategy, "_judge_trend", lambda *a, **k: (engine.TrendType.BEAR, "强空头排列") if sell else (engine.TrendType.BULL, "强多头排列"))
    monkeypatch.setattr(strategy, "_calc_atr", lambda df, period=14: engine.IndicatorResult("ATR", atr_value, "中性", f"ATR={atr_value:.2f}"))
    monkeypatch.setattr(strategy, "_calc_rsi", lambda df: engine.IndicatorResult("RSI", 55, "中性", "stub"))
    monkeypatch.setattr(strategy, "_calc_macd", lambda df: engine.IndicatorResult("MACD", 0, "中性", "stub"))
    monkeypatch.setattr(strategy, "_calc_volume_signal", lambda df: engine.IndicatorResult("VOL", 0, "中性", "stub"))
    monkeypatch.setattr(strategy, "_calc_fibonacci", lambda df: ([fib], 110.0, 90.0, [110.0]))
    monkeypatch.setattr(strategy, "_calc_fibonacci_bearish", lambda df: ([], 110.0, 90.0, []))
    monkeypatch.setattr(strategy, "_find_fib_buy_point", lambda levels, close: fib)
    monkeypatch.setattr(strategy, "_fujimoto_action", lambda price_change, current_position=0: ("无阶梯动作", 0.0))
    monkeypatch.setattr(strategy, "_system_pass", lambda trend, detail, indicators: (not sell, sell, "stub system result"))
    monkeypatch.setattr(strategy, "_detect_valid_fib_swing", lambda df, lookback=120: None)
    monkeypatch.setattr(engine, "calc_nine_turn", lambda df, unit="天": SimpleNamespace(
        direction="up" if sell else "down", is_complete=True, is_completing=False,
        count=9, status="完成",
    ))
    monkeypatch.setattr(engine, "detect_volume_price_divergence", None)
    monkeypatch.setattr(engine, "volume_supports_side", None)
    monkeypatch.setattr(engine, "compute_volume_convergence", None)
    monkeypatch.setattr(engine, "detect_price_triangle", None)
    return strategy


def _bars():
    return pd.DataFrame({
        "open": [100.0] * 40,
        "high": [101.0] * 40,
        "low": [99.0] * 40,
        "close": [100.0] * 40,
        "volume": [1_000_000.0] * 40,
    })


@pytest.mark.parametrize(
    ("atr_value", "expected_signal"),
    [
        (4.99, engine.SignalType.BUY),
        (5.00, engine.SignalType.BUY),
        (5.01, engine.SignalType.LIGHT_BUY),
        (8.00, engine.SignalType.LIGHT_BUY),
        (8.01, engine.SignalType.WAIT),
        (10.00, engine.SignalType.WAIT),
    ],
)
def test_analyze_applies_atr_thresholds_to_real_decision_path(monkeypatch, atr_value, expected_signal):
    strategy = _strategy_with_forced_buy_path(monkeypatch, atr_value=atr_value)
    result = strategy.analyze(_bars(), include_fib_history=False)
    assert result.signal is expected_signal
    if expected_signal is engine.SignalType.LIGHT_BUY:
        assert "轻仓试错" in result.action
        expected_unadjusted = (strategy.total_capital * strategy.risk_per_trade / (atr_value * 1.5)) / strategy.total_capital
        assert result.position_pct == pytest.approx(expected_unadjusted * 0.5)
        assert "风险预算仓位×0.5" in result.risk_warning
    elif expected_signal is engine.SignalType.WAIT:
        assert result.action == "高波动约束：暂停新开仓，等待波动回落"
        assert "ATR极高，暂停新开仓" in result.risk_warning
        assert result.position_pct == 0
    else:
        assert "高波动约束" not in result.action


def test_analyze_blocks_add_when_existing_position_and_atr_is_elevated(monkeypatch):
    strategy = _strategy_with_forced_buy_path(monkeypatch, atr_value=6.5)
    result = strategy.analyze(_bars(), current_position_pct=0.25, include_fib_history=False)
    assert result.signal is engine.SignalType.HOLD
    assert result.action == "高波动约束：暂停加仓，已有仓位持有观察"
    assert "ATR偏高，暂停加仓" in result.risk_warning
    assert result.position_pct == 0
    assert "不因波动单项自动减仓" in result.risk_warning



def test_extreme_atr_with_existing_position_keeps_add_block_warning_explicit(monkeypatch):
    strategy = _strategy_with_forced_buy_path(monkeypatch, atr_value=10.0)
    result = strategy.analyze(_bars(), current_position_pct=0.25, include_fib_history=False)
    assert result.signal is engine.SignalType.HOLD
    assert result.action == "高波动约束：暂停加仓，已有仓位持有观察"
    assert result.risk_warning == "持有不动，让利润奔跑；ATR偏高，暂停加仓；不因波动单项自动减仓"
    assert result.position_pct == 0


def test_extreme_atr_without_position_keeps_new_entry_warning_explicit(monkeypatch):
    strategy = _strategy_with_forced_buy_path(monkeypatch, atr_value=8.01)
    result = strategy.analyze(_bars(), current_position_pct=0.0, include_fib_history=False)
    assert result.signal is engine.SignalType.WAIT
    assert result.action == "高波动约束：暂停新开仓，等待波动回落"
    assert result.risk_warning == "观望为主，保留现金等待三层一致信号；ATR极高，暂停新开仓"
    assert result.position_pct == 0


def test_atr_at_high_threshold_does_not_emit_pause_warning(monkeypatch):
    strategy = _strategy_with_forced_buy_path(monkeypatch, atr_value=5.0)
    result = strategy.analyze(_bars(), current_position_pct=0.0, include_fib_history=False)
    assert result.signal is engine.SignalType.BUY
    assert "暂停新开仓" not in result.action
    assert "暂停新开仓" not in result.risk_warning
    assert "暂停加仓" not in result.risk_warning


def test_analyze_preserves_real_sell_signal_even_when_atr_is_extreme(monkeypatch):
    strategy = _strategy_with_forced_buy_path(monkeypatch, atr_value=10.0, sell=True)
    result = strategy.analyze(_bars(), current_position_pct=0.25, include_fib_history=False)
    assert result.signal is engine.SignalType.SELL
    assert "减仓" in result.action or "卖侧" in result.action

