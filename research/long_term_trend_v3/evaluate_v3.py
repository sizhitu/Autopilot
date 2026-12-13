"""Evaluate distinct long-term trend episodes against V2 weekly snapshots.

Input is the frozen V2 forward_outcomes.csv. This is a descriptive episode
sampling layer, not an executable portfolio simulation.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

from research.long_term_trend_v3.features import episode_forward_outcomes

ELIGIBLE = ("FORMING", "CONTINUING", "ACCELERATING")
GROUPS = [
    "partition", "cost_bps_round_trip", "first_phase", "horizon_weeks",
]


def summarize(frame: pd.DataFrame) -> pd.DataFrame:
    rows = []
    if frame.empty:
        return pd.DataFrame(columns=GROUPS + [
            "episodes", "symbols", "positive_net_rate", "mean_net_return",
            "median_net_return", "p10_net_return", "p90_net_return",
            "median_mae", "median_mfe",
        ])
    for key, group in frame.groupby(GROUPS, dropna=False):
        if not isinstance(key, tuple):
            key = (key,)
        net = pd.to_numeric(group["net_forward_return"], errors="coerce").dropna()
        row = dict(zip(GROUPS, key))
        row.update({
            "episodes": int(group["episode_id"].nunique()),
            "symbols": int(group["symbol"].nunique()),
            "positive_net_rate": float((net > 0).mean()) if len(net) else None,
            "mean_net_return": float(net.mean()) if len(net) else None,
            "median_net_return": float(net.median()) if len(net) else None,
            "p10_net_return": float(net.quantile(0.10)) if len(net) else None,
            "p90_net_return": float(net.quantile(0.90)) if len(net) else None,
            "median_mae": float(group["max_adverse_excursion"].median()),
            "median_mfe": float(group["max_favorable_excursion"].median()),
        })
        rows.append(row)
    return pd.DataFrame(rows, columns=GROUPS + [
        "episodes", "symbols", "positive_net_rate", "mean_net_return",
        "median_net_return", "p10_net_return", "p90_net_return",
        "median_mae", "median_mfe",
    ])


def matched_snapshot_comparison(
    snapshots: pd.DataFrame, episodes: pd.DataFrame
) -> pd.DataFrame:
    """Compare weekly snapshots and episode starts on exactly matched episodes.

    Both sides use the same partition/cost/horizon and the same set of episodes.
    Snapshot rows are attributed to the phase at the episode's first eligible
    observation, avoiding a phase-mix mismatch with the episode-start cohort.
    """
    keys = ["partition", "cost_bps_round_trip", "first_phase", "horizon_weeks"]
    if snapshots.empty or episodes.empty:
        return pd.DataFrame(columns=keys + [
            "episodes", "snapshot_rows", "symbols",
            "v2_snapshot_positive_rate", "v3_episode_positive_rate",
            "positive_rate_delta_pp", "v2_snapshot_mean_return",
            "v3_episode_mean_return", "mean_return_delta_pp",
        ])

    snap = snapshots.copy()
    event = episodes.copy()
    snap["_date"] = pd.to_datetime(snap["signal_date"], errors="coerce")
    event["_start"] = pd.to_datetime(event["signal_date"], errors="coerce")
    event["_end"] = pd.to_datetime(event["episode_end"], errors="coerce")
    snap = snap.dropna(subset=["_date"])
    event = event.dropna(subset=["_start", "_end"])

    matched_parts = []
    group_keys = ["partition", "cost_bps_round_trip", "horizon_weeks", "symbol"]
    for key, snap_group in snap.groupby(group_keys, sort=False, dropna=False):
        partition, cost, horizon, symbol = key
        event_group = event.loc[
            (event["partition"] == partition)
            & (event["cost_bps_round_trip"] == cost)
            & (event["horizon_weeks"] == horizon)
            & (event["symbol"] == symbol)
        ]
        if event_group.empty:
            continue
        snap_group = snap_group.sort_values("_date")
        for row in event_group.to_dict(orient="records"):
            start = pd.Timestamp(row["_start"])
            end = pd.Timestamp(row["_end"])
            selected = snap_group.loc[
                (snap_group["_date"] >= start)
                & (snap_group["_date"] <= end)
                & snap_group["confirmed_phase"].isin(ELIGIBLE)
            ].copy()
            if selected.empty:
                continue
            selected["first_phase"] = row["first_phase"]
            selected["episode_id"] = row["episode_id"]
            matched_parts.append(selected)

    if not matched_parts:
        return pd.DataFrame(columns=keys + [
            "episodes", "snapshot_rows", "symbols",
            "v2_snapshot_positive_rate", "v3_episode_positive_rate",
            "positive_rate_delta_pp", "v2_snapshot_mean_return",
            "v3_episode_mean_return", "mean_return_delta_pp",
        ])

    matched_snapshots = pd.concat(matched_parts, ignore_index=True)
    snapshot_stats = matched_snapshots.groupby(keys, dropna=False).agg(
        snapshot_rows=("net_forward_return", "count"),
        symbols=("symbol", "nunique"),
        v2_snapshot_positive_rate=("net_forward_return", lambda x: (pd.to_numeric(x, errors="coerce").dropna() > 0).mean()),
        v2_snapshot_mean_return=("net_forward_return", "mean"),
    ).reset_index()
    episode_stats = event.groupby(keys, dropna=False).agg(
        episodes=("episode_id", "nunique"),
        v3_episode_positive_rate=("net_forward_return", lambda x: (pd.to_numeric(x, errors="coerce").dropna() > 0).mean()),
        v3_episode_mean_return=("net_forward_return", "mean"),
    ).reset_index()
    result = episode_stats.merge(snapshot_stats, on=keys, how="inner", validate="one_to_one")
    result["positive_rate_delta_pp"] = (
        result["v3_episode_positive_rate"] - result["v2_snapshot_positive_rate"]
    ) * 100.0
    result["mean_return_delta_pp"] = (
        result["v3_episode_mean_return"] - result["v2_snapshot_mean_return"]
    ) * 100.0

    # Paired symbol-cluster bootstrap: resample symbols, not correlated weekly
    # rows, and compare each symbol's episode-weighted result with its own
    # snapshot-weighted result.
    snapshot_by_symbol = matched_snapshots.groupby(keys + ["symbol"], dropna=False).agg(
        _snapshot_positive=("net_forward_return", lambda x: (
            pd.to_numeric(x, errors="coerce").dropna() > 0
        ).mean()),
        _snapshot_mean=("net_forward_return", "mean"),
    ).reset_index()
    episode_by_symbol = event.groupby(keys + ["symbol"], dropna=False).agg(
        _episode_positive=("net_forward_return", lambda x: (
            pd.to_numeric(x, errors="coerce").dropna() > 0
        ).mean()),
        _episode_mean=("net_forward_return", "mean"),
    ).reset_index()
    paired = snapshot_by_symbol.merge(
        episode_by_symbol, on=keys + ["symbol"], how="inner", validate="one_to_one"
    )
    ci_rows = []
    rng = np.random.default_rng(20261213)
    for key, group in paired.groupby(keys, dropna=False):
        if not isinstance(key, tuple):
            key = (key,)
        positive_delta = (
            group["_episode_positive"] - group["_snapshot_positive"]
        ).dropna().to_numpy(dtype=float)
        mean_delta = (
            group["_episode_mean"] - group["_snapshot_mean"]
        ).dropna().to_numpy(dtype=float)
        row = dict(zip(keys, key))
        row["symbol_balanced_positive_rate_delta_pp"] = (
            float(positive_delta.mean() * 100) if len(positive_delta) else None
        )
        row["symbol_balanced_mean_return_delta_pp"] = (
            float(mean_delta.mean() * 100) if len(mean_delta) else None
        )
        if len(positive_delta) >= 2:
            draws = rng.choice(
                positive_delta, size=(2000, len(positive_delta)), replace=True
            ).mean(axis=1)
            row["symbol_balanced_positive_rate_delta_ci_low_pp"] = float(np.quantile(draws, 0.025) * 100)
            row["symbol_balanced_positive_rate_delta_ci_high_pp"] = float(np.quantile(draws, 0.975) * 100)
        else:
            row["symbol_balanced_positive_rate_delta_ci_low_pp"] = None
            row["symbol_balanced_positive_rate_delta_ci_high_pp"] = None
        if len(mean_delta) >= 2:
            draws = rng.choice(
                mean_delta, size=(2000, len(mean_delta)), replace=True
            ).mean(axis=1)
            row["symbol_balanced_mean_return_delta_ci_low_pp"] = float(np.quantile(draws, 0.025) * 100)
            row["symbol_balanced_mean_return_delta_ci_high_pp"] = float(np.quantile(draws, 0.975) * 100)
        else:
            row["symbol_balanced_mean_return_delta_ci_low_pp"] = None
            row["symbol_balanced_mean_return_delta_ci_high_pp"] = None
        row["paired_symbols"] = int(len(group))
        ci_rows.append(row)
    if ci_rows:
        result = result.merge(pd.DataFrame(ci_rows), on=keys, how="left", validate="one_to_one")
    return result.sort_values(keys).reset_index(drop=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--input",
        default="research_results/long_term_trend_v2/forward_outcomes.csv",
    )
    parser.add_argument(
        "--out",
        default="research_results/long_term_trend_v3",
    )
    parser.add_argument("--reentry-gap-weeks", type=int, default=0)
    args = parser.parse_args()
    if args.reentry_gap_weeks < 0:
        raise SystemExit("--reentry-gap-weeks must be >= 0")

    source = Path(args.input)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    snapshots = pd.read_csv(source)
    if snapshots.empty:
        raise SystemExit(f"No forward outcomes found in {source}")

    # Each event is defined by the first eligible as-of week. All forward
    # horizons and cost scenarios are retained for that same episode start.
    episodes = episode_forward_outcomes(
        snapshots,
        phase_column="confirmed_phase",
        eligible_phases=ELIGIBLE,
        reentry_gap_weeks=args.reentry_gap_weeks,
    )
    if episodes.empty:
        raise SystemExit("No eligible trend episodes found")

    episodes.to_csv(out / "episode_forward_outcomes.csv", index=False)
    episode_summary = summarize(episodes)
    episode_summary.to_csv(out / "episode_summary.csv", index=False)

    snapshot_summary = summarize_snapshot(snapshots)
    snapshot_summary.to_csv(out / "snapshot_summary.csv", index=False)

    matched = matched_snapshot_comparison(snapshots, episodes)
    matched.to_csv(out / "matched_v2_snapshot_vs_v3_episode.csv", index=False)

    report = {
        "input": str(source),
        "symbols": int(episodes["symbol"].nunique()),
        "episode_count": int(episodes["episode_id"].nunique()),
        "episode_outcome_rows": int(len(episodes)),
        "reentry_gap_weeks": args.reentry_gap_weeks,
        "eligible_phases": list(ELIGIBLE),
        "definition": (
            "V3 in this report is episode de-duplication of V2 confirmed-phase "
            "snapshots, not a new predictive model using V3 quality features. "
            "One outcome is retained at the first eligible observation of each "
            "contiguous episode. Matched comparison restricts both snapshot and "
            "episode statistics to the same episode set, partition, cost and horizon."
        ),
        "matched_comparison_rows": int(len(matched)),
        "matched_comparison_file": "matched_v2_snapshot_vs_v3_episode.csv",
        "limitations": [
            "Underlying universe is curated and current-listed; survivorship and selection bias remain.",
            "Forward horizons overlap across distinct episodes and symbols.",
            "Fixed transaction-cost assumptions are inherited from V2.",
            "This analysis does not simulate exits, position sizing, capital constraints, or portfolio drawdown.",
        ],
    }
    import json
    (out / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({
        "symbols": report["symbols"],
        "episodes": report["episode_count"],
        "episode_outcome_rows": report["episode_outcome_rows"],
        "summary_rows": len(episode_summary),
        "matched_comparison_rows": len(matched),
    }, indent=2))


def summarize_snapshot(frame: pd.DataFrame) -> pd.DataFrame:
    rows = []
    keys = ["partition", "cost_bps_round_trip", "confirmed_phase", "horizon_weeks"]
    for key, group in frame.groupby(keys, dropna=False):
        if not isinstance(key, tuple):
            key = (key,)
        net = pd.to_numeric(group["net_forward_return"], errors="coerce").dropna()
        rows.append({
            **dict(zip(keys, key)),
            "snapshots": int(len(net)),
            "symbols": int(group["symbol"].nunique()),
            "positive_net_rate": float((net > 0).mean()) if len(net) else None,
            "mean_net_return": float(net.mean()) if len(net) else None,
            "median_net_return": float(net.median()) if len(net) else None,
            "p10_net_return": float(net.quantile(0.10)) if len(net) else None,
            "median_mae": float(group["max_adverse_excursion"].median()),
            "median_mfe": float(group["max_favorable_excursion"].median()),
        })
    return pd.DataFrame(rows)


if __name__ == "__main__":
    main()
