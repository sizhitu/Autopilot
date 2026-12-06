"""Regression tests for avoiding redundant stock-advice history fetches."""

import asyncio
from pathlib import Path
import sys

import pandas as pd


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "trading_tool"))


def _patch_stock_advice_dependencies(monkeypatch, web_app, watchlist):
    monkeypatch.setattr(watchlist, "_short_composite_level", lambda score: "正常")
    monkeypatch.setattr(web_app.cache, "append_position_advice", lambda *args, **kwargs: None)
    monkeypatch.setattr(web_app.cache, "get_position_advice", lambda *args, **kwargs: [])


def test_stock_advice_skips_price_fetch_when_official_short_history_is_empty(monkeypatch):
    import web_app
    import watchlist

    _patch_stock_advice_dependencies(monkeypatch, web_app, watchlist)
    monkeypatch.setattr(watchlist, "_get_cached_short", lambda symbol: {
        "status": "ok",
        "composite": 0.55,
        "days_to_cover": 2.0,
        "history": [],
        "source": "FINRA",
    })
    calls = []
    monkeypatch.setattr(web_app, "_fetch_for_advice", lambda symbol: calls.append(symbol))

    result = asyncio.run(web_app.stock_position_advice(symbol="XYZ"))

    assert result["success"] is True
    assert calls == []


def test_stock_advice_reuses_history_fetched_for_short_interest_alignment(monkeypatch):
    import web_app
    import watchlist

    _patch_stock_advice_dependencies(monkeypatch, web_app, watchlist)
    history = pd.DataFrame({
        "date": pd.date_range("2026-01-01", periods=60, freq="D"),
        "close": [100 + i for i in range(60)],
        "volume": [1000 + i * 10 for i in range(60)],
    })
    short_history = [{
        "date": history["date"].iloc[-10].strftime("%Y-%m-%d"),
        "short_interest": 100000,
        "days_to_cover": 2.0,
    }]
    monkeypatch.setattr(watchlist, "_get_cached_short", lambda symbol: {
        "status": "ok",
        "composite": None,
        "days_to_cover": 2.0,
        "history": short_history,
        "source": "FINRA",
    })
    calls = []

    def fetch_history(symbol):
        calls.append(symbol)
        return history.copy()

    monkeypatch.setattr(web_app, "_fetch_for_advice", fetch_history)
    monkeypatch.setattr(web_app, "_compute_crowding_from_df", lambda df: {
        "percentile": 55.0,
        "level": "正常",
        "speed": "",
        "speed_chg": None,
        "divergence": "",
        "price_chg": None,
        "advice": "",
        "reason": "test",
        "close": float(df["close"].iloc[-1]),
        "volume": float(df["volume"].iloc[-1]),
        "avg_volume_20": 1500.0,
    })
    monkeypatch.setattr(web_app, "_build_volume_crowding_history", lambda df, limit=60: [])

    result = asyncio.run(web_app.stock_position_advice(symbol="XYZ"))

    assert result["success"] is True
    assert result["current"]["metric_type"] == "volume_percentile"
    assert calls == ["XYZ"]
