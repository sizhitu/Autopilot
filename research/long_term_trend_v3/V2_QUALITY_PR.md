# V2 Trend Quality Diagnostics — isolated feature PR

## Scope

This PR adds a non-invasive research feature module at
`trading_tool/long_term_trend/quality.py`. It does not modify
`engine_v2.py`, V2 phase classification, direction, scoring, existing signal
wording, product UI, API responses, deployment configuration, or production
call paths.

The module exposes `analyze_trend_quality(weekly, periods=26)` and returns
continuous diagnostics, not a composite score or buy/sell recommendation.

## Included diagnostics

1. **Close-to-close volume participation** — average volume on positive
   close-to-close weeks divided by average volume on negative
   close-to-close weeks. This corrects the V2 candle-body direction proxy.
2. **Pullback quality** — drawdown from the trailing period high, elapsed
   completed weeks since the most recent retest of that high, and recovery
   from the lowest low since that high.
3. **Range expansion** — latest completed weekly true range divided by the
   median true range of the preceding period. The current bar is excluded
   from its own reference distribution.

## Data and safety rules

- Caller must supply completed weekly bars and consistent adjusted OHLCV.
- Requires unique, valid dates and regular 5–9 calendar-day weekly cadence.
- Invalid or non-positive OHLC and malformed high/low relationships fail closed.
- Insufficient history returns `INSUFFICIENT_DATA`; missing volume leaves only
  the volume diagnostic unavailable.
- No future observations are read. No arbitrary thresholds or feature weights
  are introduced.
- These values are explanatory diagnostics only. They must not independently
  change V2's phase or be interpreted as a trading strategy.

## Validation

Unit tests cover direction definition, trailing-high retests, current-bar
exclusion from the range baseline, missing weeks, malformed OHLC, insufficient
history, missing volume, and as-of invariance.

## Acceptance boundary

The PR is an isolated implementation candidate, not evidence of predictive
improvement. Historical incremental-value testing against frozen V2 remains
required before any V2 scoring, signal, UI, or production integration.
