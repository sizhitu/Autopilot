import numpy as np
import pandas as pd

from trading_tool.long_term_trend.engine import TrendConfig
from research.long_term_trend_v2.evaluate_v2 import _build_state_cache, _json_safe, _symbol_cluster_interval
from trading_tool.long_term_trend.engine_v2 import (
    analyze_v2, directional_efficiency_ratio, forward_outcomes,
    summarize_forward_outcomes, walk_forward_states,
)


def make_bars(n, freq, trend=0.8, phase=0.75):
    idx = pd.date_range("2000-01-01", periods=n, freq=pd.offsets.MonthEnd() if freq == "M" else freq)
    t = np.arange(n, dtype=float)
    close = 30 + trend * t + 1.4 * np.sin(t * phase)
    open_ = close - 0.25 * np.cos(t)
    high = np.maximum(open_, close) + 0.8
    low = np.minimum(open_, close) - 0.8
    volume = 1_000_000 + np.where(close >= open_, 250_000, 0) + (t % 7) * 1000
    return pd.DataFrame({"date": idx, "open": open_, "high": high, "low": low, "close": close, "volume": volume})


def test_directional_efficiency_preserves_sign():
    up = pd.Series(np.arange(30, dtype=float))
    down = pd.Series(np.arange(30, dtype=float)[::-1])
    assert directional_efficiency_ratio(up, 13) > 0
    assert directional_efficiency_ratio(down, 13) < 0


def test_v2_uses_only_completed_monthly_and_weekly_bars():
    monthly = make_bars(60, "M")
    weekly = make_bars(260, "W-FRI")
    cutoff = weekly.iloc[:180]
    asof_monthly = monthly.loc[monthly["date"] <= cutoff["date"].max()]
    a = analyze_v2(monthly, cutoff)
    b = analyze_v2(asof_monthly, cutoff)
    assert a == b
    assert a["as_of"] == str(pd.Timestamp(cutoff["date"].max()).date())


def test_v2_phase_is_from_declared_state_set():
    result = analyze_v2(make_bars(60, "M"), make_bars(260, "W-FRI"))
    assert result["phase"] in {"FORMING", "CONTINUING", "ACCELERATING", "DECELERATING", "RANGE", "BROKEN"}


def test_walk_forward_state_confirmation_and_chronology():
    monthly = make_bars(60, "M")
    weekly = make_bars(260, "W-FRI")
    states = walk_forward_states(monthly, weekly, confirm_weeks=2)
    assert not states.empty
    assert states["as_of"].is_monotonic_increasing
    assert (pd.to_datetime(states["as_of"]) <= weekly["date"].max()).all()
    assert set(states["confirmed_phase"]).issubset({"FORMING", "CONTINUING", "ACCELERATING", "DECELERATING", "RANGE", "BROKEN", "UNCONFIRMED"})


def test_forward_outcomes_start_after_signal_and_include_costs():
    monthly = make_bars(72, "M")
    weekly = make_bars(300, "W-FRI")
    cfg = TrendConfig(min_monthly_bars=24, min_weekly_bars=52)
    result = forward_outcomes(monthly, weekly, horizons=(13, 26), cost_bps_round_trip=50, config=cfg)
    assert not result.empty
    assert (pd.to_datetime(result["entry_date"]) > pd.to_datetime(result["signal_date"])).all()
    assert np.allclose(result["net_forward_return"], result["gross_forward_return"] - 0.005)
    assert set(result["horizon_weeks"]) == {13, 26}


def test_forward_summary_reports_distribution_not_probability_calibration():
    outcomes = pd.DataFrame({
        "phase": ["CONTINUING", "CONTINUING", "RANGE"],
        "horizon_weeks": [13, 13, 13],
        "net_forward_return": [0.10, -0.05, 0.01],
        "max_adverse_excursion": [-0.08, -0.12, -0.04],
        "max_favorable_excursion": [0.14, 0.06, 0.05],
        "symbol": ["AAA", "BBB", "CCC"],
    })
    summary = summarize_forward_outcomes(outcomes)
    assert set(summary["phase"]) == {"CONTINUING", "RANGE"}
    cont = summary.loc[summary["phase"] == "CONTINUING"].iloc[0]
    assert cont["events"] == 2
    assert cont["symbols"] == 2
    assert cont["positive_net_rate"] == 0.5



def test_weekly_structure_damage_does_not_override_intact_monthly_trend(monkeypatch):
    import trading_tool.long_term_trend.engine_v2 as engine_v2

    monthly = make_bars(60, "M")
    weekly = make_bars(260, "W-FRI")

    def fake_structure(frame, config):
        return {"state": "BROKEN" if len(frame) > 100 else "BULLISH"}

    monkeypatch.setattr(engine_v2, "_structure", fake_structure)
    result = engine_v2.analyze_v2(monthly, weekly)
    assert result["phase"] == "DECELERATING"
    assert "月线未确认破坏" in " ".join(result["evidence"])



def test_cached_walk_forward_states_preserve_forward_outcomes():
    monthly = make_bars(72, "M")
    weekly = make_bars(300, "W-FRI")
    states = walk_forward_states(monthly, weekly, confirm_weeks=2)
    cache = {row["as_of"]: row for row in states.to_dict(orient="records")}
    baseline = forward_outcomes(monthly, weekly, horizons=(13, 26), cost_bps_round_trip=0)
    cached = forward_outcomes(
        monthly, weekly, horizons=(13, 26), cost_bps_round_trip=0,
        state_cache=cache,
    )
    # Cache adds the independently confirmed label; all raw features and
    # forward labels must still match the uncached raw-only calculation.
    pd.testing.assert_frame_equal(
        cached.drop(columns=["confirmed_phase"]),
        baseline.drop(columns=["confirmed_phase"]),
    )
    assert "confirmed_phase" in cached.columns



def test_evaluator_cache_keeps_all_forward_feature_fields():
    monthly = make_bars(72, "M")
    weekly = make_bars(300, "W-FRI")
    states = walk_forward_states(monthly, weekly, confirm_weeks=2)
    cache = _build_state_cache(states)
    first = next(iter(cache.values()))
    required = {
        "phase", "direction", "ma_baseline_eligible",
        "monthly_return_3m", "monthly_return_6m", "monthly_return_12m",
        "weekly_der_13w", "weekly_der_26w", "volume_participation_26w",
    }
    assert required.issubset(first)
    outcomes = forward_outcomes(
        monthly, weekly, horizons=(13,), cost_bps_round_trip=0,
        state_cache=cache,
    )
    assert not outcomes.empty



def test_symbol_cluster_bootstrap_is_deterministic_and_uses_symbol_means():
    low1, high1 = _symbol_cluster_interval([0.10, 0.20, -0.05], n_boot=500, seed=7)
    low2, high2 = _symbol_cluster_interval([0.10, 0.20, -0.05], n_boot=500, seed=7)
    assert low1 == low2
    assert high1 == high2
    assert low1 <= np.mean([0.10, 0.20, -0.05]) <= high1
    assert _symbol_cluster_interval([0.1], n_boot=500, seed=7) == (None, None)


def test_forward_outcomes_preserve_raw_and_confirmed_phase_separately():
    monthly = make_bars(72, "M")
    weekly = make_bars(300, "W-FRI")
    states = walk_forward_states(monthly, weekly, confirm_weeks=2)
    cache = {row["as_of"]: row for row in states.to_dict(orient="records")}
    first_date = next(iter(cache))
    cache[first_date] = {**cache[first_date], "confirmed_phase": "RANGE"}
    outcomes = forward_outcomes(
        monthly, weekly, horizons=(13,), cost_bps_round_trip=0,
        state_cache=cache,
    )
    first = outcomes.loc[outcomes["signal_date"] == first_date].iloc[0]
    assert first["raw_phase"] == first["phase"]
    assert first["confirmed_phase"] == "RANGE"
    assert first["raw_phase"] != first["confirmed_phase"]


def test_confirmation_transition_diagnostics_measure_lag_and_immediate_break():
    from research.long_term_trend_v2.evaluate_v2 import _confirmation_transition_diagnostics

    states = pd.DataFrame({
        "as_of": ["2020-01-03", "2020-01-10", "2020-01-17", "2020-01-24"],
        "raw_phase": ["RANGE", "CONTINUING", "CONTINUING", "BROKEN"],
        "confirmed_phase": ["RANGE", "RANGE", "CONTINUING", "BROKEN"],
    })
    result = _confirmation_transition_diagnostics(states, "AAA")
    continuing = result.loc[result["to_phase"] == "CONTINUING"].iloc[0]
    broken = result.loc[result["to_phase"] == "BROKEN"].iloc[0]
    assert continuing["raw_first_seen_date"] == "2020-01-10"
    assert continuing["confirmed_date"] == "2020-01-17"
    assert continuing["confirmation_lag_weeks"] == 1.0
    assert bool(broken["immediate_break"])
    assert broken["confirmation_lag_weeks"] == 0.0



def test_json_safe_converts_non_finite_values_to_null_recursively():
    import json

    payload = {"finite": 0.0, "nan": float("nan"), "nested": [float("inf"), -float("inf"), 2.5]}
    safe = _json_safe(payload)
    assert safe == {"finite": 0.0, "nan": None, "nested": [None, None, 2.5]}
    assert json.loads(json.dumps(safe, allow_nan=False)) == safe
