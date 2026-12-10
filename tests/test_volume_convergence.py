import numpy as np
import pandas as pd

from trading_tool.volume_convergence import analyze_volume_series, _drop_incomplete_period


def _series(upper_slope, lower_slope, n=60):
    x = np.arange(n, dtype=float)
    amp = 0.20 + ((upper_slope - lower_slope) / 2.0) * x
    center = 0.5 + ((upper_slope + lower_slope) / 2.0) * x
    y = center + amp * np.sin(2 * np.pi * x / 7.0)
    y = np.clip(y, 0.03, 0.95)
    return np.expm1(y * 4.0).tolist()


def test_volume_symmetric_convergence_is_not_price_direction():
    result = analyze_volume_series(_series(-0.003, 0.003), "W", lookback=60)
    assert result["converging"] is True
    assert result["geometry_valid"] is True
    assert result["pattern"] == "symmetrical_triangle"
    assert result["direction_bias"] == "not_inferable_from_volume"
    assert len(result["upper_line"]) == len(result["lower_line"]) == 60
    assert result["summary"] == f'{result["score"]}分'
    assert all(u > l for u, l in zip(result["upper_line"], result["lower_line"]))
    assert all(u + 1e-8 >= y for u, y in zip(result["upper_line"], result["vols"]))
    assert all(l - 1e-8 <= y for l, y in zip(result["lower_line"], result["vols"]))


def test_rising_and_falling_volume_wedges_are_distinguished_without_bull_bear_claim():
    rising = analyze_volume_series(_series(0.004, 0.010), "M", lookback=60)
    falling = analyze_volume_series(_series(-0.010, -0.004), "M", lookback=60)
    assert rising["pattern"] == "rising_wedge"
    assert falling["pattern"] == "falling_wedge"
    assert rising["direction_bias"] == falling["direction_bias"] == "not_inferable_from_volume"
    assert rising["converging"] is falling["converging"] is False
    assert rising["upper_line"] == rising["lower_line"] == []
    assert falling["upper_line"] == falling["lower_line"] == []


def test_parallel_narrowing_volume_channel_is_not_mislabelled_triangle():
    result = analyze_volume_series(_series(0.004, 0.004), "W", lookback=60)
    assert result["pattern"] == "non_convergent_channel"
    assert result["converging"] is False
    assert result["geometry_valid"] is False
    assert result["vols"] == []
    assert result["upper_line"] == []
    assert result["lower_line"] == []
    assert result["summary"] == "暂无评分"
    assert result["score"] == 0
    assert all(term not in result["summary"] for term in ("包络宽度", "斜率", "夹角"))


def test_incomplete_week_and_month_are_removed_but_completed_periods_remain():
    weekly = pd.DataFrame({"date": pd.to_datetime(["2026-11-30", "2026-12-01", "2026-12-02"])})
    assert _drop_incomplete_period(weekly, "W", pd.Timestamp("2026-12-02"), as_of_date="2026-12-02").empty
    weekly_complete = pd.DataFrame({"date": pd.to_datetime(["2026-11-30", "2026-12-04"])})
    assert len(_drop_incomplete_period(weekly_complete, "W", pd.Timestamp("2026-12-04"), as_of_date="2026-12-04")) == 2

    monthly = pd.DataFrame({"date": pd.to_datetime(["2026-12-01", "2026-12-04"])})
    assert _drop_incomplete_period(monthly, "M", pd.Timestamp("2026-12-04"), as_of_date="2026-12-04").empty
    monthly_complete = pd.DataFrame({"date": pd.to_datetime(["2026-11-02", "2026-11-30"])})
    assert len(_drop_incomplete_period(monthly_complete, "M", pd.Timestamp("2026-11-30"), as_of_date="2026-11-30")) == 2
    # Month-end on Saturday: the preceding Friday is the final weekday session.
    october_weekend_end = pd.DataFrame({"date": pd.to_datetime(["2026-10-01", "2026-10-30"])})
    assert len(_drop_incomplete_period(october_weekend_end, "M", pd.Timestamp("2026-10-30"), as_of_date="2026-10-30")) == 2


def test_insufficient_or_flat_volume_does_not_fabricate_triangle():
    assert analyze_volume_series([100] * 20, "W")["converging"] is False
    assert analyze_volume_series([100] * 20, "W")["summary"] == "暂无评分"
    assert analyze_volume_series([100, 200, 100], "W")["pattern"] == "insufficient"


def _ohlcv_frame(periods=20, price_step=2.0, volume_step=0.0):
    dates = pd.date_range("2020-01-31", periods=periods, freq="ME")
    close = np.array([100.0 + i * price_step for i in range(periods)])
    volume = np.array([1_000_000.0 * (1.0 + i * volume_step) for i in range(periods)])
    return pd.DataFrame({
        "date": dates,
        "open": close * 0.99,
        "high": close * 1.02,
        "low": close * 0.98,
        "close": close,
        "volume": volume,
    })


def test_multitimeframe_volume_price_analysis_includes_actionable_metrics():
    from trading_tool.volume_convergence import _classify_volume_price_tape

    frame = _ohlcv_frame(periods=20, price_step=2.0, volume_step=0.03)
    frame.loc[frame.index[-1], "volume"] = frame["volume"].iloc[-6:-1].mean() * 1.8
    result = _classify_volume_price_tape(frame, "M")
    assert result["label"] == "放量上行"
    assert result["bias"] == "bullish"
    assert result["relative_volume"] > 1.5
    assert result["price_change_3_pct"] > 0
    assert "上涨周期成交量占" in result["detail"]


def test_multitimeframe_analysis_produces_weekly_and_monthly_tape():
    from trading_tool.volume_convergence import compute_volume_convergence

    dates = pd.bdate_range("2023-01-02", periods=900)
    close = 100.0 * np.exp(np.linspace(0, 0.35, len(dates)))
    volume = np.full(len(dates), 1_000_000.0)
    volume[-30:] *= 1.5
    frame = pd.DataFrame({
        "date": dates,
        "open": close * 0.995,
        "high": close * 1.015,
        "low": close * 0.985,
        "close": close,
        "volume": volume,
    })
    result = compute_volume_convergence(frame)
    assert result["weekly"]["volume_price"]["label"] != "数据不足"
    assert result["monthly"]["volume_price"]["label"] != "数据不足"
    assert result["weekly_tape"]["relative_volume"] is not None
    assert result["monthly_tape"]["relative_volume"] is not None
    assert any(term in result["overall"] for term in ("周线量价", "月线量价", "周月量价"))


def test_volume_price_uses_average_daily_volume_for_unequal_period_lengths():
    from trading_tool.volume_convergence import _classify_volume_price_tape

    frame = _ohlcv_frame(periods=20, price_step=0.2, volume_step=0.0)
    frame["trading_sessions"] = 20
    frame.loc[frame.index[-1], "trading_sessions"] = 15
    frame["avg_daily_volume"] = frame["volume"] / frame["trading_sessions"]
    frame.loc[frame.index[-1], "volume"] *= 0.75
    frame.loc[frame.index[-1], "avg_daily_volume"] = 50_000.0
    result = _classify_volume_price_tape(frame, "M")
    assert result["relative_volume"] == 1.0


def test_insufficient_monthly_data_is_not_described_as_not_weak():
    from trading_tool.volume_convergence import compute_volume_convergence

    dates = pd.bdate_range("2026-01-01", periods=80)
    close = np.linspace(100, 110, len(dates))
    frame = pd.DataFrame({
        "date": dates, "open": close, "high": close * 1.01,
        "low": close * 0.99, "close": close, "volume": 100_000.0,
    })
    result = compute_volume_convergence(frame)
    if result["monthly_tape"]["code"] == "insufficient":
        assert "月线数据不足" in result["overall"]
        assert "月线尚未转弱" not in result["overall"]


def test_conflicting_short_and_long_price_horizons_are_not_single_direction():
    from trading_tool.volume_convergence import _classify_volume_price_tape

    closes = [110, 108, 106, 100, 101, 103, 105]
    frame = pd.DataFrame({
        "close": closes, "volume": [1_000_000.0] * 7,
        "high": np.array(closes) * 1.02, "low": np.array(closes) * 0.98,
    })
    result = _classify_volume_price_tape(frame, "W")
    assert result["code"] == "mixed_horizon_trend"
    assert result["bias"] == "mixed"


def test_elapsed_holiday_week_and_month_are_kept():
    weekly = pd.DataFrame({"date": pd.to_datetime(["2026-11-30", "2026-12-03"])})
    kept_week = _drop_incomplete_period(
        weekly, "W", pd.Timestamp("2026-12-03"), as_of_date="2026-12-07"
    )
    assert len(kept_week) == 2

    monthly = pd.DataFrame({"date": pd.to_datetime(["2026-10-01", "2026-10-29"])})
    kept_month = _drop_incomplete_period(
        monthly, "M", pd.Timestamp("2026-10-29"), as_of_date="2026-11-02"
    )
    assert len(kept_month) == 2


def test_resample_normalizes_daily_volume_across_different_session_counts():
    from trading_tool.volume_convergence import _resample_ohlcv

    dates = pd.to_datetime([
        "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09",
        "2026-01-12", "2026-01-13", "2026-01-14", "2026-01-15",
    ])
    frame = pd.DataFrame({
        "date": dates, "open": 10.0, "high": 11.0, "low": 9.0,
        "close": 10.0, "volume": 100_000.0,
    })
    weekly = _resample_ohlcv(frame, "W-FRI")
    assert weekly["trading_sessions"].tolist() == [5, 4]
    assert weekly["avg_daily_volume"].tolist() == [100_000.0, 100_000.0]


def test_strategy_display_preserves_unavailable_volume_score():
    from trading_tool.strategy_engine import _volume_convergence_display

    assert _volume_convergence_display({"score": 0, "summary": "暂无评分"}) == {
        "summary": "暂无评分", "score": 0
    }
    assert _volume_convergence_display({"score": 86, "summary": "86分"}) == {
        "summary": "86分", "score": 86
    }
    assert _volume_convergence_display({"score": 86}) == {
        "summary": "暂无评分", "score": 0
    }
    assert _volume_convergence_display(None) == {
        "summary": "暂无评分", "score": 0
    }


def test_volume_shape_score_is_bounded_and_exposes_internal_quality_components():
    result = analyze_volume_series(_series(-0.003, 0.003), "W", lookback=60)
    assert result["converging"] is True
    assert 0 <= result["score"] <= 100
    assert result["summary"] == f'{result["score"]}分'
    assert set(result["quality_components"]) == {
        "contraction", "slope_balance", "envelope_fit", "swing_coverage"
    }
    assert all(0 <= value <= 100 for value in result["quality_components"].values())


def test_compute_geometry_uses_average_daily_volume_not_period_totals(monkeypatch):
    from trading_tool import volume_convergence as module

    dates = pd.bdate_range(end="2026-11-30", periods=260)
    frame = pd.DataFrame({
        "date": dates,
        "open": 100.0,
        "high": 101.0,
        "low": 99.0,
        "close": 100.0,
        "volume": 100_000.0,
    })
    captured = {}
    original = module.analyze_volume_series

    def capture(volumes, timeframe="D", lookback=40):
        captured[timeframe] = list(volumes)
        return original(volumes, timeframe=timeframe, lookback=lookback)

    monkeypatch.setattr(module, "analyze_volume_series", capture)
    module.compute_volume_convergence(frame)

    assert captured["W"]
    assert captured["M"]
    assert np.allclose(captured["W"], 100_000.0)
    assert np.allclose(captured["M"], 100_000.0)


def test_volume_price_alignment_requires_same_timeframe_shapes_and_volume_confirmation():
    from trading_tool.volume_convergence import _volume_price_alignment

    both = _volume_price_alignment(
        {"converging": True},
        {"forming": True, "breakout": "up"},
        {"relative_volume": 1.4},
    )
    assert both["label"] == "量价同步收敛"
    assert both["breakout_state"] == "放量上破候选"

    quiet_breakout = _volume_price_alignment(
        {"converging": True},
        {"forming": True, "breakout": "down"},
        {"relative_volume": 1.0},
    )
    assert quiet_breakout["breakout_state"] == "下破待量能确认"

    volume_only = _volume_price_alignment(
        {"converging": True}, {"forming": False}, {"relative_volume": 1.0}
    )
    assert volume_only["label"] == "仅量能收敛"

    price_only = _volume_price_alignment(
        {"converging": False}, {"forming": True}, {"relative_volume": 1.0}
    )
    assert price_only["label"] == "仅价格收敛"


def _price_convergence_frame(kind="symmetric", periods=48):
    x = np.arange(periods, dtype=float)
    wave = np.sin(2.0 * np.pi * x / 7.0)
    if kind == "symmetric":
        high = 120.0 * np.exp(-0.003 * x + 0.012 * wave)
        low = 80.0 * np.exp(0.003 * x - 0.012 * wave)
    elif kind == "parallel":
        high = 120.0 * np.exp(0.001 * x + 0.012 * wave)
        low = 80.0 * np.exp(0.001 * x - 0.012 * wave)
    else:
        high = 120.0 * np.exp(0.002 * x + 0.012 * wave)
        low = 80.0 * np.exp(0.004 * x - 0.012 * wave)
    close = (high + low) / 2.0
    return pd.DataFrame({"high": high, "low": low, "close": close})


def test_private_price_convergence_accepts_only_true_symmetrical_contraction():
    from trading_tool.volume_convergence import _detect_price_convergence

    symmetric = _detect_price_convergence(_price_convergence_frame("symmetric"))
    assert symmetric["forming"] is True
    assert symmetric["status"] == "收敛中"
    assert symmetric["amplitude_ratio"] <= 0.92

    parallel = _detect_price_convergence(_price_convergence_frame("parallel"))
    assert parallel["forming"] is False

    wedge = _detect_price_convergence(_price_convergence_frame("wedge"))
    assert wedge["forming"] is False


def test_private_price_convergence_rejects_insufficient_or_crossed_boundaries():
    from trading_tool.volume_convergence import _detect_price_convergence

    insufficient = _detect_price_convergence(_price_convergence_frame("symmetric", periods=18))
    assert insufficient["forming"] is False
    assert insufficient["breakout"] == "none"

    frame = _price_convergence_frame("symmetric")
    frame["high"] = 100.0
    frame["low"] = 100.0
    frame["close"] = 100.0
    crossed = _detect_price_convergence(frame)
    assert crossed["forming"] is False


def test_volume_series_rejects_missing_or_invalid_bars_instead_of_compressing_time_axis():
    raw = _series(-0.003, 0.003)
    for invalid in (float("nan"), float("inf"), -100.0):
        contaminated = raw.copy()
        contaminated[19] = invalid
        result = analyze_volume_series(contaminated, "W", lookback=60)
        assert result["converging"] is False
        assert result["summary"] == "暂无评分"
        assert result["score"] == 0
        assert result["vols"] == []
        assert result["upper_line"] == []
        assert result["lower_line"] == []


def test_volume_series_lookback_is_capped_to_latest_observations():
    values = _series(-0.003, 0.003, n=80)
    full = analyze_volume_series(values, "W", lookback=36)
    tail = analyze_volume_series(values[-36:], "W", lookback=36)
    assert full["lookback"] == tail["lookback"] == 36
    assert full["pattern"] == tail["pattern"]
    assert full["score"] == tail["score"]


def test_volume_series_single_extreme_spike_never_creates_directional_bias():
    values = np.full(60, 1_000_000.0)
    values[30] = 100_000_000.0
    result = analyze_volume_series(values.tolist(), "M", lookback=60)
    assert result["direction_bias"] == "not_inferable_from_volume"
    assert 0 <= result["score"] <= 100
    if not result["converging"]:
        assert result["summary"] == "暂无评分"
        assert result["vols"] == []


def test_resample_sorts_unsorted_dates_without_mutating_input():
    from trading_tool.volume_convergence import _resample_ohlcv

    frame = pd.DataFrame({
        "date": pd.to_datetime(["2026-01-07", "2026-01-05", "2026-01-06"]),
        "open": [12.0, 10.0, 11.0],
        "high": [13.0, 11.0, 12.0],
        "low": [11.0, 9.0, 10.0],
        "close": [12.5, 10.5, 11.5],
        "volume": [100.0, 100.0, 100.0],
    })
    original = frame.copy(deep=True)
    result = _resample_ohlcv(frame, "W-FRI")
    assert len(result) == 1
    assert result.loc[0, "trading_sessions"] == 3
    assert result.loc[0, "open"] == 10.0
    assert result.loc[0, "close"] == 12.5
    pd.testing.assert_frame_equal(frame, original)


def test_drop_incomplete_period_discards_invalid_dates_and_preserves_elapsed_rows():
    frame = pd.DataFrame({"date": ["2026-11-02", "not-a-date", "2026-11-30"]})
    result = _drop_incomplete_period(
        frame, "M", pd.Timestamp("2026-11-30"), as_of_date="2026-12-02"
    )
    assert len(result) == 2
    assert pd.to_datetime(result["date"]).notna().all()


def test_volume_price_tape_handles_missing_or_degenerate_ohlc_without_nan_outputs():
    from trading_tool.volume_convergence import _classify_volume_price_tape

    frame = pd.DataFrame({
        "close": [100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0],
        "volume": [1_000_000.0] * 7,
    })
    result = _classify_volume_price_tape(frame, "W")
    assert result["code"] != "insufficient"
    assert result["close_location_pct"] == 50.0
    assert np.isfinite(result["relative_volume"])


def test_alignment_never_confirms_breakout_without_price_shape_and_volume_threshold():
    from trading_tool.volume_convergence import _volume_price_alignment

    no_price = _volume_price_alignment(
        {"converging": True}, {"forming": False, "breakout": "up"},
        {"relative_volume": 5.0},
    )
    assert no_price["breakout"] == "none"
    assert no_price["breakout_state"] == "尚未突破"

    exact_threshold = _volume_price_alignment(
        {"converging": True}, {"forming": True, "breakout": "up"},
        {"relative_volume": 1.25},
    )
    assert exact_threshold["breakout_state"] == "放量上破候选"

    below_threshold = _volume_price_alignment(
        {"converging": True}, {"forming": True, "breakout": "up"},
        {"relative_volume": 1.249},
    )
    assert below_threshold["breakout_state"] == "上破待量能确认"


def test_price_convergence_detects_latest_bar_breakouts_out_of_sample():
    from trading_tool.volume_convergence import _detect_price_convergence

    upward = _price_convergence_frame("symmetric")
    upward.loc[upward.index[-1], ["high", "low", "close"]] = [151.0, 149.0, 150.0]
    up = _detect_price_convergence(upward)
    assert up["forming"] is True
    assert up["breakout"] == "up"

    downward = _price_convergence_frame("symmetric")
    downward.loc[downward.index[-1], ["high", "low", "close"]] = [51.0, 49.0, 50.0]
    down = _detect_price_convergence(downward)
    assert down["forming"] is True
    assert down["breakout"] == "down"


def test_price_convergence_does_not_call_intrabar_wick_a_close_breakout():
    from trading_tool.volume_convergence import _detect_price_convergence

    frame = _price_convergence_frame("symmetric")
    frame.loc[frame.index[-1], "high"] = 150.0
    frame.loc[frame.index[-1], "close"] = 100.0
    frame.loc[frame.index[-1], "low"] = 99.0
    result = _detect_price_convergence(frame)
    assert result["breakout"] == "none"


def test_compute_volume_convergence_returns_consistent_schema_for_short_or_missing_data():
    from trading_tool.volume_convergence import compute_volume_convergence

    short = compute_volume_convergence(pd.DataFrame({
        "date": pd.bdate_range("2026-01-01", periods=20),
        "volume": [100_000.0] * 20,
    }))
    missing = compute_volume_convergence(None)
    for result in (short, missing):
        assert result["weekly"]["summary"] == "暂无评分"
        assert result["monthly"]["summary"] == "暂无评分"
        assert result["weekly_alignment"]["breakout_state"] == "尚未突破"
        assert result["monthly_alignment"]["breakout_state"] == "尚未突破"


def test_resample_coerces_bad_dates_and_numeric_fields_and_drops_corrupt_rows():
    from trading_tool.volume_convergence import _resample_ohlcv

    frame = pd.DataFrame({
        "date": ["2026-01-05", "bad-date", "2026-01-06", "2026-01-07"],
        "open": ["10", "11", "not-a-price", "12"],
        "high": ["11", "12", "13", "13"],
        "low": ["9", "10", "8", "11"],
        "close": ["10.5", "11.5", "9", "12.5"],
        "volume": ["100", "100", "100", "inf"],
    })
    result = _resample_ohlcv(frame, "W-FRI")
    assert result["trading_sessions"].tolist() == [1]
    assert result["volume"].tolist() == [100.0]
    assert result["avg_daily_volume"].tolist() == [100.0]


def test_resample_deduplicates_same_session_instead_of_double_counting_volume():
    from trading_tool.volume_convergence import _resample_ohlcv

    frame = pd.DataFrame({
        "date": pd.to_datetime(["2026-01-05", "2026-01-05", "2026-01-06"]),
        "open": [10.0, 10.5, 11.0],
        "high": [11.0, 12.0, 12.0],
        "low": [9.0, 10.0, 10.0],
        "close": [10.5, 11.5, 11.5],
        "volume": [100.0, 200.0, 100.0],
    })
    result = _resample_ohlcv(frame, "W-FRI")
    assert result.loc[0, "trading_sessions"] == 2
    assert result.loc[0, "volume"] == 300.0
    assert result.loc[0, "avg_daily_volume"] == 150.0


def test_analyze_volume_series_accepts_numeric_strings_and_ignores_invalid_values():
    values = [str(v) for v in _series(-0.003, 0.003)]
    values[5] = "bad"
    values[12] = "inf"
    result = analyze_volume_series(values, "W", lookback=60)
    assert 0 <= result["score"] <= 100
    assert all(np.isfinite(result[key]).all() for key in ("vols", "upper_line", "lower_line"))


def test_price_convergence_sorts_and_deduplicates_dated_bars():
    from trading_tool.volume_convergence import _detect_price_convergence

    frame = _price_convergence_frame("symmetric")
    frame["date"] = pd.date_range("2024-01-01", periods=len(frame), freq="W-FRI")
    shuffled = pd.concat([frame.iloc[10:], frame.iloc[:10]], ignore_index=True)
    result = _detect_price_convergence(shuffled)
    baseline = _detect_price_convergence(frame)
    assert result["forming"] == baseline["forming"]
    assert result["breakout"] == baseline["breakout"]


def test_price_convergence_rejects_close_outside_ohlc_range():
    from trading_tool.volume_convergence import _detect_price_convergence

    frame = _price_convergence_frame("symmetric")
    frame.loc[frame.index[-1], "close"] = frame.loc[frame.index[-1], "high"] * 1.5
    result = _detect_price_convergence(frame)
    assert result["forming"] is False
    assert result["breakout"] == "none"


def test_alignment_treats_nonfinite_relative_volume_as_no_confirmation():
    from trading_tool.volume_convergence import _volume_price_alignment

    for value in (None, float("nan"), float("inf"), -1.0):
        result = _volume_price_alignment(
            {"converging": True}, {"forming": True, "breakout": "up"},
            {"relative_volume": value},
        )
        assert result["breakout_state"] == "上破待量能确认"


def test_price_convergence_rejects_nan_candle_without_compressing_history():
    from trading_tool.volume_convergence import _detect_price_convergence

    frame = _price_convergence_frame("symmetric")
    frame.loc[frame.index[10], "high"] = np.nan
    result = _detect_price_convergence(frame)
    assert result["forming"] is False
    assert result["breakout"] == "none"



def test_price_convergence_exposes_bounded_shape_score_only_when_confirmed():
    from trading_tool.volume_convergence import _detect_price_convergence

    result = _detect_price_convergence(_price_convergence_frame("symmetric"))
    assert result["forming"] is True
    assert 0 <= result["score"] <= 100
    assert result["summary"] == f'{result["score"]}分'

    invalid = _detect_price_convergence(_price_convergence_frame("parallel"))
    assert invalid["forming"] is False
    assert invalid["score"] == 0
    assert invalid["summary"] == "暂无评分"


def test_weekly_monthly_price_score_schema_exists_when_data_is_insufficient():
    from trading_tool.volume_convergence import compute_volume_convergence

    result = compute_volume_convergence(None)
    for key in ("weekly_price", "monthly_price"):
        assert result[key]["score"] == 0
        assert result[key]["summary"] == "暂无评分"


def test_volume_convergence_panel_shows_one_score_and_conditional_reference():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "frontend" / "index.html").read_text(encoding="utf-8")
    start = source.index("function updateVolumeConvergence(vc)")
    end = source.index("function fmtSlope(v)", start)
    panel = source[start:end]

    for hidden in (
        "相对成交量", "近3期价格", "上涨周期日均量占比", "近3期均量变化",
        "上沿斜率", "下沿斜率", "包络宽度变化", "夹角",
        "价格收敛评分", "价格形态", "量价关系", "突破状态", "量价判断",
    ):
        assert hidden not in panel
    assert panel.count("成交量收敛评分") == 1
    assert "weekly_price" not in panel and "monthly_price" not in panel
    assert "hasVolumeScore" in panel
    assert "Number(d.score) >= 70" in panel
    assert "Number(d.score) >= 50" in panel
    assert "收敛较明显，关注后续放量方向" in panel
    assert "收敛质量一般，继续观察" in panel
    assert "收敛质量较弱，暂不纳入判断" in panel
    assert "referenceHtml" in panel
    assert "建议：" not in panel
    assert "参考：" not in panel
    assert "参考：" not in panel
    assert "d.score != null" in panel
