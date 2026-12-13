import numpy as np
import pandas as pd

from trading_tool.volume_profile import compute_volume_profile


def _bars(n=60):
    dates = pd.date_range("2025-01-01", periods=n, freq="B")
    base = np.linspace(20, 30, n)
    return pd.DataFrame({
        "date": dates,
        "open": base - 0.2,
        "high": base + 0.8,
        "low": base - 0.8,
        "close": base + 0.2,
        "volume": np.full(n, 1000.0),
    })


def test_profile_conserves_total_volume_and_returns_70_90_value_areas():
    df = _bars()
    result = compute_volume_profile(df)
    assert result["status"] == "ok"
    assert len(result["bins"]) == 48
    assert np.isclose(sum(x["volume"] for x in result["bins"]), df["volume"].sum())
    a70, a90 = result["value_areas"]["70"], result["value_areas"]["90"]
    assert a70["val"] <= a70["poc"] <= a70["vah"]
    assert a90["val"] <= a70["val"]
    assert a90["vah"] >= a70["vah"]
    assert a70["included_volume_pct"] >= 70
    assert a90["included_volume_pct"] >= 90


def test_high_volume_price_cluster_moves_poc_toward_cluster():
    df = _bars(80)
    df.loc[40:59, ["low", "high", "open", "close"]] = [24.0, 24.5, 24.1, 24.4]
    df.loc[40:59, "volume"] = 10000
    result = compute_volume_profile(df)
    assert result["status"] == "ok"
    assert 24.0 <= result["poc"] <= 24.5


def test_invalid_ohlcv_is_rejected_instead_of_silently_compressed():
    df = _bars()
    df.loc[10, "high"] = np.nan
    result = compute_volume_profile(df)
    assert result["status"] == "insufficient"
    assert "缺失" in result["reason"]


def test_zero_range_and_zero_volume_rows_are_handled_without_losing_volume():
    df = _bars()
    df.loc[0, ["low", "high", "open", "close"]] = [25.0, 25.0, 25.0, 25.0]
    df.loc[0, "volume"] = 5000
    df.loc[1, "volume"] = 0
    result = compute_volume_profile(df)
    assert result["status"] == "ok"
    assert np.isclose(sum(x["volume"] for x in result["bins"]), df["volume"].sum())


def test_short_history_and_invalid_price_range_return_empty_schema():
    assert compute_volume_profile(_bars(10))["status"] == "insufficient"
    df = _bars()
    df["high"] = df["low"]
    df["close"] = df["low"]
    assert compute_volume_profile(df)["status"] == "insufficient"
