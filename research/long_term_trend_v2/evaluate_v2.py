"""Run frozen v2 forward-outcome research on the existing case-study OHLCV set.

The output is exploratory: current-listed universe, overlapping horizons, and
no symbol/episode-clustered inference. It deliberately does not fit parameters.
"""
from __future__ import annotations

import argparse
import json
import math
import numbers
from pathlib import Path

import pandas as pd

from trading_tool.long_term_trend.engine_v2 import (
    forward_outcomes, summarize_forward_outcomes, walk_forward_states,
)


PARTITIONS = {
    "train": ("1900-01-01", "2018-12-31"),
    "validation": ("2019-01-01", "2021-12-31"),
    "holdout": ("2022-01-01", "2025-12-31"),
}
COSTS_BPS = (20.0, 50.0, 100.0)


def _json_safe(value):
    """Convert non-finite numeric values to JSON null without hiding valid zeros."""
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if value is pd.NA:
        return None
    if isinstance(value, numbers.Real):
        if not math.isfinite(float(value)):
            return None
        return value.item() if hasattr(value, "item") else value
    return value


def _build_state_cache(states: pd.DataFrame) -> dict[str, dict]:
    """Preserve every feature required by forward_outcomes, keyed by as-of date."""
    if states is None or states.empty:
        return {}
    return {row["as_of"]: row for row in states.to_dict(orient="records")}


def _partition(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return frame.assign(partition=pd.Series(dtype="object"))
    signal = pd.to_datetime(frame["signal_date"])
    exit_date = pd.to_datetime(frame["exit_date"])
    parts = []
    for name, (start, end) in PARTITIONS.items():
        mask = (signal >= pd.Timestamp(start)) & (signal <= pd.Timestamp(end)) & (exit_date <= pd.Timestamp(end))
        if mask.any():
            piece = frame.loc[mask].copy()
            piece["partition"] = name
            parts.append(piece)
    return pd.concat(parts, ignore_index=True) if parts else frame.iloc[0:0].assign(partition=pd.Series(dtype="object"))


def _symbol_cluster_interval(values, n_boot: int = 2000, seed: int = 20261213):
    """Bootstrap equal-weight symbol means, not overlapping event rows."""
    import numpy as np

    values = np.asarray(values, dtype=float)
    values = values[np.isfinite(values)]
    if len(values) < 2:
        return None, None
    rng = np.random.default_rng(seed)
    draws = rng.choice(values, size=(n_boot, len(values)), replace=True).mean(axis=1)
    low, high = np.quantile(draws, [0.025, 0.975])
    return float(low), float(high)


def _confirmation_transition_diagnostics(states: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """Measure raw-phase first observation to confirmed-phase transition lag."""
    if states is None or states.empty:
        return pd.DataFrame()
    ordered = states.sort_values("as_of")
    previous_raw = None
    previous_confirmed = None
    first_raw_date: dict[str, str] = {}
    rows = []
    for row in ordered.to_dict(orient="records"):
        raw = row["raw_phase"]
        confirmed = row["confirmed_phase"]
        as_of = str(pd.Timestamp(row["as_of"]).date())
        if raw != previous_raw:
            first_raw_date[raw] = as_of
        if confirmed != previous_confirmed and confirmed != "UNCONFIRMED":
            raw_date = first_raw_date.get(confirmed)
            lag_weeks = (
                max(0.0, (pd.Timestamp(as_of) - pd.Timestamp(raw_date)).days / 7.0)
                if raw_date else None
            )
            rows.append({
                "symbol": symbol,
                "from_phase": previous_confirmed or "UNCONFIRMED",
                "to_phase": confirmed,
                "raw_first_seen_date": raw_date,
                "confirmed_date": as_of,
                "confirmation_lag_weeks": lag_weeks,
                "immediate_break": confirmed == "BROKEN",
            })
        previous_raw = raw
        previous_confirmed = confirmed
    return pd.DataFrame(rows)


def _summary(frame: pd.DataFrame, keys: list[str]) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame()
    rows = []
    for key, group in frame.groupby(keys, dropna=False):
        if not isinstance(key, tuple):
            key = (key,)
        net = pd.to_numeric(group["net_forward_return"], errors="coerce").dropna()
        row = dict(zip(keys, key))
        symbol_means = group.assign(
            _net=pd.to_numeric(group["net_forward_return"], errors="coerce")
        ).groupby("symbol")["_net"].mean().dropna()
        ci_low, ci_high = _symbol_cluster_interval(symbol_means.to_numpy())
        row.update({
            "events": int(len(net)),
            "symbols": int(group["symbol"].nunique()),
            "equal_weight_symbol_mean_net_return": float(symbol_means.mean()) if len(symbol_means) else None,
            "symbol_cluster_bootstrap_95_ci_low": ci_low,
            "symbol_cluster_bootstrap_95_ci_high": ci_high,
            "positive_net_rate": float((net > 0).mean()) if len(net) else None,
            "mean_net_return": float(net.mean()) if len(net) else None,
            "median_net_return": float(net.median()) if len(net) else None,
            "p10_net_return": float(net.quantile(0.10)) if len(net) else None,
            "p90_net_return": float(net.quantile(0.90)) if len(net) else None,
            "median_mae": float(group["max_adverse_excursion"].median()),
            "median_mfe": float(group["max_favorable_excursion"].median()),
        })
        positive = net[net > 0].sort_values(ascending=False)
        top_n = max(1, int(len(net) * 0.07)) if len(net) else 0
        row["top_7pct_profit_share"] = (
            float(positive.head(top_n).sum() / positive.sum())
            if top_n and positive.sum() > 0 else None
        )
        rows.append(row)
    return pd.DataFrame(rows)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", default="research_data/long_term_trend_case_study")
    parser.add_argument("--out", default="research_results/long_term_trend_v2")
    args = parser.parse_args()
    data, out = Path(args.data), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    manifest_path = data / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.exists() else {}
    meta = manifest.get("symbols", {})
    all_frames = []
    confirmation_diagnostics = []
    buy_hold_rows = []
    for monthly_path in sorted(data.glob("*_monthly.csv")):
        symbol = monthly_path.name.removesuffix("_monthly.csv")
        weekly_path = data / f"{symbol}_weekly.csv"
        if not weekly_path.exists():
            continue
        monthly, weekly = pd.read_csv(monthly_path), pd.read_csv(weekly_path)
        symbol_meta = meta.get(symbol, {})
        sector = symbol_meta.get("sector", "Unclassified")
        weekly_dates = pd.to_datetime(weekly["date"])
        for partition, (start, end) in PARTITIONS.items():
            window = weekly.loc[(weekly_dates >= pd.Timestamp(start)) & (weekly_dates <= pd.Timestamp(end))].copy()
            if len(window) < 2:
                continue
            closes = pd.to_numeric(window["close"], errors="coerce").dropna()
            entry = float(window["open"].iloc[0])
            if entry <= 0 or closes.empty:
                continue
            equity = closes / entry
            drawdown = equity / equity.cummax() - 1.0
            gross_hold = float(closes.iloc[-1] / entry - 1.0)
            for cost in COSTS_BPS:
                buy_hold_rows.append({
                    "symbol": symbol, "sector": sector, "partition": partition,
                    "cost_bps_round_trip": cost,
                    "bars": int(len(window)),
                    "gross_return": gross_hold,
                    "net_return": gross_hold - cost / 10000.0,
                    "max_drawdown": float(drawdown.min()),
                })
        states = walk_forward_states(monthly, weekly, confirm_weeks=2)
        state_cache = {}
        if not states.empty:
            # Keep the full as-of feature snapshot for forward labels. The
            # compact state table is only for joining the confirmed phase.
            state_cache = _build_state_cache(states)
            diagnostics = _confirmation_transition_diagnostics(states, symbol)
            if not diagnostics.empty:
                confirmation_diagnostics.append(diagnostics)
        base_outcomes = forward_outcomes(
            monthly, weekly, horizons=(13, 26, 52),
            cost_bps_round_trip=0.0, state_cache=state_cache,
        )
        if base_outcomes.empty:
            continue
        for cost in COSTS_BPS:
            outcomes = base_outcomes.copy()
            outcomes["net_forward_return"] = (
                outcomes["gross_forward_return"] - cost / 10000.0
            )
            outcomes["symbol"] = symbol
            outcomes["sector"] = sector
            outcomes["cost_bps_round_trip"] = cost
            all_frames.append(outcomes)

    if not all_frames:
        raise SystemExit(f"No v2 forward outcomes found in {data}")
    outcomes = pd.concat(all_frames, ignore_index=True)
    # Both labels are now carried by the same as-of state snapshot.
    outcomes["raw_phase"] = outcomes["raw_phase"].fillna(outcomes["phase"])
    outcomes["confirmed_phase"] = outcomes["confirmed_phase"].fillna("UNCONFIRMED")
    outcomes["volume_participation_group"] = outcomes["volume_participation_26w"].map(
        lambda value: "UP_VOLUME_DOMINANT" if pd.notna(value) and value > 1.0
        else "DOWN_VOLUME_DOMINANT" if pd.notna(value) else "MISSING"
    )
    partitioned = _partition(outcomes)
    partitioned.to_csv(out / "forward_outcomes.csv", index=False)

    # Identical event dates and forward windows; only the phase label differs.
    raw_phase_summary = _summary(
        partitioned,
        ["partition", "cost_bps_round_trip", "raw_phase", "horizon_weeks"],
    )
    raw_phase_summary.to_csv(out / "raw_phase_summary.csv", index=False)
    confirmed_phase_summary = _summary(
        partitioned,
        ["partition", "cost_bps_round_trip", "confirmed_phase", "horizon_weeks"],
    )
    confirmed_phase_summary.to_csv(out / "confirmed_phase_summary.csv", index=False)
    phase_summary = confirmed_phase_summary
    baseline_summary = _summary(
        partitioned.assign(ma_baseline_eligible=partitioned["ma_baseline_eligible"].astype(bool)),
        ["partition", "cost_bps_round_trip", "ma_baseline_eligible", "horizon_weeks"],
    )
    baseline_summary.to_csv(out / "ma_baseline_summary.csv", index=False)
    volume_summary = _summary(
        partitioned,
        ["partition", "cost_bps_round_trip", "raw_phase", "volume_participation_group", "horizon_weeks"],
    )
    volume_summary.to_csv(out / "volume_ablation_summary.csv", index=False)

    transition_frame = (
        pd.concat(confirmation_diagnostics, ignore_index=True)
        if confirmation_diagnostics else pd.DataFrame()
    )
    transition_frame.to_csv(out / "confirmation_transition_diagnostics.csv", index=False)

    buy_hold = pd.DataFrame(buy_hold_rows)
    if not buy_hold.empty:
        buy_hold.to_csv(out / "buy_hold_by_symbol.csv", index=False)
        buy_hold_aggregate = buy_hold.groupby(
            ["partition", "cost_bps_round_trip"], dropna=False
        ).agg(
            symbols=("symbol", "nunique"),
            mean_net_return=("net_return", "mean"),
            median_net_return=("net_return", "median"),
            median_max_drawdown=("max_drawdown", "median"),
        ).reset_index()
    else:
        buy_hold_aggregate = pd.DataFrame()
    buy_hold_aggregate.to_csv(out / "buy_hold_aggregate.csv", index=False)

    report = {
        "scope": "exploratory v2 forward-outcome study on frozen current-listed sample; survivorship/selection biased",
        "symbols_evaluated": int(outcomes["symbol"].nunique()),
        "outcome_rows_all_cost_scenarios": int(len(outcomes)),
        "rows_by_partition": {name: int((partitioned["partition"] == name).sum()) for name in PARTITIONS},
        "partitions": PARTITIONS,
        "cost_scenarios_bps_round_trip": list(COSTS_BPS),
        "horizons_weeks": [13, 26, 52],
        "raw_phase_summary": raw_phase_summary.to_dict(orient="records"),
        "confirmed_phase_summary": confirmed_phase_summary.to_dict(orient="records"),
        "confirmation_comparison_design": "Both phase summaries use identical signal dates, next-week-open entries, exit dates, horizons and cost scenarios; only the as-of phase label differs. This isolates classification quality, not a portfolio entry/exit strategy.",
        "confirmation_transition_diagnostics": {
            "transitions": int(len(transition_frame)),
            "median_lag_weeks": (
                float(transition_frame["confirmation_lag_weeks"].dropna().median())
                if not transition_frame.empty and transition_frame["confirmation_lag_weeks"].notna().any()
                else None
            ),
        },
        "ma_baseline_summary": baseline_summary.to_dict(orient="records"),
        "volume_ablation_summary": volume_summary.to_dict(orient="records"),
        "buy_hold_aggregate": buy_hold_aggregate.to_dict(orient="records"),
        "limitations": [
            "Current-listed curated sample has survivorship and selection bias; no delisted securities or point-in-time membership.",
            "Overlapping forward horizons are dependent; event rows are not independent observations.",
            "Symbol-cluster bootstrap intervals resample symbol-level mean returns; common market-episode dependence remains and these are not fully dependence-robust confidence intervals.",
            "Costs are fixed round-trip bps scenarios, not a full spread, impact, borrow, tax or gap execution model.",
            "Forward outcome labels are not a position-sizing or portfolio backtest and do not imply calibrated probabilities.",
            "Buy-and-hold benchmark is a per-symbol full-partition price-path comparison, not a matched-risk portfolio simulation.",
            "Holdout is chronological but not untouched if researchers inspect it and subsequently alter rules; freeze code and protocol before interpreting it.",
        ],
    }
    (out / "report.json").write_text(json.dumps(_json_safe(report), indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps({
        "symbols_evaluated": report["symbols_evaluated"],
        "rows_by_partition": report["rows_by_partition"],
        "raw_phase_summary_rows": len(raw_phase_summary),
        "confirmed_phase_summary_rows": len(confirmed_phase_summary),
        "confirmation_transition_rows": len(transition_frame),
        "baseline_summary_rows": len(baseline_summary),
        "volume_summary_rows": len(volume_summary),
    }, indent=2))


if __name__ == "__main__":
    main()
