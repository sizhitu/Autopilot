"""Evaluate distinct long-term trend episodes against V2 weekly snapshots.

Input is the frozen V2 forward_outcomes.csv. This is a descriptive episode
sampling layer, not an executable portfolio simulation.
"""
from __future__ import annotations

import argparse
from pathlib import Path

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

    report = {
        "input": str(source),
        "symbols": int(episodes["symbol"].nunique()),
        "episode_count": int(episodes["episode_id"].nunique()),
        "episode_outcome_rows": int(len(episodes)),
        "reentry_gap_weeks": args.reentry_gap_weeks,
        "eligible_phases": list(ELIGIBLE),
        "definition": (
            "One observation per contiguous eligible confirmed-phase episode; "
            "outcome begins at the next weekly open after the first eligible "
            "as-of snapshot. Episodes are not a portfolio simulation."
        ),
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
