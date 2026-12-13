# Long-term trend engine — exploratory pilot findings

**Run date:** 2026-12-13  
**Research branch:** `research/long-term-trend-engine`  
**Engine commit:** `35d6f5272c8ad327e4bfe1fa3088adc8e4f84370`  
**Scope:** exploratory case study only; not a production acceptance test.

## Data

- Provider: Yahoo Finance v8 adjusted OHLCV only; no cross-vendor fallback.
- Period: approximately ten years of daily history where available, through 2026-12-11.
- Symbols: ASTS, OUST, ETN, FCX, ICE, ISRG, CEG, GOOGL, SPY and QQQ.
- Coverage differs by listing/history start: long-history names begin in 2017; ASTS in 2019; OUST in 2020; CEG in 2022.
- Weekly and monthly bars are aggregated from daily data. Incomplete current periods are excluded conservatively.
- This is a selected current-watchlist/benchmark sample, not a point-in-time universe. It has survivorship and selection bias.

## Frozen comparison

All three candidate modes use the same next-week-open entry, structural invalidation,
2R event outcome, gap handling, and one-trial-per-continuous-candidate-regime rule.

| Mode | Resolved trials | Success | Failed | Open | Success rate | Gross mean R | Gross total R |
|---|---:|---:|---:|---:|---:|---:|---:|
| Monthly-10 / weekly-26 MA baseline | 58 | 34 | 24 | 6 | 58.6% | +0.748R | +43.39R |
| Price structure only | 43 | 19 | 24 | 1 | 44.2% | +0.321R | +13.80R |
| Full structure + efficiency + volume + risk filter | 29 | 10 | 19 | 0 | 34.5% | +0.029R | +0.85R |

Wilson intervals (pooled, event-level, unclustered) for the resolved-event success rate:
- MA baseline: 45.8%–70.4%.
- Structure-only: 30.4%–58.9%.
- Full engine: 19.9%–52.7%.

These are descriptive intervals only. They do not correct for dependence across symbols,
market episodes, or repeated market-wide shocks. Gross R excludes commissions, spread,
slippage, taxes and portfolio-level constraints.

## Interpretation

1. The full engine did **not** outperform the predeclared MA baseline in this pilot.
2. The full engine produced fewer trial events, but its resolved 2R-before-invalidation
   success rate and gross R expectancy were lower in this sample.
3. The result does not prove the MA baseline is generally superior; the universe is
   too small and selected, and no clustered inference or costs have been applied.
4. The 2R trial success rate is an operational paper-trial outcome, not a universal
   definition of trend-direction accuracy. It must not be presented as a 95% probability.
5. No threshold or parameter has been retuned to improve these observed results.

## Decision

**Not approved for production integration.** The 95% high-confidence target is not met,
and the full engine has not shown incremental value over the MA baseline.

## Required next research stage

- Obtain a survivorship-bias-aware, point-in-time universe including delisted securities.
- Freeze train/validation/holdout periods before any further parameter work.
- Report precision, recall, false positives/negatives, coverage, event counts and
  symbol/market-episode clustered confidence intervals.
- Add cost, spread, slippage, gap and portfolio exposure constraints.
- Run rolling walk-forward tests and then prospective paper validation.
- Only reconsider production after the full engine demonstrates stable incremental
  value and the predeclared confidence-bound acceptance gates are met.
