# Long-term trend engine — frozen research protocol v0.1

## Scope and isolation

This is a research-only implementation. It does not change the existing strategy
engine, daily signal wording, three-layer checks, API routes, dashboard, or live
trading behavior. It consumes completed monthly and weekly OHLCV bars. Daily bars
are accepted for data-quality inspection only and cannot change a trend decision.
No intraday/hourly data, news, analyst opinions, social sentiment, or narrative
features are used.

## Core hypothesis

A robust long-term uptrend requires alignment of:
1. Monthly market structure: two latest confirmed swing highs and lows both rise;
   a completed monthly close below the latest confirmed higher-low (or above
   the latest confirmed lower-high in a bearish structure) invalidates that state.
2. Weekly market structure: the same rule applied to completed weekly bars.
3. Weekly path efficiency: net displacement divided by absolute close-to-close path.
4. Volume quality: average volume on up weeks relative to down weeks.
5. Risk location: distance from the latest confirmed weekly swing-low support in ATR units.

Swing pivots are only usable after the configured right-hand confirmation bars
have closed. This deliberately delays recognition rather than using future bars.
A strict candidate is a research label, not a calibrated 95% probability.

## Current frozen parameters

- Pivot left/right: 2 / 2 bars.
- Weekly efficiency lookback: 13 bars.
- ATR lookback: 14 bars.
- Minimum history: 24 monthly and 52 weekly bars.
- Efficiency contribution: 20 points at ER >= 0.45; 12 at ER >= 0.30.
- Monthly bullish structure: 35 points.
- Weekly bullish structure: 35 points.
- Up/down-week volume ratio: 10 points at >= 1.15; 4 points when available.
- High candidate: score >= 85, both monthly and weekly structures bullish,
  ER >= 0.45, and not more than 4 ATR above the latest confirmed weekly support.

The score is an evidence checklist, not a probability. The 95% target applies only
to the subsequently defined high-confidence cohort and must be independently
demonstrated. It must never be displayed as a probability until calibrated.

## Virtual trial convention

A high candidate is observed at a completed weekly close and can only enter at
the next weekly open. The structural invalidation is the latest confirmed weekly
swing low minus 0.5 ATR. A trial succeeds if +2R is reached before invalidation;
it fails if invalidation occurs first; otherwise it remains open. If both barriers
are touched in one weekly OHLC bar, invalidation is counted first (conservative).
This is a validation convention, not a short-term stop or production order.

## Validation requirements before production

- Use point-in-time, survivorship-bias-aware universe data, including delisted
  securities where possible; include broad sectors, market caps, ETFs and indices.
- Corporate-action-adjusted OHLCV; record provider, retrieval timestamp,
  adjustment policy, missing-data handling and data license.
- Signals at completed weekly close; earliest fill is next weekly open. Include
  commissions, spread/slippage assumptions and gap handling in return analysis.
- Compare buy-and-hold, a predeclared monthly-10/weekly-26 moving-average baseline,
  price-structure-only, and the full structure + efficiency + volume + risk filter.
  All three signal modes share the same next-week-open entry, structural invalidation,
  2R event outcome and conservative weekly OHLC conflict convention.
- Use chronological train/validation/test partitions and walk-forward evaluation.
  Freeze parameters before the holdout. No random row split and no tuning on test.
- Report event count, unique symbols, coverage, precision, recall, false positives,
  false negatives, 95% Wilson confidence interval, return distribution, CAGR,
  max drawdown, exposure, turnover, costs and performance by market regime.
- Avoid overlapping events from the same symbol being treated as independent.
  Cluster confidence intervals by symbol and/or market episode.
- A 95% point estimate alone is insufficient. For the claim "true precision is
  at least 95%", the lower bound of the predeclared 95% confidence interval must
  also clear 95%; this requires substantially more than 200 events.
- Require a prospective paper-trading period and enough independent events;
  six calendar months is a minimum observation period, not an automatic pass.

## Status

No broad-universe historical performance claim is made by this commit. The unit
tests verify mechanics and anti-lookahead properties only. Historical accuracy,
generalization and economic value remain unmeasured until licensed, reproducible
historical data is supplied and the frozen experiment is run.
