import numpy as np
import pandas as pd
import pytest

from research.long_term_trend_v3.features import (
    close_to_close_volume_participation,
    episode_forward_outcomes,
    pullback_quality,
    relative_strength,
    trend_episodes,
    trend_persistence,
)


def bars(close, high=None, low=None, volume=None):
    close = np.asarray(close, dtype=float)
    n = len(close)
    high = np.asarray(high if high is not None else close + 1, dtype=float)
    low = np.asarray(low if low is not None else close - 1, dtype=float)
    volume = np.asarray(volume if volume is not None else np.full(n, 100.0), dtype=float)
    return pd.DataFrame({
        "date": pd.date_range("2020-01-03", periods=n, freq="W-FRI"),
        "high": high, "low": low, "close": close, "volume": volume,
    })


def test_persistence_uses_close_to_close_returns_and_counts_runs():
    result = trend_persistence(bars([10, 11, 12, 11, 10, 11, 12, 13]), periods=7)
    assert result["positive_week_share"] == pytest.approx(5 / 7)
    assert result["negative_week_share"] == pytest.approx(2 / 7)
    assert result["longest_positive_run"] == 3
    assert result["longest_negative_run"] == 2


def test_persistence_returns_null_when_history_is_insufficient():
    result = trend_persistence(bars([10, 11, 12]), periods=5)
    assert result["positive_week_share"] is None
    assert result["observed_weeks"] == 2


def test_pullback_quality_measures_current_drawdown_and_duration():
    frame = bars([10, 11, 12, 11, 10, 10.5], high=[11, 12, 13, 12, 11, 11])
    result = pullback_quality(frame, periods=5, atr_periods=5)
    assert result["drawdown_from_trailing_high"] == pytest.approx(10.5 / 13 - 1)
    assert result["weeks_since_trailing_high"] == 3
    assert result["recovery_from_trailing_low"] == pytest.approx(10.5 / 9 - 1)


def test_volume_participation_uses_close_to_close_direction_not_candle_body():
    frame = bars([10, 11, 10, 12], volume=[100, 200, 300, 400])
    # Deliberately set candle bodies opposite to close-to-close direction.
    frame["open"] = [10, 12, 9, 13]
    result = close_to_close_volume_participation(frame, periods=3)
    assert result["up_down_volume_ratio"] == pytest.approx(1.0)
    assert result["volume_observations"] == 3


def test_volume_missing_or_zero_down_volume_does_not_invent_ratio():
    frame = bars([10, 11, 12], volume=[100, np.nan, 300])
    result = close_to_close_volume_participation(frame, periods=2)
    assert result["up_down_volume_ratio"] is None


def test_episode_grouping_collapses_adjacent_eligible_states():
    states = pd.DataFrame({
        "symbol": ["AAA"] * 7,
        "as_of": pd.date_range("2022-01-07", periods=7, freq="W-FRI"),
        "confirmed_phase": ["RANGE", "FORMING", "CONTINUING", "ACCELERATING", "DECELERATING", "CONTINUING", "BROKEN"],
    })
    result = trend_episodes(states)
    assert len(result) == 2
    assert result.iloc[0]["signal_count"] == 3
    assert result.iloc[0]["first_phase"] == "FORMING"
    assert result.iloc[0]["last_phase"] == "ACCELERATING"
    assert result.iloc[1]["signal_count"] == 1


def test_episode_gap_sensitivity_is_explicit():
    states = pd.DataFrame({
        "symbol": ["AAA"] * 4,
        "as_of": pd.to_datetime(["2022-01-07", "2022-01-14", "2022-01-21", "2022-01-28"]),
        "confirmed_phase": ["CONTINUING", "RANGE", "CONTINUING", "CONTINUING"],
    })
    base = trend_episodes(states, reentry_gap_weeks=0)
    merged = trend_episodes(states, reentry_gap_weeks=1)
    assert len(base) == 2
    assert len(merged) == 1


def test_episode_grouping_keeps_symbols_separate():
    states = pd.DataFrame({
        "symbol": ["AAA", "BBB", "AAA", "BBB"],
        "as_of": pd.to_datetime(["2022-01-07", "2022-01-07", "2022-01-14", "2022-01-14"]),
        "confirmed_phase": ["CONTINUING"] * 4,
    })
    result = trend_episodes(states)
    assert set(result["symbol"]) == {"AAA", "BBB"}
    assert len(result) == 2



def test_episode_outcomes_keep_only_first_weekly_snapshot_per_episode():
    rows = []
    phases = ["FORMING", "CONTINUING", "ACCELERATING", "RANGE", "CONTINUING", "CONTINUING"]
    dates = pd.date_range("2022-01-07", periods=len(phases), freq="W-FRI")
    for date, phase in zip(dates, phases):
        for horizon in (13, 26):
            rows.append({
                "symbol": "AAA",
                "signal_date": date.date().isoformat(),
                "confirmed_phase": phase,
                "horizon_weeks": horizon,
                "net_forward_return": 0.1,
            })
    result = episode_forward_outcomes(pd.DataFrame(rows))
    assert len(result) == 4
    assert result.groupby("episode_id")["horizon_weeks"].nunique().eq(2).all()
    assert set(result["signal_date"]) == {
        dates[0].date().isoformat(),
        dates[4].date().isoformat(),
    }


def test_features_are_prefix_invariant_and_do_not_use_future_bars():
    frame = bars([10, 11, 10.5, 12, 11.5, 13, 12.5, 14])
    prefix = frame.iloc[:7].copy()
    full = frame.copy()
    assert trend_persistence(prefix, periods=6) == trend_persistence(
        full.iloc[:7], periods=6
    )
    prefix_pullback = pullback_quality(prefix, periods=5, atr_periods=5)
    full_prefix_pullback = pullback_quality(full.iloc[:7], periods=5, atr_periods=5)
    assert prefix_pullback == full_prefix_pullback



def test_features_fail_closed_on_non_finite_market_data():
    frame = bars([10, 11, 12, 13, 14, 15])
    frame.loc[:, "high"] = np.nan
    frame.loc[:, "low"] = np.nan
    frame.loc[:, "close"] = np.nan
    pullback = pullback_quality(frame, periods=5, atr_periods=5)
    persistence = trend_persistence(frame, periods=5)
    assert pullback["drawdown_from_trailing_high"] is None
    assert pullback["range_to_median_range"] is None
    assert persistence["positive_week_share"] is None



def test_relative_strength_uses_only_benchmark_data_available_as_of_stock_date():
    stock = bars([10 + i for i in range(60)])
    benchmark = bars([10 + i * 0.5 for i in range(60)])
    future = bars([1000, 2000, 3000])
    future["date"] = pd.date_range("2025-01-03", periods=3, freq="W-FRI")
    extended_benchmark = pd.concat([benchmark, future], ignore_index=True)
    baseline = relative_strength(stock, benchmark, periods=(13, 26))
    extended = relative_strength(stock, extended_benchmark, periods=(13, 26))
    assert baseline == extended
    assert baseline["excess_return_13w"] is not None
    assert baseline["benchmark_coverage"] == 1.0


def test_relative_strength_reports_missing_benchmark_coverage():
    stock = bars([10 + i for i in range(10)])
    benchmark = bars([10 + i for i in range(3)])
    result = relative_strength(stock, benchmark, periods=(5,))
    assert result["benchmark_coverage"] < 1.0
    assert result["excess_return_5w"] is None



def test_duplicate_market_dates_are_rejected_not_double_counted():
    frame = bars([10, 11, 12, 13])
    frame.loc[3, "date"] = frame.loc[2, "date"]
    with pytest.raises(ValueError, match="duplicate dates"):
        trend_persistence(frame, periods=2)


def test_duplicate_symbol_week_in_episode_input_is_rejected():
    states = pd.DataFrame({
        "symbol": ["AAA", "AAA"],
        "as_of": pd.to_datetime(["2022-01-07", "2022-01-07"]),
        "confirmed_phase": ["CONTINUING", "ACCELERATING"],
    })
    with pytest.raises(ValueError, match="duplicate symbol/as_of"):
        trend_episodes(states)


def test_non_positive_close_prices_do_not_create_valid_persistence():
    frame = bars([10, 11, 0, 12, 13])
    result = trend_persistence(frame, periods=3)
    assert result["positive_week_share"] is None
    assert result["observed_weeks"] < 3


def test_missing_volume_and_no_down_volume_do_not_create_infinite_ratio():
    frame = bars([10, 11, 12, 13], volume=[100, 200, 300, 400])
    frame["volume"] = np.nan
    missing = close_to_close_volume_participation(frame, periods=3)
    assert missing["up_down_volume_ratio"] is None
    assert missing["volume_observations"] == 0
    only_up = close_to_close_volume_participation(
        bars([10, 11, 12, 13], volume=[100, 200, 300, 400]), periods=3
    )
    assert only_up["up_down_volume_ratio"] is None


def test_relative_strength_rejects_stale_benchmark_and_non_positive_prices():
    stock = bars([10 + i for i in range(10)])
    benchmark = bars([10, 11, 12])
    # Last benchmark observation is intentionally too old for the stock tail.
    result = relative_strength(stock, benchmark, periods=(5,))
    assert result["benchmark_coverage"] < 1.0
    assert result["excess_return_5w"] is None
    invalid_stock = bars([10, 11, 12, 13, 14, 0])
    aligned = bars([10, 11, 12, 13, 14, 15])
    invalid = relative_strength(invalid_stock, aligned, periods=(3,))
    assert invalid["benchmark_coverage"] < 1.0
    assert invalid["excess_return_3w"] is None


def test_empty_episode_inputs_are_safe_and_return_empty_result():
    empty = pd.DataFrame(columns=["symbol", "signal_date", "confirmed_phase", "horizon_weeks"])
    result = episode_forward_outcomes(empty)
    assert result.empty



def test_holiday_week_does_not_break_a_contiguous_trend_episode():
    states = pd.DataFrame({
        "symbol": ["AAA", "AAA"],
        "as_of": pd.to_datetime(["2022-01-07", "2022-01-13"]),
        "confirmed_phase": ["CONTINUING", "CONTINUING"],
    })
    result = trend_episodes(states)
    assert len(result) == 1
    assert result.iloc[0]["signal_count"] == 2


def test_missing_week_is_not_silently_bridged_as_a_normal_episode():
    states = pd.DataFrame({
        "symbol": ["AAA", "AAA"],
        "as_of": pd.to_datetime(["2022-01-07", "2022-01-21"]),
        "confirmed_phase": ["CONTINUING", "CONTINUING"],
    })
    result = trend_episodes(states, reentry_gap_weeks=1)
    assert len(result) == 2


def test_invalid_ohlc_bar_does_not_produce_partial_true_range():
    frame = bars([10, 11, 12, 13, 14, 15])
    frame.loc[5, "high"] = np.nan
    result = pullback_quality(frame, periods=5, atr_periods=5)
    assert result["range_to_median_range"] is None



def test_pullback_age_uses_calendar_weeks_not_only_observed_rows():
    frame = bars(
        [10, 11, 12, 11, 10, 10.5],
        high=[11, 12, 13, 12, 11, 11],
    )
    frame.loc[3:, "date"] = pd.to_datetime([
        "2020-02-07", "2020-02-14", "2020-02-21"
    ])
    result = pullback_quality(frame, periods=5, atr_periods=5)
    assert result["weeks_since_trailing_high"] == 5


def test_missing_symbol_is_rejected_in_episode_input():
    states = pd.DataFrame({
        "symbol": ["AAA", None],
        "as_of": pd.to_datetime(["2022-01-07", "2022-01-14"]),
        "confirmed_phase": ["CONTINUING", "CONTINUING"],
    })
    with pytest.raises(ValueError, match="missing symbols"):
        trend_episodes(states)



def test_matched_comparison_uses_same_episodes_and_episode_start_phase():
    from research.long_term_trend_v3.evaluate_v3 import matched_snapshot_comparison

    snapshots = pd.DataFrame({
        "partition": ["holdout", "holdout", "holdout"],
        "cost_bps_round_trip": [50.0, 50.0, 50.0],
        "horizon_weeks": [13, 13, 13],
        "symbol": ["AAA", "AAA", "AAA"],
        "signal_date": ["2022-01-07", "2022-01-14", "2022-01-21"],
        "confirmed_phase": ["CONTINUING", "ACCELERATING", "DECELERATING"],
        "net_forward_return": [0.10, -0.05, 0.20],
    })
    episodes = pd.DataFrame({
        "partition": ["holdout"],
        "cost_bps_round_trip": [50.0],
        "horizon_weeks": [13],
        "symbol": ["AAA"],
        "signal_date": ["2022-01-07"],
        "episode_end": ["2022-01-14"],
        "first_phase": ["CONTINUING"],
        "episode_id": ["AAA:2022-01-07"],
        "net_forward_return": [0.10],
    })
    result = matched_snapshot_comparison(snapshots, episodes)
    assert len(result) == 1
    row = result.iloc[0]
    assert row["episodes"] == 1
    assert row["snapshot_rows"] == 2
    assert row["first_phase"] == "CONTINUING"
    assert row["v2_snapshot_positive_rate"] == pytest.approx(0.5)
    assert row["v3_episode_positive_rate"] == pytest.approx(1.0)
    assert row["positive_rate_delta_pp"] == pytest.approx(50.0)



def test_matched_comparison_reports_symbol_cluster_uncertainty():
    from research.long_term_trend_v3.evaluate_v3 import matched_snapshot_comparison

    snapshots = pd.DataFrame({
        "partition": ["holdout"] * 4,
        "cost_bps_round_trip": [50.0] * 4,
        "horizon_weeks": [13] * 4,
        "symbol": ["AAA", "AAA", "BBB", "BBB"],
        "signal_date": ["2022-01-07", "2022-01-14", "2022-01-07", "2022-01-14"],
        "confirmed_phase": ["CONTINUING"] * 4,
        "net_forward_return": [0.10, -0.05, 0.02, 0.01],
    })
    episodes = pd.DataFrame({
        "partition": ["holdout", "holdout"],
        "cost_bps_round_trip": [50.0, 50.0],
        "horizon_weeks": [13, 13],
        "symbol": ["AAA", "BBB"],
        "signal_date": ["2022-01-07", "2022-01-07"],
        "episode_end": ["2022-01-14", "2022-01-14"],
        "first_phase": ["CONTINUING", "CONTINUING"],
        "episode_id": ["AAA:2022-01-07", "BBB:2022-01-07"],
        "net_forward_return": [0.10, 0.02],
    })
    result = matched_snapshot_comparison(snapshots, episodes)
    assert result.iloc[0]["paired_symbols"] == 2
    assert np.isfinite(result.iloc[0]["symbol_balanced_positive_rate_delta_ci_low_pp"])
    assert np.isfinite(result.iloc[0]["symbol_balanced_positive_rate_delta_ci_high_pp"])
    assert result.iloc[0]["symbol_balanced_positive_rate_delta_ci_low_pp"] <= result.iloc[0]["symbol_balanced_positive_rate_delta_pp"]
    assert result.iloc[0]["symbol_balanced_positive_rate_delta_pp"] <= result.iloc[0]["symbol_balanced_positive_rate_delta_ci_high_pp"]



def test_train_quantile_edges_are_fitted_only_from_supplied_training_values():
    from research.long_term_trend_v3.feature_ablation import (
        apply_quantile_bins, fit_train_quantile_edges,
    )

    train = pd.Series([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
    edges = fit_train_quantile_edges(train, bins=5)
    bins = apply_quantile_bins(pd.Series([1, 5, 10, 100]), edges)
    assert edges == pytest.approx([2.8, 4.6, 6.4, 8.2])
    assert bins.tolist() == ["Q1", "Q3", "Q5", "Q5"]


def test_asof_feature_ablation_ignores_all_future_stock_and_benchmark_bars():
    from research.long_term_trend_v3.feature_ablation import compute_asof_features

    close = np.linspace(30, 70, 80) + np.sin(np.arange(80)) * 2
    stock = bars(close)
    benchmark = bars(np.linspace(100, 130, 80) + np.cos(np.arange(80)))
    as_of = stock.loc[69, "date"]
    baseline = compute_asof_features(stock, benchmark, as_of)

    future_stock = pd.concat([
        stock,
        pd.DataFrame({
            "date": [as_of + pd.Timedelta(days=7)],
            "high": [10000.0], "low": [1.0], "close": [9000.0], "volume": [1e12],
        }),
    ], ignore_index=True)
    future_benchmark = pd.concat([
        benchmark,
        pd.DataFrame({
            "date": [as_of + pd.Timedelta(days=7)],
            "high": [10000.0], "low": [1.0], "close": [9000.0], "volume": [1e12],
        }),
    ], ignore_index=True)
    extended = compute_asof_features(future_stock, future_benchmark, as_of)
    assert extended == baseline



def test_asof_feature_ablation_rejects_missing_exact_stock_signal_bar():
    from research.long_term_trend_v3.feature_ablation import compute_asof_features

    stock = bars(np.linspace(20, 60, 70))
    benchmark = bars(np.linspace(100, 130, 70))
    with pytest.raises(ValueError, match="exact signal_date"):
        compute_asof_features(stock, benchmark, "2022-12-30")



def test_feature_top_bottom_comparison_uses_paired_symbols_and_cluster_bootstrap():
    from research.long_term_trend_v3.feature_ablation import compare_top_bottom

    frame = pd.DataFrame({
        "partition": ["holdout"] * 4,
        "cost_bps_round_trip": [50.0] * 4,
        "first_phase": ["CONTINUING"] * 4,
        "horizon_weeks": [13] * 4,
        "feature": ["relative_strength"] * 4,
        "feature_bin": ["Q1", "Q5", "Q1", "Q5"],
        "symbol": ["AAA", "AAA", "BBB", "BBB"],
        "net_forward_return": [-0.10, 0.10, -0.05, 0.05],
    })
    result = compare_top_bottom(frame)
    assert len(result) == 1
    row = result.iloc[0]
    assert row["paired_symbols"] == 2
    assert row["q1_bin"] == "Q1"
    assert row["top_bin"] == "Q5"
    assert row["top_bin_positive_rate"] == pytest.approx(1.0)
    assert row["symbol_balanced_positive_delta_pp"] == pytest.approx(100.0)
    assert row["symbol_balanced_positive_delta_ci_low_pp"] == pytest.approx(100.0)
    assert row["symbol_balanced_positive_delta_ci_high_pp"] == pytest.approx(100.0)



def test_missing_spy_benchmark_does_not_erase_stock_only_features():
    from research.long_term_trend_v3.feature_ablation import compute_asof_features

    stock = bars(np.linspace(30, 70, 80) + np.sin(np.arange(80)) * 2)
    result = compute_asof_features(
        stock, pd.DataFrame(columns=["date", "high", "low", "close", "volume"]),
        stock.loc[69, "date"],
    )
    assert result["positive_week_share_26w"] is not None
    assert result["up_down_volume_ratio_26w"] is not None
    assert result["excess_return_13w_vs_spy"] is None
    assert result["benchmark_coverage"] == 0.0



def test_missing_weekly_bar_is_not_counted_as_a_single_week_return():
    frame = bars(np.linspace(20, 60, 32)).drop(index=15).reset_index(drop=True)
    persistence = trend_persistence(frame, periods=26)
    volume = close_to_close_volume_participation(frame, periods=26)
    assert persistence["positive_week_share"] is None
    assert persistence["observed_weeks"] == 25
    assert volume["volume_observations"] == 25


def test_pullback_features_fail_closed_on_malformed_current_ohlc():
    frame = bars(np.linspace(20, 30, 8))
    frame.loc[7, "high"] = 10.0
    frame.loc[7, "low"] = 11.0
    frame.loc[7, "close"] = 10.5
    result = pullback_quality(frame, periods=5, atr_periods=5)
    assert result["drawdown_from_trailing_high"] is None
    assert result["weeks_since_trailing_high"] is None
    assert result["recovery_from_trailing_low"] is None


def test_relative_strength_returns_null_when_weekly_stock_bar_is_missing():
    stock = bars(np.linspace(20, 40, 20)).drop(index=17).reset_index(drop=True)
    benchmark = bars(np.linspace(100, 120, 20))
    result = relative_strength(stock, benchmark, periods=(3,))
    assert result["excess_return_3w"] is None


def test_relative_strength_supports_datetimeindex_inputs():
    stock = bars(np.linspace(20, 40, 60)).set_index("date")
    benchmark = bars(np.linspace(100, 130, 60)).set_index("date")
    result = relative_strength(stock, benchmark, periods=(13, 26))
    assert result["excess_return_13w"] is not None
    assert result["excess_return_26w"] is not None
    assert result["benchmark_coverage"] == 1.0


def test_true_range_ignores_invalid_previous_close_and_non_finite_ohlc():
    frame = bars([20, 21, 22, 23, 0, 25, 26], high=[21, 22, 23, 24, 1, 26, 27], low=[19, 20, 21, 22, -1, 24, 25])
    frame.loc[4, "high"] = 1.0
    frame.loc[4, "low"] = -1.0
    frame.loc[4, "close"] = 0.0
    result = pullback_quality(frame, periods=5, atr_periods=5)
    assert result["range_to_median_range"] == pytest.approx(1.0)

    infinite = bars(np.linspace(20, 30, 8))
    infinite.loc[7, "high"] = np.inf
    invalid = pullback_quality(infinite, periods=5, atr_periods=5)
    assert invalid["drawdown_from_trailing_high"] is None
    assert invalid["range_to_median_range"] is None


def test_invalid_market_dates_are_rejected_for_columns_and_datetimeindex():
    frame = bars([10, 11, 12, 13])
    frame.loc[2, "date"] = pd.NaT
    with pytest.raises(ValueError, match="invalid dates"):
        trend_persistence(frame, periods=2)

    indexed = bars([10, 11, 12, 13]).set_index("date")
    indexed.index = pd.DatetimeIndex([indexed.index[0], indexed.index[1], pd.NaT, indexed.index[3]])
    with pytest.raises(ValueError, match="invalid dates"):
        pullback_quality(indexed, periods=2, atr_periods=2)


def test_pullback_age_uses_most_recent_retest_of_trailing_high():
    frame = bars(
        [9, 10, 11, 12, 12, 12],
        high=[10, 11, 12, 13, 13, 13],
        low=[8, 9, 10, 11, 11, 11],
    )
    result = pullback_quality(frame, periods=5, atr_periods=5)
    assert result["weeks_since_trailing_high"] == 0


def test_discrete_feature_compares_highest_available_training_quantile_bin():
    from research.long_term_trend_v3.feature_ablation import (
        apply_quantile_bins, compare_top_bottom, fit_train_quantile_edges,
    )

    # Integer run lengths have ties and only three unique interior cut points.
    train = pd.Series([1, 1, 1, 2, 2, 2, 2, 3, 3, 3])
    edges = fit_train_quantile_edges(train, bins=5)
    bins = apply_quantile_bins(pd.Series([0, 4]), edges)
    assert len(edges) == 3
    assert bins.tolist() == ["Q1", "Q4"]

    frame = pd.DataFrame({
        "partition": ["holdout"] * 4,
        "cost_bps_round_trip": [50.0] * 4,
        "first_phase": ["CONTINUING"] * 4,
        "horizon_weeks": [13] * 4,
        "feature": ["longest_positive_run_26w"] * 4,
        "feature_bin": ["Q1", "Q4", "Q1", "Q4"],
        "symbol": ["AAA", "AAA", "BBB", "BBB"],
        "net_forward_return": [-0.10, 0.10, -0.05, 0.05],
    })
    result = compare_top_bottom(frame)
    assert len(result) == 1
    row = result.iloc[0]
    assert row["top_bin"] == "Q4"
    assert row["paired_symbols"] == 2
    assert row["symbol_balanced_positive_delta_pp"] == pytest.approx(100.0)


def test_reentry_gap_sensitivity_reports_changes_against_zero_gap():
    from research.long_term_trend_v3.reentry_sensitivity import evaluate_reentry_gaps

    dates = pd.date_range("2022-01-07", periods=3, freq="W-FRI")
    outcomes = pd.DataFrame({
        "symbol": ["AAA"] * 3,
        "signal_date": [date.date().isoformat() for date in dates],
        "confirmed_phase": ["CONTINUING", "RANGE", "CONTINUING"],
        "partition": ["holdout"] * 3,
        "cost_bps_round_trip": [50.0] * 3,
        "horizon_weeks": [13] * 3,
        "net_forward_return": [0.10, -0.20, 0.05],
        "max_adverse_excursion": [-0.10, -0.25, -0.12],
        "max_favorable_excursion": [0.15, 0.05, 0.10],
    })
    result = evaluate_reentry_gaps(outcomes, gaps=(0, 1))
    base = result.loc[result.reentry_gap_weeks == 0].iloc[0]
    merged = result.loc[result.reentry_gap_weeks == 1].iloc[0]
    assert base["episodes"] == 2
    assert merged["episodes"] == 1
    assert merged["episode_count_delta"] == -1
    assert merged["positive_rate_delta_pp"] == pytest.approx(0.0)


def test_grouped_ablation_trains_on_train_only_and_evaluates_chronological_partitions():
    from research.long_term_trend_v3.grouped_ablation import run_grouped_ablation

    outcome_rows = []
    feature_rows = []
    for partition, start in (("train", 0), ("validation", 100), ("holdout", 200)):
        for i in range(30):
            symbol = f"S{i % 10:02d}"
            signal_date = (pd.Timestamp("2010-01-01") + pd.Timedelta(days=start + i)).date().isoformat()
            positive = i % 2 == 0
            outcome_rows.append({
                "symbol": symbol, "signal_date": signal_date,
                "partition": partition, "first_phase": "CONTINUING" if i % 3 else "FORMING",
                "cost_bps_round_trip": 50.0, "horizon_weeks": 13,
                "net_forward_return": 0.03 if positive else -0.02,
            })
            feature_rows.append({
                "symbol": symbol, "signal_date": signal_date,
                "partition": partition, "first_phase": "CONTINUING" if i % 3 else "FORMING",
                "monthly_return_3m": 0.1 if positive else -0.1,
                "monthly_return_6m": 0.2 if positive else -0.2,
                "monthly_return_12m": 0.3 if positive else -0.3,
                "weekly_der_13w": 0.5 if positive else -0.5,
                "weekly_der_26w": 0.4 if positive else -0.4,
                "ma_baseline_eligible": float(positive),
                "positive_week_share_26w": 0.7 if positive else 0.3,
                "negative_week_share_26w": 0.3 if positive else 0.7,
                "longest_positive_run_26w": 8 if positive else 2,
                "drawdown_from_trailing_high_26w": -0.02 if positive else -0.2,
                "weeks_since_trailing_high_26w": 1 if positive else 20,
                "recovery_from_trailing_low_26w": 0.2 if positive else 0.01,
                "range_to_median_range_26w": 1.0,
                "up_down_volume_ratio_26w": 1.2 if positive else 0.8,
                "excess_return_13w_vs_spy": 0.1 if positive else -0.1,
                "excess_return_26w_vs_spy": 0.2 if positive else -0.2,
                "excess_return_52w_vs_spy": 0.3 if positive else -0.3,
            })
    result = run_grouped_ablation(
        pd.DataFrame(outcome_rows), pd.DataFrame(feature_rows), horizons=(13,)
    )
    assert len(result) == 10
    assert set(result["partition"]) == {"validation", "holdout"}
    assert set(result["feature_group"]) == {
        "v2_price_only", "v2_plus_persistence", "v2_plus_pullback",
        "v2_plus_corrected_volume", "combined_v3_quality",
    }
    assert result["brier_score"].notna().all()
