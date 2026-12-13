"""Evaluate full, structure-only and MA-baseline case studies."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

from trading_tool.long_term_trend import TrendConfig, analyze, simulate_paper_trials, summarize_trials


def buy_hold_summary(weekly: pd.DataFrame) -> dict:
    close = pd.to_numeric(weekly["close"], errors="coerce").dropna()
    if len(close) < 2:
        return {"total_return": None, "max_drawdown": None}
    equity = close / float(close.iloc[0])
    drawdown = equity / equity.cummax() - 1.0
    return {
        "total_return": float(equity.iloc[-1] - 1.0),
        "max_drawdown": float(drawdown.min()),
    }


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
        hold = buy_hold_summary(weekly)
        for mode in ("ma_baseline", "structure_only", "full"):
            trials = simulate_paper_trials(monthly, weekly, config=cfg, mode=mode)
            summary = summarize_trials(trials)
            rows.append({
                "symbol": symbol, "mode": mode,
                "latest_direction": latest.direction,
                "latest_tier": latest.tier,
                "latest_score": latest.score,
                "buy_hold_total_return": hold["total_return"],
                "buy_hold_max_drawdown": hold["max_drawdown"],
                **summary,
            })
            if not trials.empty:
                trials.insert(0, "symbol", symbol)
                trial_frames.append(trials)
    if not rows:
        raise SystemExit(f"No monthly/weekly pairs found in {data}")
    pd.DataFrame(rows).to_csv(out / "strategy_comparison.csv", index=False)
    combined_trials = pd.concat(trial_frames, ignore_index=True) if trial_frames else pd.DataFrame()
    if not combined_trials.empty:
        combined_trials.to_csv(out / "paper_trials.csv", index=False)
    aggregate_by_mode = {}
    for mode in ("ma_baseline", "structure_only", "full"):
        subset = combined_trials.loc[combined_trials["signal_mode"] == mode] if not combined_trials.empty else pd.DataFrame()
        aggregate_by_mode[mode] = summarize_trials(subset)
    report = {
        "scope": "case-study only; current watchlist and benchmarks, not survivorship-bias-free",
        "symbols_evaluated": len({r["symbol"] for r in rows}),
        "strategy_modes": ["ma_baseline", "structure_only", "full"],
        "aggregate_by_mode": aggregate_by_mode,
        "results": rows,
        "limitations": [
            "No claim of 95% accuracy or generalized predictive validity.",
            "2R-before-structural-invalidation success rate is an operational trial outcome, not a universal definition of trend-direction accuracy.",
            "Pooled outcomes are not independent; overlapping events and symbols require clustered inference.",
            "No transaction costs, spread, slippage, taxes, or portfolio constraints are applied.",
            "Historical sample is selected from current symbols and therefore has survivorship/selection bias.",
            "A completed weekly signal enters at the next weekly open; weekly OHLC barrier conflicts count invalidation first.",
            "Buy-and-hold is reported as a price-path benchmark; it is not directly equivalent to trial-level win rate.",
        ],
    }
    (out / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    print(json.dumps({
        "output": str(out),
        "symbols_evaluated": len({r["symbol"] for r in rows}),
        "comparison_rows": len(rows),
        "trial_events": sum(r["resolved"] + r["open"] for r in rows),
    }, indent=2))


if __name__ == "__main__":
    main()
