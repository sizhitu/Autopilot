"""Explicit 0/4/8-week re-entry-gap sensitivity for distinct trend episodes.

This is a descriptive sampling sensitivity, not a trading cooldown rule or
portfolio backtest. It reuses frozen V2 next-week-open forward outcomes.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

from research.long_term_trend_v3.features import episode_forward_outcomes

GROUPS = [
    "partition", "cost_bps_round_trip", "first_phase", "horizon_weeks",
]


def summarize_gap(episodes: pd.DataFrame, gap: int) -> pd.DataFrame:
    columns = ["reentry_gap_weeks"] + GROUPS + [
        "episodes", "symbols", "positive_net_rate", "mean_net_return",
        "median_net_return", "p10_net_return", "median_mae", "median_mfe",
    ]
    if episodes.empty:
        return pd.DataFrame(columns=columns)
    rows = []
    for key, group in episodes.groupby(GROUPS, dropna=False):
        if not isinstance(key, tuple):
            key = (key,)
        net = pd.to_numeric(group["net_forward_return"], errors="coerce").dropna()
        rows.append({
            "reentry_gap_weeks": int(gap),
            **dict(zip(GROUPS, key)),
            "episodes": int(group["episode_id"].nunique()),
            "symbols": int(group["symbol"].nunique()),
            "positive_net_rate": float((net > 0).mean()) if len(net) else None,
            "mean_net_return": float(net.mean()) if len(net) else None,
            "median_net_return": float(net.median()) if len(net) else None,
            "p10_net_return": float(net.quantile(0.10)) if len(net) else None,
            "median_mae": float(group["max_adverse_excursion"].median()),
            "median_mfe": float(group["max_favorable_excursion"].median()),
        })
    return pd.DataFrame(rows, columns=columns)


def evaluate_reentry_gaps(
    outcomes: pd.DataFrame,
    gaps: tuple[int, ...] = (0, 4, 8),
) -> pd.DataFrame:
    """Return gap-specific episode summaries and deltas versus zero-gap baseline."""
    if not gaps or any(int(gap) < 0 for gap in gaps) or 0 not in gaps:
        raise ValueError("gaps must include 0 and contain only non-negative integers")
    parts = []
    for gap in sorted(set(int(value) for value in gaps)):
        episodes = episode_forward_outcomes(
            outcomes,
            phase_column="confirmed_phase",
            reentry_gap_weeks=gap,
        )
        parts.append(summarize_gap(episodes, gap))
    result = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    if result.empty:
        return result
    baseline = result.loc[result["reentry_gap_weeks"] == 0, GROUPS + [
        "episodes", "positive_net_rate", "mean_net_return",
    ]].rename(columns={
        "episodes": "baseline_episodes",
        "positive_net_rate": "baseline_positive_net_rate",
        "mean_net_return": "baseline_mean_net_return",
    })
    result = result.merge(baseline, on=GROUPS, how="left", validate="many_to_one")
    result["episode_count_delta"] = result["episodes"] - result["baseline_episodes"]
    result["positive_rate_delta_pp"] = (
        result["positive_net_rate"] - result["baseline_positive_net_rate"]
    ) * 100.0
    result["mean_return_delta_pp"] = (
        result["mean_net_return"] - result["baseline_mean_net_return"]
    ) * 100.0
    return result.sort_values(["reentry_gap_weeks"] + GROUPS).reset_index(drop=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--input",
        default="research_results/long_term_trend_v2/forward_outcomes.csv",
    )
    parser.add_argument(
        "--out",
        default="research_results/long_term_trend_v3/reentry_gap_sensitivity.csv",
    )
    args = parser.parse_args()
    source = Path(args.input)
    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)
    outcomes = pd.read_csv(source)
    if outcomes.empty:
        raise SystemExit(f"No V2 forward outcomes found in {source}")
    summary = evaluate_reentry_gaps(outcomes, gaps=(0, 4, 8))
    if summary.empty:
        raise SystemExit("No eligible trend episodes found for re-entry sensitivity")
    summary.to_csv(output, index=False)
    report = {
        "input": str(source),
        "gaps_weeks": [0, 4, 8],
        "rows": int(len(summary)),
        "baseline": "0-week gap; each additional gap is a sensitivity that bridges observed non-eligible weeks.",
        "interpretation": (
            "A larger gap merges nearby eligible runs and retains only the first "
            "eligible observation as the episode outcome. It is not a trading "
            "cooldown or a position re-entry policy."
        ),
        "limitations": [
            "Uses the same curated current-listed universe and inherits survivorship/selection bias.",
            "Forward horizons overlap and remain statistically dependent.",
            "This is episode sampling sensitivity, not an executable strategy simulation.",
        ],
    }
    output.with_name("reentry_gap_sensitivity_report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    print(json.dumps({"rows": len(summary), "output": str(output)}, indent=2))


if __name__ == "__main__":
    main()
