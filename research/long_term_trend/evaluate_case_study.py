"""Evaluate full, structure-only and MA-baseline sector-stratified case studies."""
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

    manifest_path = data / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    symbol_meta = manifest.get("symbols", {})
    rows, trial_frames = [], []
    for monthly_path in sorted(data.glob("*_monthly.csv")):
        symbol = monthly_path.name.removesuffix("_monthly.csv")
        weekly_path = data / f"{symbol}_weekly.csv"
        if not weekly_path.exists():
            continue
        monthly, weekly = pd.read_csv(monthly_path), pd.read_csv(weekly_path)
        meta = symbol_meta.get(symbol, {})
        sector, group = meta.get("sector", "Unclassified"), meta.get("group", "Unclassified")
        cfg = TrendConfig()
        latest = analyze(monthly, weekly, config=cfg)
        hold = buy_hold_summary(weekly)
        # Compute each as-of weekly trend snapshot once, then reuse it for all
        # three trial modes. This is a performance-only optimization: the
        # simulator still uses the identical prior-week information set.
        signal_cache = {}
        first = max(cfg.min_weekly_bars, cfg.atr_period + 2)
        for signal_end in range(first, len(weekly)):
            cutoff = pd.to_datetime(weekly.iloc[signal_end]["date"])
            monthly_slice = monthly.loc[pd.to_datetime(monthly["date"]) <= cutoff]
            if len(monthly_slice) >= cfg.min_monthly_bars:
                weekly_slice = weekly.iloc[:signal_end + 1]
                signal_cache[signal_end] = analyze(
                    monthly_slice, weekly_slice, config=cfg
                )
        for mode in ("ma_baseline", "structure_only", "full"):
            trials = simulate_paper_trials(
                monthly, weekly, config=cfg, mode=mode,
                signal_cache=signal_cache,
            )
            summary = summarize_trials(trials)
            rows.append({
                "symbol": symbol, "sector": sector, "group": group, "mode": mode,
                "latest_direction": latest.direction,
                "latest_tier": latest.tier,
                "latest_score": latest.score,
                "buy_hold_total_return": hold["total_return"],
                "buy_hold_max_drawdown": hold["max_drawdown"],
                **summary,
            })
            if not trials.empty:
                trials.insert(0, "symbol", symbol)
                trials.insert(1, "sector", sector)
                trials.insert(2, "group", group)
                trial_frames.append(trials)

    if not rows:
        raise SystemExit(f"No monthly/weekly pairs found in {data}")
    comparison = pd.DataFrame(rows)
    comparison.to_csv(out / "strategy_comparison.csv", index=False)
    combined_trials = pd.concat(trial_frames, ignore_index=True) if trial_frames else pd.DataFrame()
    if not combined_trials.empty:
        combined_trials.to_csv(out / "paper_trials.csv", index=False)

    aggregate_by_mode = {}
    for mode in ("ma_baseline", "structure_only", "full"):
        subset = combined_trials.loc[combined_trials["signal_mode"] == mode] if not combined_trials.empty else pd.DataFrame()
        aggregate_by_mode[mode] = summarize_trials(subset)

    sector_rows = []
    for sector in sorted(comparison["sector"].unique()):
        for mode in ("ma_baseline", "structure_only", "full"):
            if combined_trials.empty:
                subset = pd.DataFrame()
            else:
                subset = combined_trials.loc[
                    (combined_trials["sector"] == sector) &
                    (combined_trials["signal_mode"] == mode)
                ]
            sector_rows.append({
                "sector": sector, "mode": mode,
                "symbols_with_data": int(comparison.loc[comparison["sector"] == sector, "symbol"].nunique()),
                **summarize_trials(subset),
            })
    sector_comparison = pd.DataFrame(sector_rows)
    sector_comparison.to_csv(out / "sector_comparison.csv", index=False)

    status_counts = {}
    for item in symbol_meta.values():
        status = item.get("status", "UNKNOWN")
        status_counts[status] = status_counts.get(status, 0) + 1
    sector_coverage = {}
    for sector in sorted({item.get("sector", "Unclassified") for item in symbol_meta.values()}):
        items = [item for item in symbol_meta.values() if item.get("sector", "Unclassified") == sector]
        sector_coverage[sector] = {
            "requested": len(items),
            "ok": sum(item.get("status") == "OK" for item in items),
            "not_ok": sum(item.get("status") != "OK" for item in items),
        }

    report = {
        "scope": "sector-stratified current-listed-symbol exploratory sample; not survivorship-bias-free",
        "symbols_evaluated": int(comparison["symbol"].nunique()),
        "strategy_modes": ["ma_baseline", "structure_only", "full"],
        "aggregate_by_mode": aggregate_by_mode,
        "sector_coverage": sector_coverage,
        "collection_status_counts": status_counts,
        "sector_comparison_file": "sector_comparison.csv",
        "results": rows,
        "limitations": [
            "No claim of 95% accuracy or generalized predictive validity.",
            "2R-before-structural-invalidation success rate is an operational trial outcome, not a universal definition of trend-direction accuracy.",
            "Pooled outcomes are not independent; overlapping events and symbols require symbol/market-episode clustered inference.",
            "No transaction costs, spread, slippage, taxes, or portfolio constraints are applied.",
            "Universe membership is frozen in a curated list of currently listed symbols; it remains subject to survivorship and selection bias.",
            "Long-history mega-cap and sector constituents are not a substitute for point-in-time index membership or delisted securities.",
            "A completed weekly signal enters at the next weekly open; weekly OHLC barrier conflicts count invalidation first.",
            "Buy-and-hold is reported as a price-path benchmark; it is not directly equivalent to trial-level win rate.",
            "Sector sample sizes vary; sector-level estimates are descriptive and may be statistically weak.",
        ],
    }
    (out / "report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str), encoding="utf-8"
    )
    print(json.dumps({
        "output": str(out),
        "symbols_evaluated": int(comparison["symbol"].nunique()),
        "comparison_rows": len(rows),
        "trial_events": sum(int(r.get("resolved", 0)) + int(r.get("open", 0)) for r in rows),
        "sector_count": len(sector_coverage),
        "collection_status_counts": status_counts,
    }, indent=2))


if __name__ == "__main__":
    main()
