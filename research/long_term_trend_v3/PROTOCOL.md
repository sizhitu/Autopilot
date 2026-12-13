# Long-Term Trend Intelligence V3 — Trend Quality Research Protocol

Status: research-only proposal. V2 remains the frozen comparator. No production behavior, UI, score, or trading signal is changed by this protocol.

## Research objective

Improve the quality of long-term trend selection and reduce false-positive trend participation without optimizing a single pooled positive-return percentage. V3 must demonstrate incremental out-of-sample value over V2, the existing moving-average baseline, and buy-and-hold on identical symbol/date windows.

The target is not a predetermined 95% hit rate. A higher positive-return rate is useful only when event coverage, return magnitude, adverse excursion, and robustness remain acceptable.

## V3 hypotheses (predeclared)

### H1 — Trend persistence adds information beyond cumulative return

Measure the share of positive weekly close-to-close returns, longest positive/negative run, and consistency across rolling subperiods. Compare these with V2's 3/6/12-month momentum and signed 13/26-week directional efficiency. Do not assume more positive weeks automatically means a better trend; compare forward distributions and downside.

### H2 — Pullback quality distinguishes healthy corrections from deterioration

For each completed weekly snapshot, derive only from data available at that date:
- drawdown from the highest prior rolling close/high over fixed 13-, 26-, and 52-week windows;
- pullback duration in completed weeks;
- recovery progress relative to the prior peak;
- downside range/ATR relative to its own trailing distribution;
- whether a weekly close has violated a previously established swing structure.

Keep price level, volatility scale, and time-under-water separate. A single arbitrary drawdown threshold must not define a broken long-term trend.

### H3 — Volume must be measured with correct return direction

V2's up/down volume grouping uses `close > open` and `close < open` on each weekly candle. V3 will test close-to-close return direction as the primary grouping, with candle-body direction retained only as a sensitivity analysis. Compare volume participation against a price-only model on identical rows, including missing-volume coverage. Volume is retained only if it improves out-of-sample distributions after costs.

### H4 — Trend quality features must add value independently

Run one-feature-at-a-time and grouped ablations:
1. V2 price-only baseline;
2. V2 plus persistence;
3. V2 plus pullback quality;
4. V2 plus corrected volume participation;
5. combined V3 quality layer.

No feature is retained merely because it improves training-period metrics.

### H5 — Event-level results must not be inflated by repeated weekly observations

Report two complementary units:
- weekly signal snapshots, preserving the V2 methodology;
- distinct trend episodes, formed by contiguous eligible trend-state runs per symbol.

For episodes, define the episode start at the first as-of weekly observation entering the eligible uptrend state set and end at the first subsequent observation leaving that set. The episode outcome starts at the next weekly open after the episode start. Report overlapping-episode sensitivity separately; do not silently impose a cooldown that changes the strategy. Also publish sensitivity views with 4- and 8-week re-entry separation, clearly labelled as sensitivity only.

### H6 — Market regime context is informative but must not veto strong individual trends

Evaluate market and sector trend context as explanatory stratification first, not as a hard filter. Report individual-stock results within broad market regimes and sector-relative strength. Only consider a filter if it adds stable net-of-cost value across holdouts and does not systematically remove strong independent trends.

## Feature definitions and safeguards

- Weekly close-to-close features accept only 5–9 calendar-day bar intervals (including normal holiday weeks). A longer gap is missing weekly data, not a single multi-week return; the affected return is excluded and minimum-observation requirements apply.
- Pullback and true-range features require internally consistent positive OHLC bars (low <= close <= high). Malformed bars fail closed rather than contributing partial ranges or false swing highs.
- Relative-strength lookbacks require complete weekly stock-bar cadence over the requested horizon; benchmark observations are backward-aligned and stale/future benchmark bars are not used.
- All features use completed weekly/monthly bars only; entry/outcome begins no earlier than the next weekly open.
- Use adjusted OHLCV consistently; document vendor adjustment policy and missing data.
- Normalize drawdown and weekly range by trailing volatility where appropriate; also report raw percentage drawdown for interpretability.
- Use only prior swing highs/lows when measuring structural violations; no retrospectively identified pivots that require future bars.
- Missing volume remains missing and is reported as coverage; never replace it with zero.
- Any thresholds used for state classification must be fixed before holdout evaluation. Prefer continuous feature reporting and monotonic bins over a large grid search.
- Do not use the same overlapping event rows as independent observations. Report symbol-clustered and, where data permits, market-episode-clustered uncertainty.

## Required scorecard

For each chronological partition, 13/26/52-week horizon and 20/50/100 bp round-trip cost:
- positive net-return rate on weekly snapshots and distinct episodes;
- event count, unique symbols, and eligible-trend coverage;
- equal-weight symbol mean and median net return;
- p10/p25/median/p75/p90 net return;
- MAE, MFE, maximum drawdown, and time-under-water;
- average gain / average loss and payoff ratio;
- tail contribution concentration;
- turnover and exposure for any executable strategy simulation;
- feature coverage and missing-data rates.

A positive-return-rate improvement is not accepted if it comes from collapsing opportunity coverage, worsening the left tail, or depending on a few symbols/market episodes.

## Validation design

- Freeze the V2 baseline outputs before V3 feature evaluation.
- Keep chronological train/validation/holdout partitions; do not tune on holdout.
- Compare all variants on exactly matched symbols, dates, entry assumptions, horizons, and costs.
- Use per-symbol summaries and clustered uncertainty; overlapping horizons are dependent.
- Include delisted securities and point-in-time universe membership before making broad claims about stock-selection profitability. Until then, label the sample survivorship/selection biased.
- After historical validation, run a prospective paper-trading shadow test before any production consideration.

## Acceptance gate

V3 advances only if it demonstrates stable incremental net-of-cost value over V2 and the MA baseline across more than one chronological holdout, with adequate opportunity coverage, improved or non-worsened downside, and robustness across symbols and market regimes. A hit-rate increase alone is insufficient.

No merge, deployment, or production integration is authorized by this research protocol.


## V2 baseline audit — 2026-12-13

The frozen V2 exploratory run completed on 112 curated, currently listed symbols. Its holdout contains overlapping weekly snapshots, not independent trade episodes. At 50 bp round-trip cost, the 13-week positive-return rates were approximately 50.3% for raw ACCELERATING, 56.7% for CONTINUING, 57.9% for DECELERATING, and 59.1% for BROKEN. The 52-week BROKEN group showed approximately 79.5% positive outcomes. This is not evidence that BROKEN is a good entry: V2 labels forward returns after every state, including BROKEN, and does not simulate the exit that a trend-following system should make. It is a diagnostic that makes the distinction between outcome labels and executable strategy returns essential.

The V2 raw-versus-confirmed phase tables are classification-conditioned forward distributions on the same weekly snapshots. They do not prove that the two-week confirmation rule improves realized strategy returns. Likewise, the moving-average table is a conditional cohort comparison, not a matched portfolio backtest. None of these summaries is sufficient to authorize a production change.

V3 therefore prioritizes:
1. episode-level sampling to prevent repeated weekly snapshots from dominating hit-rate statistics;
2. a next-week-open entry and next-week-open exit simulation with explicit, predeclared exit policies;
3. matched V2 / V3 / moving-average / buy-and-hold comparisons with identical symbol dates, capital assumptions, costs, and exposure accounting;
4. market-data integrity tests and as-of invariance tests before adding more features.

The current curated universe remains survivorship/selection biased. Until delisted securities and point-in-time universe membership are included, all results must be described as exploratory rather than generalizable market-wide evidence.


## V3 implementation status — 2026-12-13

- Implemented feature calculations: weekly trend persistence, pullback quality/range expansion, close-to-close volume participation, and SPY-relative 13/26/52-week returns.
- Implemented descriptive feature analysis: training-only quantile cut points, frozen application to validation/holdout, per-bin outcome summaries, and paired Q1-versus-highest-defined-bin symbol-cluster comparisons. Discrete features may have fewer than five bins; multiple comparisons remain exploratory and are not adjusted.
- Implemented a train-only additive L2-logistic grouped ablation: V2 price-only baseline versus added persistence, pullback, corrected volume, and combined quality groups. It evaluates 13/26/52-week outcomes at 50 bps on validation and holdout, with symbol-cluster bootstrap intervals for paired Brier-score improvement. This is a predictive diagnostic, not a calibrated probability model; nonlinear interactions are not modeled.
- Implemented explicit 0/4/8-week re-entry-gap sensitivity. This changes episode sampling only; it is not a trading cooldown or position re-entry policy.
- The executable next-week-open entry/exit portfolio simulation, matched MA/buy-and-hold portfolio comparison, market/sector regime stratification, point-in-time delisted universe, and prospective shadow test remain outstanding. No production upgrade is authorized.
- Weekly cadence and OHLC integrity checks are fail-closed. Missing weekly bars do not count as ordinary one-week returns; malformed OHLC bars do not produce valid pullback or true-range values.
