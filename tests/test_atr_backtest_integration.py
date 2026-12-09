from types import SimpleNamespace

import pandas as pd
import pytest

import trading_tool.backtest as backtest


def _bars():
    return pd.DataFrame({
        "date": pd.bdate_range("2026-01-01", periods=100),
        "open": [100.0] * 100,
        "high": [101.0] * 100,
        "low": [99.0] * 100,
        "close": [100.0] * 100,
        "volume": [1_000_000.0] * 100,
    })


def _install_stub_strategy(monkeypatch, signal, action, position_pct):
    layers = {
        "系统层（趋势+指标）": {"通过": True},
        "工具层（斐波那契反应）": {"通过": True},
        "时机层（九转+量价+Fib）": {"通过": True},
    }

    class StubStrategy:
        def __init__(self, **kwargs):
            self.entry_price = kwargs.get("entry_price")

        def analyze(self, *args, **kwargs):
            return SimpleNamespace(
                signal=signal,
                action=action,
                trend=backtest.TrendType.BULL,
                layers_consistent=layers,
                position_pct=position_pct,
            )

    monkeypatch.setattr(backtest, "FujimotoStrategy", StubStrategy)
    monkeypatch.setattr(backtest, "calc_nine_turn", None)


def test_backtest_executes_sub_one_percent_light_trial_without_upscaling(monkeypatch):
    _install_stub_strategy(
        monkeypatch,
        backtest.SignalType.LIGHT_BUY,
        "高波动约束：轻仓试错，严格控制仓位",
        0.005,
    )
    result = backtest.Backtester(warmup=60).run(_bars())
    buys = [trade for trade in result.trades if trade["action"] == "BUY"]
    assert len(buys) == 1
    assert buys[0]["amount"] == pytest.approx(500.0, rel=0.02)


def test_backtest_never_opens_when_atr_overlay_says_pause_new_entries(monkeypatch):
    _install_stub_strategy(
        monkeypatch,
        backtest.SignalType.WAIT,
        "高波动约束：暂停新开仓，等待波动回落",
        0.0,
    )
    result = backtest.Backtester(warmup=60).run(_bars())
    assert result.trades == []


def test_backtest_does_not_add_when_atr_overlay_says_pause_additions(monkeypatch):
    _install_stub_strategy(
        monkeypatch,
        backtest.SignalType.HOLD,
        "高波动约束：暂停加仓，已有仓位持有观察",
        0.0,
    )
    result = backtest.Backtester(warmup=60).run(_bars(), initial_position_pct=0.25)
    assert len(result.trades) == 1
    assert result.trades[0]["action"] == "BUY"  # initial seed only; no follow-up ADD
