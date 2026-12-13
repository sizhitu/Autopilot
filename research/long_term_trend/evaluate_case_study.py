"""Evaluate current-watchlist CSV case studies; not a broad-universe proof."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

from trading_tool.long_term_trend import TrendConfig, analyze, simulate_paper_trials, summarize_trials


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default="research_data/long_term_trend_case_study")
    parser.add_argument("--out", default="research_results/long_term_trend_case_study")
    args = parser.parse_args()
    data, out = Path(args.data), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rows, trial_frames = [], []
    for monthly_path in sorted(data.glob("*_monthly.csv")):
        symbol = monthly_path.name.removesuffix("_monthly.csv")
        weekly_path = data / f"{symbol}_weekly.csv"
        if not weekly_path.exists():
            continue
        monthly, weekly = pd.read_csv(monthly_path), pd.read_csv(weekly_path)
        cfg = TrendConfig()
        latest = analyze(monthly, weekly, config=cfg)
        trials = simulate_paper_trials(monthly, weekly, config=cfg)
        summary = summarize_trials(trials)
        rows.append({"symbol": symbol, **latest.to_dict(), **summary})
        if not trials.empty:
            trials.insert(0, "symbol", symbol)
            trial_frames.append(trials)
    if not rows:
        raise SystemExit(f"No monthly/weekly pairs found in {data}")
    pd.DataFrame(rows).to_csv(out / "symbol_summary.csv", index=False)
    if trial_frames:
        pd.concat(trial_frames, ignore_index=True).to_csv(out / "paper_trials.csv", index=False)
    report = {
        "scope": "case-study only; current watchlist and benchmarks, not survivorship-bias-free",
        "symbols_evaluated": len(rows),
        "symbol_results": rows,
        "limitations": [
            "No claim of 95% accuracy or generalized predictive validity.",
            "Pooled outcomes are not independent; overlapping events and symbols require clustered inference.",
            "No transaction costs, spread, slippage, taxes, or portfolio constraints are applied.",
            "Historical sample is selected from current symbols and therefore has survivorship/selection bias.",
            "A completed weekly signal enters at the next weekly open; weekly OHLC barrier conflicts count invalidation first.",
        ],
    }
    (out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    print(json.dumps({"output": str(out), "symbols_evaluated": len(rows),
                      "trial_events": sum(r["resolved"] + r["open"] for r in rows)}, indent=2))


if __name__ == "__main__":
    main()
