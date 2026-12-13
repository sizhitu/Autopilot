import numpy as np
import pandas as pd
from types import SimpleNamespace

import trading_tool.long_term_trend.paper_trials as paper_trials_module

from trading_tool.long_term_trend import TrendConfig, analyze, walk_forward, simulate_paper_trials, summarize_trials
from trading_tool.long_term_trend.engine import _confirmed_pivots, _structure


def make_bars(n, freq, trend=0.8):
    if freq == "MONTH_END":
        idx = pd.date_range("2000-01-01", periods=n, freq=pd.offsets.MonthEnd())
    else:
        idx = pd.date_range("2000-01-01", periods=n, freq=freq)
    t = np.arange(n, dtype=float)
    close = 30 + trend * t + 1.4 * np.sin(t * 0.75)
    open_ = close - 0.25 * np.cos(t)
    high = np.maximum(open_, close) + 0.8
    low = np.minimum(open_, close) - 0.8
    volume = 1_000_000 + np.where(close >= open_, 250_000, 0) + (t % 7) * 1000
    return pd.DataFrame({
        "date": idx, "open": open_, "high": high, "low": low,
        "close": close, "volume": volume,
    })


def test_pivot_is_not_confirmed_until_right_bars_exist():
    values = pd.Series([1, 2, 5, 3, 2, 4, 1], dtype=float)
    not_yet_confirmed = _confirmed_pivots(values.iloc[:4], left=2, right=2, kind="high")
    assert not_yet_confirmed == []
    pivots = _confirmed_pivots(values, left=2, right=2, kind="high")
    assert pivots[0] == (2, 5.0, 4)


def test_insufficient_data_never_emits_candidate():
    result = analyze(make_bars(18, "MONTH_END"), make_bars(40, "W-FRI"))
    assert result.direction == "INSUFFICIENT_DATA"
    assert result.tier == "NONE"
    assert result.score is None


def test_daily_input_cannot_change_trend_decision():
    monthly = make_bars(48, "MONTH_END")
    weekly = make_bars(180, "W-FRI")
    daily = make_bars(500, "B")
    baseline = analyze(monthly, weekly)
    with_daily = analyze(monthly, weekly, daily=daily)
    assert baseline.to_dict() == with_daily.to_dict()


def test_walk_forward_rows_are_asof_weekly_and_never_future_dated():
    monthly = make_bars(60, "MONTH_END")
    weekly = make_bars(240, "W-FRI")
    result = walk_forward(monthly, weekly, start_after=100)
    assert not result.empty
    assert result["date"].is_monotonic_increasing
    assert (pd.to_datetime(result["date"]) <= weekly["date"].max()).all()


def test_future_append_does_not_change_past_snapshot():
    monthly = make_bars(48, "MONTH_END")
    weekly = make_bars(180, "W-FRI")
    cutoff = weekly.iloc[:130]
    asof_monthly = monthly.loc[monthly["date"] <= cutoff["date"].max()]
    snapshot = analyze(monthly, cutoff).to_dict()
    reference = analyze(asof_monthly, cutoff).to_dict()
    extended = analyze(monthly, weekly).to_dict()
    assert snapshot == reference
    assert snapshot["as_of"] < extended["as_of"]


def test_bad_ohlcv_is_rejected():
    weekly = make_bars(100, "W-FRI")
    weekly.loc[3, "high"] = weekly.loc[3, "low"] - 1
    try:
        analyze(make_bars(30, "MONTH_END"), weekly)
    except ValueError as exc:
        assert "invalid high" in str(exc)
    else:
        raise AssertionError("invalid OHLCV should be rejected")



def test_paper_trials_enter_no_earlier_than_signal_week_and_report_ci():
    monthly = make_bars(60, "MONTH_END")
    weekly = make_bars(240, "W-FRI")
    cfg = TrendConfig(min_monthly_bars=24, min_weekly_bars=52)
    trials = simulate_paper_trials(monthly, weekly, config=cfg)
    assert not trials.empty
    assert (pd.to_datetime(trials["entry_date"]) > pd.to_datetime(trials["signal_date"])).all()
    summary = summarize_trials(trials)
    assert summary["resolved"] + summary["open"] == len(trials)
    if summary["resolved"]:
        assert 0 <= summary["wilson_95_low"] <= summary["success_rate"] <= summary["wilson_95_high"] <= 1


def test_wilson_interval_does_not_claim_95_percent_from_small_sample():
    trials = pd.DataFrame({"status": ["SUCCESS"] * 19 + ["FAILED"]})
    summary = summarize_trials(trials)
    assert summary["success_rate"] == 0.95
    assert summary["wilson_95_low"] < 0.95


def test_comparison_modes_share_same_weekly_entry_and_exit_framework():
    monthly = make_bars(60, "MONTH_END")
    weekly = make_bars(240, "W-FRI")
    for mode in ("ma_baseline", "structure_only", "full"):
        trials = simulate_paper_trials(monthly, weekly, mode=mode)
        if not trials.empty:
            assert set(trials["signal_mode"]) == {mode}
            assert (pd.to_datetime(trials["entry_date"]) > pd.to_datetime(trials["signal_date"])).all()


def test_precomputed_signal_cache_preserves_trial_results():
    monthly = make_bars(60, "MONTH_END")
    weekly = make_bars(240, "W-FRI")
    cfg = TrendConfig()
    first = max(cfg.min_weekly_bars, cfg.atr_period + 2)
    cache = {}
    for signal_end in range(first, len(weekly)):
        cutoff = pd.to_datetime(weekly.iloc[signal_end]["date"])
        monthly_slice = monthly.loc[pd.to_datetime(monthly["date"]) <= cutoff]
        if len(monthly_slice) >= cfg.min_monthly_bars:
            cache[signal_end] = analyze(
                monthly_slice, weekly.iloc[:signal_end + 1], config=cfg
            )
    baseline = simulate_paper_trials(monthly, weekly, config=cfg, mode="full")
    cached = simulate_paper_trials(
        monthly, weekly, config=cfg, mode="full", signal_cache=cache
    )
    pd.testing.assert_frame_equal(cached, baseline)


def test_trial_summary_reports_r_multiple_expectancy_without_claiming_costs():
    trials = pd.DataFrame({
        "status": ["SUCCESS", "FAILED", "OPEN"],
        "entry_price": [100.0, 100.0, 100.0],
        "exit_price": [120.0, 90.0, np.nan],
        "risk_per_share": [10.0, 10.0, 10.0],
        "bars_held": [5, 3, 2],
    })
    summary = summarize_trials(trials)
    assert summary["gross_mean_R"] == 0.5
    assert summary["gross_total_R"] == 1.0



def test_continuous_candidate_regime_does_not_create_repeated_trials(monkeypatch):
    monthly = make_bars(60, "MONTH_END")
    weekly = make_bars(240, "W-FRI")
    fake = SimpleNamespace(
        tier="HIGH_CANDIDATE", direction="UPTREND", atr=1.0,
        support=10.0, score=95, efficiency_ratio=0.8,
    )
    monkeypatch.setattr(paper_trials_module, "analyze", lambda *args, **kwargs: fake)
    trials = paper_trials_module.simulate_paper_trials(monthly, weekly, mode="full")
    assert len(trials) == 1



def test_close_below_confirmed_higher_low_invalidates_bullish_structure():
    close = np.array([9.0, 11.0, 8.0, 12.0, 10.0, 13.0, 6.5])
    bars = pd.DataFrame({
        "open": close,
        "high": [10.0, 12.0, 11.0, 13.0, 12.0, 14.0, 13.0],
        "low": [8.0, 9.0, 7.0, 10.0, 9.0, 11.0, 6.0],
        "close": close,
        "volume": [1000.0] * len(close),
    }, index=pd.date_range("2024-01-05", periods=len(close), freq="W-FRI"))
    state = _structure(bars, TrendConfig(pivot_left=1, pivot_right=1))
    assert state["state"] == "BROKEN"
    assert state["broken"] is True
