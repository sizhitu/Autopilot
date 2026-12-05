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
    assert result["pattern"] == "symmetrical_triangle"
    assert result["direction_bias"] == "not_inferable_from_volume"
    assert len(result["upper_line"]) == len(result["lower_line"]) == 60
    assert all(u > l for u, l in zip(result["upper_line"], result["lower_line"]))
    assert all(u + 1e-8 >= y for u, y in zip(result["upper_line"], result["vols"]))
    assert all(l - 1e-8 <= y for l, y in zip(result["lower_line"], result["vols"]))


def test_rising_and_falling_volume_wedges_are_distinguished_without_bull_bear_claim():
    rising = analyze_volume_series(_series(0.004, 0.010), "M", lookback=60)
    falling = analyze_volume_series(_series(-0.010, -0.004), "M", lookback=60)
    assert rising["pattern"] == "rising_wedge"
    assert falling["pattern"] == "falling_wedge"
    assert rising["direction_bias"] == falling["direction_bias"] == "not_inferable_from_volume"


def test_parallel_narrowing_volume_channel_is_not_mislabelled_triangle():
    result = analyze_volume_series(_series(0.004, 0.004), "W", lookback=60)
    assert result["pattern"] == "non_convergent_channel"
    assert result["converging"] is False


def test_incomplete_week_and_month_are_removed_but_completed_periods_remain():
    weekly = pd.DataFrame({"date": pd.to_datetime(["2026-11-30", "2026-12-01", "2026-12-02"])})
    assert _drop_incomplete_period(weekly, "W", pd.Timestamp("2026-12-02")).empty
    weekly_complete = pd.DataFrame({"date": pd.to_datetime(["2026-11-30", "2026-12-04"])})
    assert len(_drop_incomplete_period(weekly_complete, "W", pd.Timestamp("2026-12-04"))) == 2

    monthly = pd.DataFrame({"date": pd.to_datetime(["2026-12-01", "2026-12-04"])})
    assert _drop_incomplete_period(monthly, "M", pd.Timestamp("2026-12-04")).empty
    monthly_complete = pd.DataFrame({"date": pd.to_datetime(["2026-11-02", "2026-11-30"])})
    assert len(_drop_incomplete_period(monthly_complete, "M", pd.Timestamp("2026-11-30"))) == 2
    # Month-end on Saturday: the preceding Friday is the final weekday session.
    october_weekend_end = pd.DataFrame({"date": pd.to_datetime(["2026-10-01", "2026-10-30"])})
    assert len(_drop_incomplete_period(october_weekend_end, "M", pd.Timestamp("2026-10-30"))) == 2


def test_insufficient_or_flat_volume_does_not_fabricate_triangle():
    assert analyze_volume_series([100] * 20, "W")["converging"] is False
    assert analyze_volume_series([100, 200, 100], "W")["pattern"] == "insufficient"
