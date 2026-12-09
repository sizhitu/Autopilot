import pandas as pd
from pathlib import Path

from trading_tool.strategy_engine import FujimotoStrategy, SignalType, _apply_atr_risk_overlay


def test_high_atr_buy_signal_becomes_light_trial_with_half_position_budget():
    signal, action, multiplier, reason = _apply_atr_risk_overlay(SignalType.BUY, "三层一致，初始建仓", 6.5, 0.0)
    assert signal is SignalType.LIGHT_BUY
    assert "轻仓试错" in action
    assert multiplier == 0.5
    assert reason == "high"


def test_extreme_atr_buy_signal_becomes_wait():
    signal, action, multiplier, reason = _apply_atr_risk_overlay(SignalType.BUY, "三层一致，初始建仓", 10.0, 0.0)
    assert signal is SignalType.WAIT
    assert "暂停新开仓" in action
    assert multiplier == 0.0
    assert reason == "extreme"


def test_high_atr_blocks_adding_but_does_not_force_existing_position_to_sell():
    signal, action, multiplier, reason = _apply_atr_risk_overlay(SignalType.ADD, "三层一致，加仓", 10.0, 0.25)
    assert signal is SignalType.HOLD
    assert "暂停加仓" in action
    assert multiplier == 0.0
    assert reason == "add_blocked"


def test_non_buy_signals_are_unchanged_by_atr_overlay():
    for original in (SignalType.WAIT, SignalType.HOLD, SignalType.SELL):
        signal, action, multiplier, reason = _apply_atr_risk_overlay(original, "原有动作", 10.0, 0.0)
        assert signal is original
        assert action == "原有动作"
        assert multiplier == 1.0
        assert reason is None


def test_high_atr_is_neutral_not_a_bearish_direction_or_sell_instruction():
    frame = pd.DataFrame({"high": [110.0] * 15, "low": [90.0] * 15, "close": [100.0] * 15})
    result = FujimotoStrategy()._calc_atr(frame)
    assert result.signal == "中性"
    assert "波动极高" in result.detail
    assert "建议减仓" not in result.detail


def test_normal_atr_keeps_original_buy_signal_unchanged():
    signal, action, multiplier, reason = _apply_atr_risk_overlay(
        SignalType.BUY, "原有买入动作", 4.9, 0.0
    )
    assert signal is SignalType.BUY
    assert action == "原有买入动作"
    assert multiplier == 1.0
    assert reason is None


def test_analysis_page_synthesis_honors_final_atr_risk_signal():
    frontend = Path("frontend/index.html").read_text(encoding="utf-8")
    assert "const anaLightBuy = sig === '轻仓试错' && !atrExecutionBlocked;" in frontend
    assert "const atrExecutionBlocked = /暂停新开仓|暂停加仓/" in frontend
    assert "light: '轻仓试错'" in frontend
