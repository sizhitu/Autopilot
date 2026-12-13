"""Collect a reproducible *case-study* sample using the repository's existing data source.

This is not a survivorship-bias-free universe and must not be used to claim 95%
generalized precision. It only prepares user-watchlist/benchmark case studies.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "trading_tool"))
from data_fetcher import DataFetcher  # noqa: E402

SYMBOLS = ["ASTS", "OUST", "ETN", "FCX", "ICE", "ISRG", "CEG", "GOOGL", "SPY", "QQQ"]
AGG = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}


def completed_period_bars(daily: pd.DataFrame, rule) -> pd.DataFrame:
    frame = daily.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame = frame.dropna(subset=["date"]).sort_values("date").set_index("date")
    frame = frame[["open", "high", "low", "close", "volume"]].apply(pd.to_numeric, errors="coerce").dropna()
    result = frame.resample(rule, label="right", closed="right").agg(AGG).dropna()
    # Conservative: only retain periods whose calendar end is no later than
    # the last available daily bar. Holiday-shortened weeks may be omitted.
    last_daily_date = frame.index.max()
    result = result.loc[result.index <= last_daily_date]
    result.index.name = "date"
    return result.reset_index()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="research_data/long_term_trend_case_study")
    parser.add_argument("--days", type=int, default=3500)
    args = parser.parse_args()
    if args.days < 1200:
        raise SystemExit("--days must be >= 1200 to cover long-term monthly/weekly history")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    fetcher = DataFetcher()
    manifest = {
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "provider": "Autopilot DataFetcher (Yahoo Finance primary; configured fallbacks)",
        "requested_daily_bars": args.days,
        "universe_type": "current user-watchlist and benchmark case studies; survivorship-biased",
        "symbols": {},
    }
    for symbol in SYMBOLS:
        try:
            daily = fetcher.fetch_us_stock(symbol, days=args.days)
            if daily is None or len(daily) < 500:
                manifest["symbols"][symbol] = {"status": "SKIPPED", "rows": 0 if daily is None else len(daily)}
                continue
            daily = daily[["date", "open", "high", "low", "close", "volume"]].copy()
            weekly = completed_period_bars(daily, "W-FRI")
            monthly = completed_period_bars(daily, pd.offsets.MonthEnd())
            if len(weekly) < 52 or len(monthly) < 24:
                manifest["symbols"][symbol] = {"status": "INSUFFICIENT_HISTORY", "daily": len(daily),
                                               "weekly": len(weekly), "monthly": len(monthly)}
                continue
            daily.to_csv(out / f"{symbol}_daily.csv", index=False)
            weekly.to_csv(out / f"{symbol}_weekly.csv", index=False)
            monthly.to_csv(out / f"{symbol}_monthly.csv", index=False)
            manifest["symbols"][symbol] = {
                "status": "OK", "daily": len(daily), "weekly": len(weekly), "monthly": len(monthly),
                "first_date": str(pd.to_datetime(daily["date"]).min().date()),
                "last_date": str(pd.to_datetime(daily["date"]).max().date()),
                "source": str((getattr(daily, "attrs", {}) or {}).get("source", "DataFetcher; source field unavailable")),
            }
        except Exception as exc:
            manifest["symbols"][symbol] = {"status": "ERROR", "error": str(exc)[:500]}
        time.sleep(1.0)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    ok = sum(v.get("status") == "OK" for v in manifest["symbols"].values())
    print(json.dumps({"output": str(out), "successful_symbols": ok, "manifest": manifest}, indent=2))
    if ok == 0:
        raise SystemExit("No symbols produced sufficient history")


if __name__ == "__main__":
    main()
