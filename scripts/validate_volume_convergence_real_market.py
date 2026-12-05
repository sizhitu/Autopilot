#!/usr/bin/env python3
"""Smoke-test weekly/monthly volume geometry against recent real Yahoo OHLCV.

Yahoo chart data is an unofficial public source. This validates data-path
compatibility, completed-period handling, geometry invariants and result
stability; it is not a profitability/backtest claim or manual chart-label study.
"""
from __future__ import annotations

import json
import time
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "trading_tool"))
from volume_convergence import compute_volume_convergence

SYMBOLS = ["SPY", "QQQ", "AAPL", "NVDA", "TSLA", "CDNS", "ETN", "OUST", "ASTS", "FLY"]
URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; AutopilotVolumeValidation/1.0)"}


def fetch_daily(symbol: str, years: int = 10) -> pd.DataFrame:
    period2 = int(datetime.now(timezone.utc).timestamp())
    period1 = period2 - int(years * 365.25 * 24 * 3600)
    last_error = None
    for attempt in range(4):
        try:
            response = requests.get(
                URL.format(symbol),
                params={"period1": period1, "period2": period2, "interval": "1d", "events": "div,splits"},
                headers=HEADERS,
                timeout=30,
            )
            if response.status_code == 429:
                raise RuntimeError("Yahoo rate limited (HTTP 429)")
            response.raise_for_status()
            chart = response.json().get("chart") or {}
            if chart.get("error"):
                raise RuntimeError(str(chart["error"]))
            result = (chart.get("result") or [None])[0]
            if not result:
                raise RuntimeError("Yahoo returned no chart result")
            quote = (result.get("indicators", {}).get("quote") or [{}])[0]
            rows = []
            for i, stamp in enumerate(result.get("timestamp") or []):
                volume = (quote.get("volume") or [None] * len(result["timestamp"]))[i]
                if volume is None:
                    continue
                rows.append({
                    "date": pd.to_datetime(stamp, unit="s", utc=True).tz_convert(None),
                    "open": (quote.get("open") or [None] * len(result["timestamp"]))[i],
                    "high": (quote.get("high") or [None] * len(result["timestamp"]))[i],
                    "low": (quote.get("low") or [None] * len(result["timestamp"]))[i],
                    "close": (quote.get("close") or [None] * len(result["timestamp"]))[i],
                    "volume": volume,
                })
            frame = pd.DataFrame(rows).dropna(subset=["date", "volume"])
            if len(frame) < 250:
                raise RuntimeError(f"Insufficient daily history: {len(frame)} rows")
            return frame.sort_values("date").drop_duplicates("date").reset_index(drop=True)
        except Exception as exc:
            last_error = exc
            if attempt < 3:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"{symbol}: {last_error}")


def inspect_period(result: dict, key: str) -> dict:
    item = result[key]
    vols = np.asarray(item.get("vols") or [], dtype=float)
    upper = np.asarray(item.get("upper_line") or [], dtype=float)
    lower = np.asarray(item.get("lower_line") or [], dtype=float)
    valid = bool(item.get("geometry_valid"))
    invariant_ok = True
    if valid:
        invariant_ok = (
            len(vols) >= 12
            and len(vols) == len(upper) == len(lower)
            and bool(np.all(upper > lower))
            and bool(np.all(upper + 1e-7 >= vols))
            and bool(np.all(lower - 1e-7 <= vols))
            and bool(np.all(np.isfinite(upper)))
            and bool(np.all(np.isfinite(lower)))
        )
    return {
        "status": item.get("status"),
        "pattern": item.get("pattern"),
        "converging": bool(item.get("converging")),
        "geometry_valid": valid,
        "invariants_pass": invariant_ok,
        "bars": len(vols),
        "upper_slope": item.get("upper_slope"),
        "lower_slope": item.get("lower_slope"),
        "amplitude_ratio": item.get("amplitude_ratio"),
        "summary": item.get("summary"),
        "volume_price": item.get("volume_price"),
    }


def main() -> int:
    reports = []
    failures = []
    for symbol in SYMBOLS:
        try:
            daily = fetch_daily(symbol)
            result = compute_volume_convergence(daily)
            reports.append({
                "symbol": symbol,
                "daily_bars": len(daily),
                "first_date": str(daily["date"].iloc[0].date()),
                "last_date": str(daily["date"].iloc[-1].date()),
                "weekly": inspect_period(result, "weekly"),
                "monthly": inspect_period(result, "monthly"),
            })
            for period in ("weekly", "monthly"):
                if not reports[-1][period]["invariants_pass"]:
                    failures.append(f"{symbol} {period}: envelope invariant failure")
        except Exception as exc:
            failures.append(f"{symbol}: {type(exc).__name__}: {exc}")
        time.sleep(0.4)

    successful = len(reports)
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "source": "Yahoo Finance chart endpoint (unofficial)",
        "method": "10y daily OHLCV -> completed weekly/monthly OHLCV -> volume envelope plus relative-volume, price-trend and up/down-volume analysis",
        "symbols_requested": SYMBOLS,
        "symbols_succeeded": successful,
        "failures": failures,
        "results": reports,
        "limitations": [
            "This is a real-data integration and geometry-invariant check, not a profitability backtest.",
            "Yahoo Finance is an unofficial source; missing or rate-limited symbols are reported, not silently ignored.",
            "Volume-price labels are rule-based contextual signals, not standalone trade entries or profitability evidence.",
        ],
    }
    output = Path("reports/volume_convergence_real_market_validation.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if successful >= 6 and not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
