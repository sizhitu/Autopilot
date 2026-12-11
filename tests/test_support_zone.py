import numpy as np
import pandas as pd

from trading_tool.support_zone import detect_support_zone


def _bars(n=180):
    rng = np.random.default_rng(7)
    close = 100 + np.cumsum(rng.normal(0, 0.35, n))
    op = close + rng.normal(0, 0.12, n)
    hi = np.maximum(op, close) + 0.25
    lo = np.minimum(op, close) - 0.25
    vol = rng.integers(900, 1200, n).astype(float)
    return pd.DataFrame({"open": op, "high": hi, "low": lo, "close": close, "volume": vol})


def _demand_zone_fixture():
    rng = np.random.default_rng(1)
    close = list(100 + np.cumsum(rng.normal(0, 0.08, 105)))
    close[70], close[69], close[71] = 99.2, 100.0, 100.2
    close += [100.0, 100.05, 100.02, 100.0, 102, 104, 107, 110]
    while len(close) < 165:
        close.append(close[-1] + 0.10)
    close += [108, 105, 102, 100.4, 100.7, 102, 104, 106, 108, 110, 112, 114, 116, 118, 120]
    close = np.asarray(close[:180], dtype=float)
    op, hi, lo = close.copy(), close + 0.18, close - 0.18
    for i in range(105, 109):
        hi[i], lo[i] = 100.25, 99.75
    for i in range(109, 113):
        op[i], lo[i], hi[i] = close[i] - 0.22, close[i] - 0.27, close[i] + 0.08
    for i, value in zip(range(168, 172), [100.0, 99.9, 100.1, 100.5]):
        lo[i] = value
    volume = np.full(180, 1000.0)
    volume[109:113] = 1800
    return pd.DataFrame({
        "date": pd.date_range("2025-01-01", periods=180),
        "open": op, "high": hi, "low": lo, "close": close, "volume": volume,
    })


def test_insufficient_or_missing_data_is_inactive():
    assert detect_support_zone(_bars(40))["active"] is False
    assert detect_support_zone(pd.DataFrame({"close": [1] * 100}))["active"] is False


def test_invalid_ohlcv_is_inactive():
    df = _bars()
    df.loc[df.index[-1], "high"] = 0.1
    assert detect_support_zone(df)["active"] is False


def test_detects_volume_confirmed_demand_zone_and_retest():
    result = detect_support_zone(_demand_zone_fixture())
    assert result["active"] is True
    assert result["score"] >= 62
    assert result["lower"] < result["upper"]
    assert result["retests"] >= 1
    assert len(result["price_path"]) >= 2
    assert 0 <= result["zone_bottom"] < result["zone_top"] <= 1


def test_zone_is_not_known_before_breakout_and_is_invalidated_after_close_break():
    df = _demand_zone_fixture()
    # The base alone is not a demand zone; the departure/volume confirmation is required.
    assert detect_support_zone(df.iloc[:109].copy())["active"] is False
    result = detect_support_zone(df)
    assert result["active"] is True
    broken = df.copy()
    floor = result["lower"]
    broken.loc[broken.index[-1], ["open", "high", "low", "close"]] = [
        floor * 0.96, floor * 0.97, floor * 0.95, floor * 0.96
    ]
    assert detect_support_zone(broken)["active"] is False


def test_inactive_result_schema_is_stable():
    result = detect_support_zone(_bars())
    assert result["active"] is False
    assert result["score"] is None
    assert result["price_path"] == []
    assert result["zone_top"] is None


def test_support_score_grade_boundaries():
    from trading_tool.support_zone import support_score_grade

    assert support_score_grade(61) == "未达展示标准"
    assert support_score_grade(62) == "一般结构"
    assert support_score_grade(74) == "一般结构"
    assert support_score_grade(75) == "较强结构"
    assert support_score_grade(84) == "较强结构"
    assert support_score_grade(85) == "强结构"
    assert support_score_grade(100) == "强结构"
    assert support_score_grade(120) == "强结构"
    assert support_score_grade(-5) == "未达展示标准"
