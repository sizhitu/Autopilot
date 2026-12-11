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


def test_insufficient_or_missing_data_is_inactive():
    assert detect_support_zone(_bars(40))["active"] is False
    assert detect_support_zone(pd.DataFrame({"close": [1] * 100}))["active"] is False


def test_invalid_ohlcv_is_inactive():
    df = _bars()
    df.loc[df.index[-1], "high"] = 0.1
    assert detect_support_zone(df)["active"] is False


def test_result_schema_is_stable_when_inactive():
    result = detect_support_zone(_bars())
    assert isinstance(result["price_path"], list)
    if not result["active"]:
        assert result["score"] is None
        assert result["zone_top"] is None
