# Long-Term Trend Intelligence 2.0 — frozen research protocol v0.1

## Isolation and scope
- Branch: `research/long-term-trend-intelligence-v2`.
- Research only. No production API, dashboard, score, wording, order or strategy changes.
- Completed monthly and weekly OHLCV only. Daily bars, news, analyst views and social sentiment do not affect classification.
- Signals are measured at a completed weekly close; forward outcomes begin at the next weekly open.

## Research hypotheses (predeclared)
H1. Multi-horizon time-series momentum (3/6/12 completed monthly returns) plus signed weekly path efficiency (13/26 weeks) separates future 3/6/12-month return distributions better than a single moving-average baseline.
H2. A phase state machine (forming, continuing, accelerating, decelerating, range, broken) with two-week confirmation reduces state churn without materially delaying confirmed structural breaks.
H3. Volume participation contributes incremental information beyond price-only features. This is an ablation hypothesis, not an assumed benefit.
H4. Long-horizon outcomes are positively skewed; a small fraction of observations may contribute a large share of cumulative returns. Evaluate tail contribution and adverse excursion, not just hit rate.

## Definitions
- Monthly momentum: simple close-to-close returns over 3, 6 and 12 completed monthly bars.
- Directional efficiency: signed net close displacement divided by total absolute close-to-close path, range [-1, +1]. Unlike absolute efficiency, negative values cannot be mistaken for efficient uptrends.
- Volume participation: mean volume on up weeks divided by mean volume on down weeks over 26 completed weeks. Missing or zero-denominator values remain null; no imputation.
- Phase classification: deterministic rules in `engine_v2.py`; no fitted parameters or probability claims.
- State confirmation: non-BROKEN phase changes require two consecutive weekly observations; BROKEN is immediate.
- Forward outcome: entry at next weekly open, exit at the close after 13/26/52 weekly bars; gross and fixed round-trip cost scenarios are reported. This is a research label, not a stop/target trade simulation.

## Required comparisons
1. Existing MA baseline and v1 full engine.
2. V2 price-only feature set.
3. V2 price + volume feature set.
4. Buy-and-hold benchmark on the same symbol/date windows.
5. V2 with and without two-week state confirmation.

## Validation design
- Freeze symbols, data vendor, adjustment policy, dates and parameters before evaluation.
- Chronological train/validation/untouched test partitions; expanding walk-forward only. No random row split.
- Report per-symbol and pooled metrics; cluster uncertainty by symbol and market episode. Overlapping forward horizons are not independent.
- Include transaction-cost sensitivity at 20/50/100 bps round trip and realistic gap/slippage scenarios.
- Report median/mean/p10/p90 forward returns, positive net-return frequency, MAE/MFE, drawdown, turnover, exposure, phase churn, coverage and tail-contribution concentration.
- Perform ablation: remove volume, remove structure, remove short horizons, remove long horizons. A feature is retained only if its incremental out-of-sample contribution is stable.
- No parameter tuning on the final holdout. No claim of 95% accuracy from point estimates or pooled overlapping observations.

## Data limitations
The 112-name current-listed sample is exploratory and survivorship/selection biased. It cannot establish unbiased stock-level profitability. A formal acceptance test requires point-in-time constituents including delisted securities and licensed, reproducible adjusted OHLCV.

## Acceptance gate
V2 advances only if it improves net-of-cost forward outcome distributions and downside characteristics versus both v1 and the MA baseline across multiple chronological holdouts, with stable per-symbol/market-regime results. A higher hit rate alone is insufficient. No production integration until data bias, statistical uncertainty, execution costs and prospective paper validation are addressed.


## Confirmation-effect measurement (v0.2 amendment)
- Every forward outcome retains `raw_phase` and `confirmed_phase` from the same as-of weekly snapshot; `phase` remains a backward-compatible alias for `raw_phase`.
- Raw-phase and confirmed-phase summaries use identical signal dates, next-week-open entries, exit dates, horizons and cost scenarios. Only the phase label differs. This tests whether confirmation improves state classification; it is not a portfolio backtest and does not claim that entries were independently executed by either label.
- `confirmation_transition_diagnostics.csv` records each confirmed phase transition, the first observed raw transition into that phase, and elapsed weeks. `BROKEN` remains immediate under the frozen rule.
- Do not interpret lower state churn or better conditional forward returns as proof of higher portfolio returns. A separate executable portfolio simulation is required to assess entry delay, exposure, turnover and drawdown.
