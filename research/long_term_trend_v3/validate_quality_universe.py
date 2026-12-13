"""Run V2 trend-quality diagnostics across the frozen 113-symbol universe.

This is a data-backed implementation validation, not a predictive-performance
claim. It evaluates 26- and 52-week diagnostics at repeated historical as-of
dates, records symbol coverage, and fails if fewer than 30 symbols are usable.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from trading_tool.long_term_trend.quality import analyze_trend_quality


def validate_symbol(path: Path, step_weeks: int = 13) -> tuple[list[dict], dict]:
    weekly = pd.read_csv(path)
    if "date" not in weekly:
        raise ValueError("missing date column")
    weekly["date"] = pd.to_datetime(weekly["date"], errors="coerce")
    weekly = weekly.dropna(subset=["date"]).sort_values("date").reset_index(drop=True)
    rows: list[dict] = []
    checks = 0
    for period in (26, 52):
        minimum = period + 1
        if len(weekly) < minimum:
            continue
        # Cover the full available history, not only the most recent window.
        indices = list(range(minimum, len(weekly) + 1, step_weeks))
        if not indices or indices[-1] != len(weekly):
            indices.append(len(weekly))
        for end in sorted(set(indices)):
            asof = weekly.iloc[:end].copy()
            result = analyze_trend_quality(asof, periods=period)
            checks += 1
            if result["status"] != "OK":
                raise AssertionError(f"{period}w {result['status']} at {result['as_of']}")
            if result["as_of"] != str(asof["date"].iloc[-1].date()):
                raise AssertionError("as-of date mismatch")
            if result["observed_weekly_returns"] != period:
                raise AssertionError("weekly return observation count mismatch")
            if result["range_baseline_observations"] != period:
                raise AssertionError("range baseline observation count mismatch")
            drawdown = result["drawdown_from_trailing_high"]
            elapsed = result["weeks_since_trailing_high"]
            recovery = result["recovery_from_low_since_high"]
            expansion = result["current_true_range_to_prior_median"]
            for name, value in (("drawdown", drawdown), ("recovery", recovery)):
                if value is None or not np.isfinite(float(value)):
                    raise AssertionError(f"missing/non-finite {name}")
            # A zero median true range is a valid flat-market edge case; the
            # expansion ratio is undefined rather than a failed calculation.
            if expansion is not None and (
                not np.isfinite(float(expansion)) or float(expansion) <= 0
            ):
                raise AssertionError("range expansion is invalid")
            if float(drawdown) > 1e-10:
                raise AssertionError("drawdown from trailing high is positive")
            if int(elapsed) < 0:
                raise AssertionError("negative weeks since trailing high")
            if float(recovery) < -1e-10:
                raise AssertionError("recovery from low since high is negative")
            ratio = result["close_to_close_up_down_volume_ratio"]
            if ratio is not None and (not np.isfinite(float(ratio)) or float(ratio) <= 0):
                raise AssertionError("volume participation ratio is invalid")
            rows.append({
                "symbol": path.stem.replace("_weekly", ""),
                "period_weeks": period,
                "as_of": result["as_of"],
                "drawdown_from_trailing_high": drawdown,
                "weeks_since_trailing_high": elapsed,
                "recovery_from_low_since_high": recovery,
                "close_to_close_up_down_volume_ratio": ratio,
                "up_volume_observations": result["up_volume_observations"],
                "down_volume_observations": result["down_volume_observations"],
                "current_true_range_to_prior_median": expansion,
                "range_baseline_observations": result["range_baseline_observations"],
            })
    if not rows:
        raise ValueError(f"insufficient weekly history: {len(weekly)} bars")
    return rows, {"weekly_bars": len(weekly), "checks": checks,
                  "first_date": str(weekly["date"].min().date()),
                  "last_date": str(weekly["date"].max().date())}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default="research_data/long_term_trend_case_study")
    parser.add_argument("--out", default="research_results/v2_trend_quality_universe")
    parser.add_argument("--min-symbols", type=int, default=30)
    parser.add_argument("--step-weeks", type=int, default=13)
    args = parser.parse_args()
    if args.step_weeks < 1:
        raise SystemExit("--step-weeks must be >= 1")
    data_dir, out_dir = Path(args.data), Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    files = sorted(data_dir.glob("*_weekly.csv"))
    collection_manifest_path = data_dir / "manifest.json"
    collection_manifest = (
        json.loads(collection_manifest_path.read_text(encoding="utf-8"))
        if collection_manifest_path.exists() else {}
    )
    if not files:
        raise SystemExit(f"No weekly symbol files found in {data_dir}")

    results: list[dict] = []
    manifest: dict[str, dict] = {}
    failures: dict[str, str] = {}
    for path in files:
        symbol = path.stem.replace("_weekly", "")
        try:
            rows, metadata = validate_symbol(path, step_weeks=args.step_weeks)
            results.extend(rows)
            manifest[symbol] = {"status": "OK", **metadata}
        except Exception as exc:
            failures[symbol] = str(exc)[:500]
            manifest[symbol] = {"status": "FAILED", "error": str(exc)[:500]}

    frame = pd.DataFrame(results)
    frame.to_csv(out_dir / "symbol_asof_diagnostics.csv", index=False)
    ok_symbols = [symbol for symbol, value in manifest.items() if value["status"] == "OK"]
    collection_symbols = collection_manifest.get("symbols", {})
    collection_status_counts = {}
    sector_coverage = {}
    for symbol, item in collection_symbols.items():
        status = item.get("status", "UNKNOWN")
        collection_status_counts[status] = collection_status_counts.get(status, 0) + 1
        sector = item.get("sector", "Unknown")
        bucket = sector_coverage.setdefault(
            sector, {"requested": 0, "weekly_files": 0, "validated": 0, "not_validated": 0}
        )
        bucket["requested"] += 1
        if status == "OK":
            bucket["weekly_files"] += 1
            if symbol in ok_symbols:
                bucket["validated"] += 1
        if symbol not in ok_symbols:
            bucket["not_validated"] += 1

    summary = {
        "universe_symbols_requested": collection_manifest.get("symbols_requested", len(collection_symbols) or len(files)),
        "symbols_with_weekly_files": len(files),
        "validated_symbols": len(ok_symbols),
        "failed_symbols": len(failures),
        "collection_status_counts": collection_status_counts,
        "sector_coverage": sector_coverage,
        "diagnostic_rows": int(len(frame)),
        "volume_ratio_undefined_rows": int(
            frame["close_to_close_up_down_volume_ratio"].isna().sum()
        ) if not frame.empty else 0,
        "range_expansion_undefined_rows": int(
            frame["current_true_range_to_prior_median"].isna().sum()
        ) if not frame.empty else 0,
        "asof_checks": int(manifest and sum(v.get("checks", 0) for v in manifest.values())),
        "periods_weeks": [26, 52],
        "checkpoint_spacing_weeks": args.step_weeks,
        "min_required_symbols": args.min_symbols,
        "symbols": manifest,
        "failures": failures,
        "limitations": [
            "Current-listed curated universe; survivorship and selection bias remain.",
            "This validates calculation behavior and data coverage, not forward-return predictiveness.",
            "Yahoo adjusted OHLCV availability and history length vary by symbol.",
            "Historical checkpoints span the full available history at the configured spacing; not every possible as-of date.",
        ],
    }
    (out_dir / "validation_report.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8"
    )
    print(json.dumps({
        "universe_symbols_requested": summary["universe_symbols_requested"],
        "symbols_with_weekly_files": summary["symbols_with_weekly_files"],
        "validated_symbols": summary["validated_symbols"],
        "collection_status_counts": summary["collection_status_counts"],
        "failed_symbols": summary["failed_symbols"],
        "diagnostic_rows": summary["diagnostic_rows"],
        "volume_ratio_undefined_rows": summary["volume_ratio_undefined_rows"],
        "range_expansion_undefined_rows": summary["range_expansion_undefined_rows"],
        "asof_checks": summary["asof_checks"],
        "periods_weeks": summary["periods_weeks"],
        "checkpoint_spacing_weeks": summary["checkpoint_spacing_weeks"],
        "failure_symbols": list(failures),
    }, indent=2))
    if len(ok_symbols) < args.min_symbols:
        raise SystemExit(
            f"Only {len(ok_symbols)} symbols validated; minimum is {args.min_symbols}"
        )


if __name__ == "__main__":
    main()
