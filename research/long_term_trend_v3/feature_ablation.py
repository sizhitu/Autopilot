"""Point-in-time V3 feature ablation on distinct trend episodes.

This is a descriptive, train-quantile-binned study. It does not fit a model,
optimize thresholds on validation/holdout, or simulate a portfolio.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

from research.long_term_trend_v3.features import (
    close_to_close_volume_participation,
    pullback_quality,
    relative_strength,
    trend_persistence,
)

FEATURES = (
    "positive_week_share_26w",
    "negative_week_share_26w",
    "longest_positive_run_26w",
    "drawdown_from_trailing_high_26w",
    "weeks_since_trailing_high_26w",
    "recovery_from_trailing_low_26w",
    "range_to_median_range_26w",
    "up_down_volume_ratio_26w",
    "excess_return_13w_vs_spy",
    "excess_return_26w_vs_spy",
    "excess_return_52w_vs_spy",
)


def fit_train_quantile_edges(values: pd.Series, bins: int = 5) -> list[float]:
    """Fit cut points using training observations only."""
    if bins < 2:
        raise ValueError("bins must be >= 2")
    numeric = pd.to_numeric(values, errors="coerce").replace([np.inf, -np.inf], np.nan).dropna()
    if len(numeric) < bins:
        return []
    edges = np.unique(np.quantile(numeric.to_numpy(dtype=float), np.linspace(0, 1, bins + 1)[1:-1]))
    return [float(x) for x in edges if np.isfinite(x)]


def apply_quantile_bins(values: pd.Series, edges: list[float]) -> pd.Series:
    """Apply frozen training cut points; missing values stay explicitly missing."""
    numeric = pd.to_numeric(values, errors="coerce").replace([np.inf, -np.inf], np.nan)
    labels = [f"Q{i + 1}" for i in range(len(edges) + 1)]
    result = pd.Series("MISSING", index=values.index, dtype="object")
    valid = numeric.notna()
    if valid.any():
        codes = np.searchsorted(np.asarray(edges, dtype=float), numeric.loc[valid].to_numpy(), side="right")
        result.loc[valid] = [labels[int(code)] for code in codes]
    return result


def compute_asof_features(
    stock_weekly: pd.DataFrame,
    benchmark_weekly: pd.DataFrame,
    as_of: str | pd.Timestamp,
) -> dict:
    """Compute features from bars available on or before the signal timestamp."""
    cutoff = pd.Timestamp(as_of)
    stock = stock_weekly.copy()
    benchmark = benchmark_weekly.copy()
    stock["date"] = pd.to_datetime(stock["date"], errors="coerce")
    benchmark["date"] = pd.to_datetime(benchmark["date"], errors="coerce")
    stock = stock.loc[stock["date"].notna() & (stock["date"] <= cutoff)].sort_values("date")
    benchmark = benchmark.loc[
        benchmark["date"].notna() & (benchmark["date"] <= cutoff)
    ].sort_values("date")
    if stock.empty:
        return {name: None for name in FEATURES} | {"benchmark_coverage": 0.0}
    if stock["date"].max() != cutoff:
        raise ValueError("stock weekly bars do not contain the exact signal_date")
    if stock["date"].max() > cutoff or (
        not benchmark.empty and benchmark["date"].max() > cutoff
    ):
        raise AssertionError("future bar entered point-in-time feature calculation")

    persistence = trend_persistence(stock, periods=26)
    pullback = pullback_quality(stock, periods=26, atr_periods=26)
    volume = close_to_close_volume_participation(stock, periods=26)
    relative = (
        relative_strength(stock, benchmark, periods=(13, 26, 52))
        if not benchmark.empty else {
            "excess_return_13w": None,
            "excess_return_26w": None,
            "excess_return_52w": None,
            "benchmark_coverage": 0.0,
        }
    )
    return {
        "positive_week_share_26w": persistence["positive_week_share"],
        "negative_week_share_26w": persistence["negative_week_share"],
        "longest_positive_run_26w": persistence["longest_positive_run"],
        "drawdown_from_trailing_high_26w": pullback["drawdown_from_trailing_high"],
        "weeks_since_trailing_high_26w": pullback["weeks_since_trailing_high"],
        "recovery_from_trailing_low_26w": pullback["recovery_from_trailing_low"],
        "range_to_median_range_26w": pullback["range_to_median_range"],
        "up_down_volume_ratio_26w": volume["up_down_volume_ratio"],
        "excess_return_13w_vs_spy": relative["excess_return_13w"],
        "excess_return_26w_vs_spy": relative["excess_return_26w"],
        "excess_return_52w_vs_spy": relative["excess_return_52w"],
        "benchmark_coverage": relative["benchmark_coverage"],
    }


def summarize_ablation(frame: pd.DataFrame) -> pd.DataFrame:
    keys = [
        "partition", "cost_bps_round_trip", "first_phase",
        "horizon_weeks", "feature", "feature_bin",
    ]
    if frame.empty:
        return pd.DataFrame(columns=keys + [
            "episodes", "symbols", "positive_net_rate", "mean_net_return",
            "median_net_return", "p10_net_return", "p90_net_return",
        ])
    rows = []
    for key, group in frame.groupby(keys, dropna=False):
        if not isinstance(key, tuple):
            key = (key,)
        net = pd.to_numeric(group["net_forward_return"], errors="coerce").dropna()
        rows.append({
            **dict(zip(keys, key)),
            "episodes": int(group["episode_id"].nunique()),
            "symbols": int(group["symbol"].nunique()),
            "positive_net_rate": float((net > 0).mean()) if len(net) else None,
            "mean_net_return": float(net.mean()) if len(net) else None,
            "median_net_return": float(net.median()) if len(net) else None,
            "p10_net_return": float(net.quantile(0.10)) if len(net) else None,
            "p90_net_return": float(net.quantile(0.90)) if len(net) else None,
        })
    return pd.DataFrame(rows, columns=keys + [
        "episodes", "symbols", "positive_net_rate", "mean_net_return",
        "median_net_return", "p10_net_return", "p90_net_return",
    ])


def compare_top_bottom(frame: pd.DataFrame) -> pd.DataFrame:
    """Paired Q5-vs-Q1 feature comparison with symbol-cluster bootstrap."""
    group_keys = [
        "partition", "cost_bps_round_trip", "first_phase",
        "horizon_weeks", "feature",
    ]
    columns = group_keys + [
        "q1_bin", "top_bin", "paired_symbols",
        "q1_positive_rate", "top_bin_positive_rate",
        "symbol_balanced_positive_delta_pp",
        "symbol_balanced_positive_delta_ci_low_pp",
        "symbol_balanced_positive_delta_ci_high_pp",
        "symbol_balanced_mean_return_delta_pp",
        "symbol_balanced_mean_return_delta_ci_low_pp",
        "symbol_balanced_mean_return_delta_ci_high_pp",
    ]
    if frame.empty:
        return pd.DataFrame(columns=columns)

    by_symbol = frame.groupby(
        group_keys + ["symbol", "feature_bin"], dropna=False
    ).agg(
        _positive=("net_forward_return", lambda x: (
            pd.to_numeric(x, errors="coerce").dropna() > 0
        ).mean()),
        _mean=("net_forward_return", "mean"),
    ).reset_index()
    # Discrete or tied features can have fewer than five unique training
    # quantile cut points. Compare Q1 with the highest bin actually defined by
    # the training cut points, rather than silently dropping that feature
    # because a hard-coded Q5 does not exist.
    top_bin_by_feature = {}
    for feature_name, feature_rows in frame.groupby("feature", dropna=False):
        labels = feature_rows["feature_bin"].astype(str).str.extract(r"^Q(\\d+)$")[0]
        numbers = pd.to_numeric(labels, errors="coerce").dropna()
        if not numbers.empty:
            top_bin_by_feature[feature_name] = f"Q{int(numbers.max())}"

    q1 = by_symbol.loc[by_symbol["feature_bin"] == "Q1"].drop(
        columns="feature_bin"
    ).rename(columns={"_positive": "q1_positive", "_mean": "q1_mean"})
    q1["q1_bin"] = "Q1"
    top_parts = []
    for feature_name, top_bin in top_bin_by_feature.items():
        selected = by_symbol.loc[
            (by_symbol["feature"] == feature_name)
            & (by_symbol["feature_bin"] == top_bin)
        ].drop(columns="feature_bin").copy()
        selected["top_bin"] = top_bin
        top_parts.append(selected)
    if not top_parts:
        return pd.DataFrame(columns=columns)
    top = pd.concat(top_parts, ignore_index=True).rename(
        columns={"_positive": "top_positive", "_mean": "top_mean"}
    )
    paired = q1.merge(
        top, on=group_keys + ["symbol"], how="inner", validate="one_to_one"
    )
    rows = []
    rng = np.random.default_rng(20261213)
    for key, group in paired.groupby(group_keys, dropna=False):
        if not isinstance(key, tuple):
            key = (key,)
        positive_delta = (
            group["top_positive"] - group["q1_positive"]
        ).dropna().to_numpy(dtype=float)
        mean_delta = (
            group["top_mean"] - group["q1_mean"]
        ).dropna().to_numpy(dtype=float)
        row = dict(zip(group_keys, key))
        row["q1_bin"] = "Q1"
        row["top_bin"] = str(group["top_bin"].iloc[0])
        row["paired_symbols"] = int(len(group))
        row["q1_positive_rate"] = float(group["q1_positive"].mean())
        row["top_bin_positive_rate"] = float(group["top_positive"].mean())
        row["symbol_balanced_positive_delta_pp"] = float(positive_delta.mean() * 100)
        row["symbol_balanced_mean_return_delta_pp"] = float(mean_delta.mean() * 100)
        if len(positive_delta) >= 2:
            draws = rng.choice(
                positive_delta, size=(2000, len(positive_delta)), replace=True
            ).mean(axis=1)
            row["symbol_balanced_positive_delta_ci_low_pp"] = float(
                np.quantile(draws, 0.025) * 100
            )
            row["symbol_balanced_positive_delta_ci_high_pp"] = float(
                np.quantile(draws, 0.975) * 100
            )
        else:
            row["symbol_balanced_positive_delta_ci_low_pp"] = None
            row["symbol_balanced_positive_delta_ci_high_pp"] = None
        if len(mean_delta) >= 2:
            draws = rng.choice(
                mean_delta, size=(2000, len(mean_delta)), replace=True
            ).mean(axis=1)
            row["symbol_balanced_mean_return_delta_ci_low_pp"] = float(
                np.quantile(draws, 0.025) * 100
            )
            row["symbol_balanced_mean_return_delta_ci_high_pp"] = float(
                np.quantile(draws, 0.975) * 100
            )
        else:
            row["symbol_balanced_mean_return_delta_ci_low_pp"] = None
            row["symbol_balanced_mean_return_delta_ci_high_pp"] = None
        rows.append(row)
    return pd.DataFrame(rows, columns=columns)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default="research_data/long_term_trend_case_study")
    parser.add_argument("--episodes", default="research_results/long_term_trend_v3/episode_forward_outcomes.csv")
    parser.add_argument("--out", default="research_results/long_term_trend_v3")
    args = parser.parse_args()

    data_dir, out_dir = Path(args.data), Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    episode_outcomes = pd.read_csv(args.episodes)
    if episode_outcomes.empty:
        raise SystemExit("No episode outcomes available for feature ablation")

    events = episode_outcomes[
        ["symbol", "signal_date", "partition", "first_phase"]
    ].drop_duplicates().sort_values(["symbol", "signal_date"])
    benchmark_path = data_dir / "SPY_weekly.csv"
    if not benchmark_path.exists():
        raise SystemExit("SPY weekly benchmark is required for relative-strength ablation")
    benchmark = pd.read_csv(benchmark_path)
    weekly_cache = {}
    rows = []
    for row in events.to_dict(orient="records"):
        symbol = str(row["symbol"])
        if symbol not in weekly_cache:
            path = data_dir / f"{symbol}_weekly.csv"
            if not path.exists():
                weekly_cache[symbol] = None
            else:
                weekly_cache[symbol] = pd.read_csv(path)
        stock = weekly_cache[symbol]
        if stock is None:
            features = {name: None for name in FEATURES} | {"benchmark_coverage": 0.0}
        elif symbol == "SPY":
            features = {name: None for name in FEATURES} | {"benchmark_coverage": 0.0}
        else:
            features = compute_asof_features(stock, benchmark, row["signal_date"])
        rows.append({
            "symbol": symbol,
            "signal_date": row["signal_date"],
            "partition": row["partition"],
            "first_phase": row["first_phase"],
            **features,
        })

    feature_frame = pd.DataFrame(rows).drop_duplicates(["symbol", "signal_date"])
    if feature_frame.duplicated(["symbol", "signal_date"]).any():
        raise AssertionError("feature table contains duplicate symbol/signal_date rows")
    feature_frame.to_csv(out_dir / "episode_features.csv", index=False)

    cutpoints = {}
    for feature in FEATURES:
        train = feature_frame.loc[feature_frame["partition"] == "train", feature]
        edges = fit_train_quantile_edges(train, bins=5)
        cutpoints[feature] = {
            "train_non_missing": int(pd.to_numeric(train, errors="coerce").notna().sum()),
            "edges": edges,
            "bin_count": len(edges) + 1,
        }
        feature_frame[f"{feature}_bin"] = apply_quantile_bins(feature_frame[feature], edges)

    with (out_dir / "train_only_quantile_cutpoints.json").open("w", encoding="utf-8") as handle:
        json.dump(cutpoints, handle, indent=2)

    joined = episode_outcomes.merge(
        feature_frame,
        on=["symbol", "signal_date", "partition", "first_phase"],
        how="left",
        validate="many_to_one",
    )
    if joined["positive_week_share_26w"].isna().all():
        raise SystemExit("Feature join failed: no persistence features matched episode outcomes")

    long_parts = []
    for feature in FEATURES:
        piece = joined[[
            "partition", "cost_bps_round_trip", "first_phase", "horizon_weeks",
            "episode_id", "symbol", "net_forward_return",
            "max_adverse_excursion", "max_favorable_excursion",
            f"{feature}_bin",
        ]].copy()
        piece = piece.rename(columns={f"{feature}_bin": "feature_bin"})
        piece["feature"] = feature
        long_parts.append(piece)
    long_frame = pd.concat(long_parts, ignore_index=True)
    summary = summarize_ablation(long_frame)
    summary.to_csv(out_dir / "feature_ablation_summary.csv", index=False)
    top_bottom = compare_top_bottom(long_frame)
    top_bottom.to_csv(out_dir / "feature_top_bottom_comparison.csv", index=False)

    feature_coverage = {
        feature: {
            "observations": int(pd.to_numeric(feature_frame[feature], errors="coerce").notna().sum()),
            "missing_rate": float(pd.to_numeric(feature_frame[feature], errors="coerce").isna().mean()),
        }
        for feature in FEATURES
    }
    report = {
        "symbols": int(feature_frame["symbol"].nunique()),
        "episodes": int(feature_frame[["symbol", "signal_date"]].drop_duplicates().shape[0]),
        "feature_count": len(FEATURES),
        "feature_coverage": feature_coverage,
        "mean_spy_benchmark_coverage": float(
            pd.to_numeric(feature_frame["benchmark_coverage"], errors="coerce").mean()
        ),
        "features": list(FEATURES),
        "quantile_bin_counts": {name: cutpoints[name]["bin_count"] for name in FEATURES},
        "train_only_quantile_edges": True,
        "as_of_rule": "Only weekly stock and SPY bars with date <= signal_date are used.",
        "validation_and_holdout_threshold_tuning": False,
        "top_bottom_comparison": "Paired Q1 versus the highest training-defined quantile bin within the same symbols; discrete features may have fewer than five bins; 95% bootstrap intervals resample symbols.",
        "top_bottom_comparison_rows": int(len(top_bottom)),
        "limitations": [
            "Current-listed curated universe; survivorship and selection bias remain.",
            "Quantile buckets are descriptive associations, not calibrated probabilities or causal effects.",
            "Top-versus-bottom confidence intervals are exploratory and are not adjusted for multiple feature/phase/horizon comparisons.",
            "Feature bins are frozen from training-period quantiles; no threshold optimization is performed on validation or holdout.",
            "Outcomes are episode starts with overlapping forward horizons and symbol-level dependence.",
            "SPY is the only relative-strength benchmark; sector-relative strength is not tested.",
            "No exits, portfolio sizing, capital constraints, slippage model, or portfolio drawdown simulation.",
        ],
    }
    (out_dir / "feature_ablation_report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    print(json.dumps({
        "symbols": report["symbols"],
        "episodes": report["episodes"],
        "features": report["feature_count"],
        "summary_rows": len(summary),
        "top_bottom_rows": len(top_bottom),
    }, indent=2))


if __name__ == "__main__":
    main()
