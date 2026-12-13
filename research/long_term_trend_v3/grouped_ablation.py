"""Train-only grouped V3 feature ablation with chronological evaluation.

A small L2-regularized logistic model is fit on training episodes only for
each horizon and feature group. Validation/holdout are evaluated without
threshold or hyperparameter tuning. This is a predictive diagnostic, not a
portfolio strategy or a calibrated-probability claim.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd

PHASE_FEATURES = ["phase_FORMING", "phase_CONTINUING", "phase_ACCELERATING"]
BASE_FEATURES = [
    "monthly_return_3m", "monthly_return_6m", "monthly_return_12m",
    "weekly_der_13w", "weekly_der_26w", "ma_baseline_eligible",
]
PERSISTENCE = [
    "positive_week_share_26w", "negative_week_share_26w",
    "longest_positive_run_26w",
]
PULLBACK = [
    "drawdown_from_trailing_high_26w", "weeks_since_trailing_high_26w",
    "recovery_from_trailing_low_26w", "range_to_median_range_26w",
]
VOLUME = ["up_down_volume_ratio_26w"]
RELATIVE = [
    "excess_return_13w_vs_spy", "excess_return_26w_vs_spy",
    "excess_return_52w_vs_spy",
]
GROUPS = {
    "v2_price_only": BASE_FEATURES + PHASE_FEATURES,
    "v2_plus_persistence": BASE_FEATURES + PHASE_FEATURES + PERSISTENCE,
    "v2_plus_pullback": BASE_FEATURES + PHASE_FEATURES + PULLBACK,
    "v2_plus_corrected_volume": BASE_FEATURES + PHASE_FEATURES + VOLUME,
    "combined_v3_quality": BASE_FEATURES + PHASE_FEATURES + PERSISTENCE + PULLBACK + VOLUME + RELATIVE,
}
PARTITIONS = ("validation", "holdout")
COST_BPS = 50.0


def _prepare(frame: pd.DataFrame, features: list[str], fit: dict | None = None):
    numeric = frame[features].apply(pd.to_numeric, errors="coerce").replace(
        [np.inf, -np.inf], np.nan
    )
    if fit is None:
        medians = numeric.median().fillna(0.0)
        imputed = numeric.fillna(medians)
        means = imputed.mean()
        scales = imputed.std(ddof=0).replace(0.0, 1.0).fillna(1.0)
        fit = {"medians": medians, "means": means, "scales": scales}
    imputed = numeric.fillna(fit["medians"])
    scaled = (imputed - fit["means"]) / fit["scales"]
    return np.column_stack([np.ones(len(scaled)), scaled.to_numpy(dtype=float)]), fit


def _sigmoid(values: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(values, -35.0, 35.0)))


def fit_logistic(
    frame: pd.DataFrame,
    features: list[str],
    target: str = "target_positive",
    l2: float = 1.0,
) -> tuple[np.ndarray, dict]:
    """Fit a deterministic L2 logistic model with train-only preprocessing."""
    y = pd.to_numeric(frame[target], errors="coerce").to_numpy(dtype=float)
    if len(y) < 30 or len(np.unique(y)) < 2:
        raise ValueError("insufficient training rows or only one target class")
    x, transform = _prepare(frame, features)
    theta = np.zeros(x.shape[1], dtype=float)
    penalty = np.eye(x.shape[1], dtype=float) * float(l2)
    penalty[0, 0] = 0.0
    for _ in range(100):
        probability = _sigmoid(x @ theta)
        gradient = (x.T @ (probability - y)) / len(y) + penalty @ theta
        weights = probability * (1.0 - probability)
        hessian = (x.T * weights) @ x / len(y) + penalty
        hessian += np.eye(x.shape[1]) * 1e-9
        try:
            step = np.linalg.solve(hessian, gradient)
        except np.linalg.LinAlgError:
            step = np.linalg.pinv(hessian) @ gradient
        theta -= step
        if float(np.linalg.norm(step)) < 1e-8:
            break
    transform["features"] = list(features)
    transform["l2"] = float(l2)
    return theta, transform


def predict(frame: pd.DataFrame, theta: np.ndarray, transform: dict) -> np.ndarray:
    x, _ = _prepare(frame, transform["features"], transform)
    return _sigmoid(x @ theta)


def _auc(y: np.ndarray, probability: np.ndarray) -> float | None:
    positive = y == 1
    n_pos, n_neg = int(positive.sum()), int((~positive).sum())
    if n_pos == 0 or n_neg == 0:
        return None
    ranks = pd.Series(probability).rank(method="average").to_numpy(dtype=float)
    return float((ranks[positive].sum() - n_pos * (n_pos + 1) / 2) / (n_pos * n_neg))


def _symbol_bootstrap_brier_improvement(
    frame: pd.DataFrame,
    baseline_probability: np.ndarray,
    candidate_probability: np.ndarray,
    draws: int = 2000,
    seed: int = 20261213,
) -> tuple[float | None, float | None]:
    y = frame["target_positive"].to_numpy(dtype=float)
    rows = pd.DataFrame({
        "symbol": frame["symbol"].astype(str).to_numpy(),
        "baseline": (y - baseline_probability) ** 2,
        "candidate": (y - candidate_probability) ** 2,
    }).groupby("symbol").mean()
    if len(rows) < 2:
        return None, None
    improvement = (rows["baseline"] - rows["candidate"]).to_numpy(dtype=float)
    rng = np.random.default_rng(seed)
    sample = rng.choice(improvement, size=(draws, len(improvement)), replace=True).mean(axis=1)
    low, high = np.quantile(sample, [0.025, 0.975])
    return float(low), float(high)


def _metrics(frame: pd.DataFrame, probability: np.ndarray) -> dict:
    y = frame["target_positive"].to_numpy(dtype=float)
    clipped = np.clip(probability, 1e-8, 1.0 - 1e-8)
    predicted = probability >= 0.5
    true_positive = int(((predicted == 1) & (y == 1)).sum())
    false_positive = int(((predicted == 1) & (y == 0)).sum())
    false_negative = int(((predicted == 0) & (y == 1)).sum())
    return {
        "episodes": int(len(frame)),
        "symbols": int(frame["symbol"].nunique()),
        "positive_rate": float(y.mean()),
        "mean_predicted_probability": float(probability.mean()),
        "auc": _auc(y, probability),
        "brier_score": float(np.mean((y - probability) ** 2)),
        "log_loss": float(-np.mean(y * np.log(clipped) + (1.0 - y) * np.log(1.0 - clipped))),
        "accuracy_at_0_5": float(np.mean(predicted == y)),
        "precision_at_0_5": float(true_positive / (true_positive + false_positive)) if true_positive + false_positive else None,
        "recall_at_0_5": float(true_positive / (true_positive + false_negative)) if true_positive + false_negative else None,
    }


def build_model_frame(episodes: pd.DataFrame, features: pd.DataFrame) -> pd.DataFrame:
    required = {"symbol", "signal_date", "partition", "first_phase"}
    if not required.issubset(episodes.columns) or not required.issubset(features.columns):
        raise ValueError("episode outcomes and features require symbol/date/partition/first_phase")
    joined = episodes.merge(
        features,
        on=["symbol", "signal_date", "partition", "first_phase"],
        how="left",
        validate="many_to_one",
    )
    if joined["positive_week_share_26w"].isna().all():
        raise ValueError("feature join failed")
    realized = pd.to_numeric(joined["net_forward_return"], errors="coerce")
    valid_outcome = np.isfinite(realized.to_numpy(dtype=float))
    joined = joined.loc[valid_outcome].copy()
    if joined.empty:
        raise ValueError("no finite realized forward-return outcomes remain")
    phase = joined["first_phase"].astype(str)
    for name in ("FORMING", "CONTINUING", "ACCELERATING"):
        joined[f"phase_{name}"] = (phase == name).astype(float)
    joined["target_positive"] = (
        pd.to_numeric(joined["net_forward_return"], errors="coerce") > 0
    ).astype(int)
    return joined


def run_grouped_ablation(
    episodes: pd.DataFrame,
    features: pd.DataFrame,
    horizons: tuple[int, ...] = (13, 26, 52),
    cost_bps: float = COST_BPS,
) -> pd.DataFrame:
    frame = build_model_frame(episodes, features)
    frame = frame.loc[
        pd.to_numeric(frame["cost_bps_round_trip"], errors="coerce").eq(float(cost_bps))
        & pd.to_numeric(frame["horizon_weeks"], errors="coerce").isin(horizons)
    ].copy()
    rows = []
    for horizon in horizons:
        horizon_frame = frame.loc[frame["horizon_weeks"] == horizon]
        train = horizon_frame.loc[horizon_frame["partition"] == "train"].copy()
        if train.empty:
            continue
        baseline_predictions = {}
        group_predictions = {}
        group_models = {}
        for group_name, columns in GROUPS.items():
            model_features = [name for name in columns if name in train.columns]
            theta, transform = fit_logistic(train, model_features)
            group_models[group_name] = (theta, transform)
            for partition in PARTITIONS:
                test = horizon_frame.loc[horizon_frame["partition"] == partition].copy()
                if test.empty:
                    continue
                probability = predict(test, theta, transform)
                group_predictions[(group_name, partition)] = (test, probability)
                if group_name == "v2_price_only":
                    baseline_predictions[partition] = (test, probability)
        for group_name in GROUPS:
            for partition in PARTITIONS:
                item = group_predictions.get((group_name, partition))
                if item is None:
                    continue
                test, probability = item
                metric = _metrics(test, probability)
                row = {
                    "feature_group": group_name,
                    "partition": partition,
                    "horizon_weeks": int(horizon),
                    "cost_bps_round_trip": float(cost_bps),
                    "train_episodes": int(len(train)),
                    "train_symbols": int(train["symbol"].nunique()),
                    **metric,
                }
                baseline = baseline_predictions.get(partition)
                if baseline is not None:
                    base_frame, base_probability = baseline
                    if not test[["symbol", "signal_date"]].reset_index(drop=True).equals(
                        base_frame[["symbol", "signal_date"]].reset_index(drop=True)
                    ):
                        raise AssertionError("grouped models do not share identical evaluation rows")
                    row["brier_improvement_vs_v2"] = (
                        float(np.mean((test["target_positive"].to_numpy() - base_probability) ** 2))
                        - metric["brier_score"]
                    )
                    low, high = _symbol_bootstrap_brier_improvement(
                        test, base_probability, probability
                    )
                    row["brier_improvement_ci_low"] = low
                    row["brier_improvement_ci_high"] = high
                rows.append(row)
    return pd.DataFrame(rows)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--episodes",
        default="research_results/long_term_trend_v3/episode_forward_outcomes.csv",
    )
    parser.add_argument(
        "--features",
        default="research_results/long_term_trend_v3/episode_features.csv",
    )
    parser.add_argument(
        "--out",
        default="research_results/long_term_trend_v3/grouped_ablation.csv",
    )
    args = parser.parse_args()
    episodes = pd.read_csv(args.episodes)
    features = pd.read_csv(args.features)
    result = run_grouped_ablation(episodes, features)
    if result.empty:
        raise SystemExit("No grouped ablation results generated")
    output = Path(args.out)
    output.parent.mkdir(parents=True, exist_ok=True)
    result.to_csv(output, index=False)
    report = {
        "rows": int(len(result)),
        "feature_groups": list(GROUPS),
        "training_policy": "All preprocessing and L2 logistic model parameters are fitted on train only; no validation/holdout tuning.",
        "evaluation": "Validation and holdout; 50 bps round-trip cost; 13/26/52-week episode outcomes.",
        "uncertainty": "Paired symbol-cluster bootstrap intervals for Brier-score improvement versus V2 price-only model.",
        "limitations": [
            "Curated current-listed universe remains survivorship/selection biased.",
            "Logistic probabilities are not calibrated; Brier/log-loss are reported as proper scoring diagnostics.",
            "Forward horizons overlap and share market regimes; symbol bootstrap does not remove common market-episode dependence.",
            "This is predictive model ablation, not an executable strategy or portfolio backtest.",
            "No feature interactions beyond the additive linear logit are modeled.",
        ],
    }
    output.with_name("grouped_ablation_report.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    print(json.dumps({"rows": len(result), "output": str(output)}, indent=2))


if __name__ == "__main__":
    main()
