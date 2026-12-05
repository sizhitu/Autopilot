#!/usr/bin/env python3
"""Compare main vs PR Fibonacci decisions on real Yahoo daily OHLCV.

The OHLC adjustment intentionally mirrors trading_tool/data_fetcher.py:
adjusted close is used as close and the same adjclose/raw-close factor is
applied to open/high/low. Yahoo's chart endpoint is unofficial; provenance
and data-quality checks are included in the output.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "trading_tool"))
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; AutopilotFibValidation/1.0)"}


def load_strategy(path: Path, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load strategy module: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module.FujimotoStrategy


def fetch_history(symbol: str, years: int) -> pd.DataFrame:
    last_error = None
    for attempt in range(4):
        try:
            response = requests.get(
                YAHOO_URL.format(symbol),
                params={"range": f"{years}y", "interval": "1d", "events": "div,splits"},
                headers=HEADERS,
                timeout=30,
            )
            if response.status_code == 429:
                raise RuntimeError(f"Yahoo rate limited {symbol} (HTTP 429)")
            response.raise_for_status()
            payload = response.json()
            chart = payload.get("chart") or {}
            if chart.get("error"):
                raise RuntimeError(f"Yahoo chart error: {chart['error']}")
            results = chart.get("result") or []
            if not results:
                raise RuntimeError("Yahoo returned no chart result")
            data = results[0]
            quote = (data.get("indicators", {}).get("quote") or [{}])[0]
            raw_close = quote.get("close") or []
            adj_items = data.get("indicators", {}).get("adjclose") or []
            adj_close = (adj_items[0].get("adjclose") if adj_items else None) or raw_close
            timestamps = data.get("timestamp") or []
            rows = []
            for i, stamp in enumerate(timestamps):
                vals = [quote.get(k, [None] * len(timestamps))[i] for k in ("open", "high", "low", "close", "volume")]
                o, h, lo, c, vol = vals
                ac = adj_close[i] if i < len(adj_close) else c
                if c is None or ac is None or not np.isfinite(c) or c <= 0 or not np.isfinite(ac):
                    continue
                factor = float(ac) / float(c)
                # Match production data_fetcher: adjusted close plus proportionally adjusted OHLC.
                rows.append({
                    "date": pd.to_datetime(int(stamp), unit="s", utc=True).tz_localize(None),
                    "open": (float(o) if o is not None else float(c)) * factor,
                    "high": (float(h) if h is not None else float(c)) * factor,
                    "low": (float(lo) if lo is not None else float(c)) * factor,
                    "close": float(ac),
                    "volume": float(vol) if vol is not None else 0.0,
                })
            frame = pd.DataFrame(rows)
            if frame.empty:
                raise RuntimeError("Yahoo returned no usable OHLCV rows")
            frame = frame.sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)
            for col in ("open", "high", "low", "close", "volume"):
                frame[col] = pd.to_numeric(frame[col], errors="coerce")
            frame = frame.dropna(subset=["open", "high", "low", "close"])
            frame = frame[(frame[["open", "high", "low", "close"]] > 0).all(axis=1)]
            if len(frame) < 150:
                raise RuntimeError(f"Only {len(frame)} valid bars; need at least 150")
            bad_ohlc = (
                (frame["high"] < frame[["open", "close", "low"]].max(axis=1))
                | (frame["low"] > frame[["open", "close", "high"]].min(axis=1))
            )
            invalid_ohlc_count = int(bad_ohlc.sum())
            if invalid_ohlc_count:
                # A few vendor bars can violate OHLC ordering after corporate-action
                # adjustment; exclude those rows rather than dropping an entire ticker.
                frame = frame.loc[~bad_ohlc].reset_index(drop=True)
            frame.attrs["invalid_ohlc_dropped"] = invalid_ohlc_count
            if len(frame) < 150:
                raise RuntimeError(f"Only {len(frame)} valid OHLCV bars after quality filtering")
            return frame
        except Exception as exc:
            last_error = exc
            if attempt < 3:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"{symbol}: {last_error}")


def signal_snapshot(strategy_cls, frame: pd.DataFrame):
    strategy = strategy_cls()
    selected = []
    tested_days = 0
    confirmed_active_days = 0
    last_signature = None
    was_active = False
    for end in range(120, len(frame) - 20):
        prefix = frame.iloc[: end + 1]
        levels, *_ = strategy._calc_fibonacci(prefix, lookback=60)
        point = strategy._find_fib_buy_point(levels, float(prefix["close"].iloc[-1]))
        tested = bool(point is not None and point.tested)
        active = bool(tested and point.reacted and point.signal_date)
        if tested:
            tested_days += 1
        if active:
            confirmed_active_days += 1
            signature = (round(float(point.level), 3), str(point.signal_date), point.reaction_signal)
            if not was_active or signature != last_signature:
                selected.append({
                    "entry_idx": end,
                    "entry_date": pd.Timestamp(prefix["date"].iloc[-1]).strftime("%Y-%m-%d"),
                    "signal_date": str(point.signal_date)[:10],
                    "level": round(float(point.level), 3),
                    "signal": point.reaction_signal,
                    "entry_close": float(prefix["close"].iloc[-1]),
                    "signal_lag_bars": (
                        end - int(np.flatnonzero(
                            prefix["date"].dt.strftime("%Y-%m-%d").to_numpy()
                            == str(point.signal_date)[:10]
                        )[-1])
                        if (prefix["date"].dt.strftime("%Y-%m-%d").to_numpy()
                            == str(point.signal_date)[:10]).any()
                        else None
                    ),
                })
            last_signature = signature
            was_active = True
        else:
            last_signature = None
            was_active = False
    return selected, tested_days, confirmed_active_days


def attach_forward_metrics(events, frame, spy_regimes, cost_bps=10):
    """Signal is known after close; enter next session open and measure forward sessions."""
    enriched = []
    closes = frame["close"].to_numpy(dtype=float)
    opens = frame["open"].to_numpy(dtype=float)
    highs = frame["high"].to_numpy(dtype=float)
    lows = frame["low"].to_numpy(dtype=float)
    dates = frame["date"].dt.strftime("%Y-%m-%d").to_numpy()
    cost_pct = float(cost_bps) / 100.0
    for event in events:
        signal_idx = int(event["entry_idx"])
        execution_idx = signal_idx + 1
        row = dict(event)
        if execution_idx < len(frame):
            row["execution_date"] = str(dates[execution_idx])
            row["execution_open"] = float(opens[execution_idx])
        else:
            row["execution_date"] = None
            row["execution_open"] = None
        row["market_regime"] = spy_regimes.get(row["execution_date"], "unknown")
        for horizon in (5, 10, 20):
            end = execution_idx + horizon - 1
            if execution_idx >= len(frame) or end >= len(frame) or not np.isfinite(opens[execution_idx]) or opens[execution_idx] <= 0:
                for key in (f"price_return_{horizon}d_pct", f"return_{horizon}d_pct",
                            f"net_return_{horizon}d_pct", f"mae_{horizon}d_pct", f"mfe_{horizon}d_pct"):
                    row[key] = None
                continue
            entry = opens[execution_idx]
            future_slice = slice(execution_idx, end + 1)
            price_return = (closes[end] / entry - 1.0) * 100.0
            strategy_return = price_return
            mae = (lows[future_slice].min() / entry - 1.0) * 100.0
            mfe = (highs[future_slice].max() / entry - 1.0) * 100.0
            row[f"price_return_{horizon}d_pct"] = round(float(price_return), 4)
            row[f"return_{horizon}d_pct"] = round(float(strategy_return), 4)
            row[f"net_return_{horizon}d_pct"] = round(float(strategy_return - cost_pct), 4)
            row[f"mae_{horizon}d_pct"] = round(float(mae), 4)
            row[f"mfe_{horizon}d_pct"] = round(float(mfe), 4)
        enriched.append(row)
    return enriched


def summarize(events):
    out = {"episode_entries": len(events)}
    for horizon in (5, 10, 20):
        values = [e[f"return_{horizon}d_pct"] for e in events if e[f"return_{horizon}d_pct"] is not None]
        net_values = [e[f"net_return_{horizon}d_pct"] for e in events if e.get(f"net_return_{horizon}d_pct") is not None]
        maes = [e[f"mae_{horizon}d_pct"] for e in events if e[f"mae_{horizon}d_pct"] is not None]
        mfes = [e[f"mfe_{horizon}d_pct"] for e in events if e[f"mfe_{horizon}d_pct"] is not None]
        out[f"n_{horizon}d"] = len(values)
        out[f"mean_return_{horizon}d_pct"] = round(float(np.mean(values)), 3) if values else None
        out[f"median_return_{horizon}d_pct"] = round(float(np.median(values)), 3) if values else None
        out[f"win_rate_{horizon}d_pct"] = round(float(np.mean(np.array(values) > 0) * 100), 2) if values else None
        out[f"mean_net_return_{horizon}d_pct"] = round(float(np.mean(net_values)), 3) if net_values else None
        out[f"net_win_rate_{horizon}d_pct"] = round(float(np.mean(np.array(net_values) > 0) * 100), 2) if net_values else None
        out[f"mean_mae_{horizon}d_pct"] = round(float(np.mean(maes)), 3) if maes else None
        out[f"mean_mfe_{horizon}d_pct"] = round(float(np.mean(mfes)), 3) if mfes else None
    lags = [e["signal_lag_bars"] for e in events if e.get("signal_lag_bars") is not None]
    out["mean_signal_lag_bars"] = round(float(np.mean(lags)), 2) if lags else None
    out["median_signal_lag_bars"] = round(float(np.median(lags)), 2) if lags else None
    out["stale_confirmation_entries_gt_5_bars"] = sum(x > 5 for x in lags)
    for regime in ("bull", "bear"):
        subset = [e for e in events if e["market_regime"] == regime and e["return_10d_pct"] is not None]
        out[f"{regime}_n_10d"] = len(subset)
        out[f"{regime}_mean_return_10d_pct"] = (
            round(float(np.mean([e["return_10d_pct"] for e in subset])), 3) if subset else None
        )
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-ref", required=True)
    parser.add_argument("--symbols", default="SPY,AAPL,NVDA,TSLA,XOM,ETN,ICE,JEPI,OUST,ASTS,FLY")
    parser.add_argument("--years", type=int, default=5)
    parser.add_argument("--output", default="reports/fibonacci_real_market_validation")
    args = parser.parse_args()

    base_source = subprocess.check_output(
        ["git", "show", f"{args.base_ref}:trading_tool/strategy_engine.py"], cwd=ROOT, text=True
    )
    with tempfile.TemporaryDirectory() as temp:
        baseline_path = Path(temp) / "baseline_strategy_engine.py"
        baseline_path.write_text(base_source, encoding="utf-8")
        baseline_cls = load_strategy(baseline_path, "strategy_engine_baseline")
        candidate_cls = load_strategy(ROOT / "trading_tool" / "strategy_engine.py", "strategy_engine_candidate")

        # Broad-market regime is determined only from SPY data available at each entry date.
        symbols = [x.strip().upper() for x in args.symbols.split(",") if x.strip()]
        frames = {}
        failures = {}
        for symbol in symbols:
            try:
                frames[symbol] = fetch_history(symbol, args.years)
                print(f"DATA {symbol}: {len(frames[symbol])} daily bars, "
                      f"{frames[symbol].date.iloc[0].date()} .. {frames[symbol].date.iloc[-1].date()}")
            except Exception as exc:
                failures[symbol] = str(exc)
                print(f"DATA_ERROR {symbol}: {exc}")
            time.sleep(0.8)
        if "SPY" not in frames:
            raise RuntimeError("SPY benchmark data is mandatory; cannot classify market regime")

        spy = frames["SPY"].copy()
        spy["ma200"] = spy["close"].rolling(200, min_periods=200).mean()
        spy_regimes = {
            d.strftime("%Y-%m-%d"): ("bull" if c > m else "bear")
            for d, c, m in zip(spy["date"], spy["close"], spy["ma200"])
            if pd.notna(m)
        }

        report = {
            "provider": "Yahoo Finance chart v8 (unofficial; no API key)",
            "adjustment": "Adjusted close and proportionally adjusted OHLC, matching trading_tool/data_fetcher.py",
            "execution_assumption": "Signal after close; enter next trading session open; 5/10/20 sessions held; 10 bps round-trip cost sensitivity; no additional slippage model",
            "base_ref": args.base_ref,
            "candidate_ref": os.getenv("GITHUB_SHA", "local"),
            "years": args.years,
            "symbols_requested": symbols,
            "symbols_failed": failures,
            "results": {},
            "data_quality": {},
        }
        all_rows = []
        for symbol, frame in frames.items():
            baseline_events, baseline_tested_days, baseline_active = signal_snapshot(baseline_cls, frame)
            candidate_events, candidate_tested_days, candidate_active = signal_snapshot(candidate_cls, frame)
            baseline_events = attach_forward_metrics(baseline_events, frame, spy_regimes)
            candidate_events = attach_forward_metrics(candidate_events, frame, spy_regimes)
            report["results"][symbol] = {
                "bars": len(frame),
                "date_start": frame.date.iloc[0].strftime("%Y-%m-%d"),
                "date_end": frame.date.iloc[-1].strftime("%Y-%m-%d"),
                "baseline_tested_days": baseline_tested_days,
                "candidate_tested_days": candidate_tested_days,
                "baseline_confirmed_active_days": baseline_active,
                "candidate_confirmed_active_days": candidate_active,
                "baseline": summarize(baseline_events),
                "candidate": summarize(candidate_events),
                "baseline_events": baseline_events,
                "candidate_events": candidate_events,
            }
            report["data_quality"][symbol] = {
                "duplicate_dates": int(frame["date"].duplicated().sum()),
                "null_ohlc": int(frame[["open", "high", "low", "close"]].isna().sum().sum()),
                "invalid_ohlc_dropped": int(frame.attrs.get("invalid_ohlc_dropped", 0)),
            }
            for version, events in (("baseline", baseline_events), ("candidate", candidate_events)):
                for event in events:
                    all_rows.append({"symbol": symbol, "version": version, **event})
            b = report["results"][symbol]["baseline"]
            c = report["results"][symbol]["candidate"]
            print(
                f"COMPARE {symbol}: tested_days {baseline_tested_days}->{candidate_tested_days}; "
                f"confirmed_days {baseline_active}->{candidate_active}; "
                f"episodes {b['episode_entries']}->{c['episode_entries']}; "
                f"5d mean/win {b['mean_return_5d_pct']}%/{b['win_rate_5d_pct']}%->"
                f"{c['mean_return_5d_pct']}%/{c['win_rate_5d_pct']}%; "
                f"10d {b['mean_return_10d_pct']}%/{b['win_rate_10d_pct']}%->"
                f"{c['mean_return_10d_pct']}%/{c['win_rate_10d_pct']}%; "
                f"20d {b['mean_return_20d_pct']}%/{b['win_rate_20d_pct']}%->"
                f"{c['mean_return_20d_pct']}%/{c['win_rate_20d_pct']}%; "
                f"mean confirmation lag {b['mean_signal_lag_bars']}->{c['mean_signal_lag_bars']} bars"
            )

        for version in ("baseline", "candidate"):
            pooled = [
                event
                for result in report["results"].values()
                for event in result[f"{version}_events"]
            ]
            report[f"pooled_{version}"] = summarize(pooled)
            print(f"POOLED {version}: " + json.dumps(report[f"pooled_{version}"], ensure_ascii=False))

        output = ROOT / args.output
        output.parent.mkdir(parents=True, exist_ok=True)
        output.with_suffix(".json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        pd.DataFrame(all_rows).to_csv(output.with_suffix(".csv"), index=False)
        print(f"REPORT_JSON {output.with_suffix('.json')}")
        print(f"REPORT_CSV {output.with_suffix('.csv')}")
        if failures:
            print("WARNING: Some symbols could not be downloaded; inspect symbols_failed in report.")


if __name__ == "__main__":
    main()
