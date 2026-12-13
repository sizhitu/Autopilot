# Long-term trend engine — exploratory pilot findings

**Run date:** 2026-12-13  
**Research branch:** `research/long-term-trend-engine`  
**Evaluated code commit:** `d15d63d3a27ddf33589830aca5e84286525516ec`  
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
| Monthly-10 / weekly-26 MA baseline | 51 | 31 | 20 | 5 | 60.8% | +0.821R | +41.88R |
| Price structure only | 42 | 19 | 23 | 1 | 45.2% | +0.352R | +14.80R |
| Full structure + efficiency + volume + risk filter | 28 | 8 | 20 | 0 | 28.6% | -0.148R | -4.15R |

Wilson intervals (pooled, event-level, unclustered) for the resolved-event success rate:
- MA baseline: 47.1%–73.0%.
- Structure-only: 31.2%–60.1%.
- Full engine: 15.3%–47.1%.

These are descriptive intervals only. They do not correct for dependence across symbols,
market episodes, or repeated market-wide shocks. Gross R excludes commissions, spread,
slippage, taxes and portfolio-level constraints.

## Interpretation

1. The full engine did **not** outperform the predeclared MA baseline in this pilot.
2. The full engine produced fewer trial events, but its resolved 2R-before-invalidation
   success rate was 28.6% and gross expectancy was negative before costs.
3. Price structure-only also underperformed the MA baseline in this selected sample.
4. The result does not prove the MA baseline is generally superior; the universe is
   too small and selected, and no clustered inference or costs have been applied.
5. The 2R trial success rate is an operational paper-trial outcome, not a universal
   definition of trend-direction accuracy. It must not be presented as a 95% probability.
6. No threshold or parameter has been retuned to improve these observed results.

## Decision

**Not approved for production integration.** The 95% high-confidence target is not met,
and the full engine has not shown incremental value over the MA baseline. Its pilot
gross expectancy is negative, so shipping it as a decision-support signal would be
premature.

## Required next research stage

- Obtain a survivorship-bias-aware, point-in-time universe including delisted securities.
- Freeze train/validation/holdout periods before any further parameter work.
- Report precision, recall, false positives/negatives, coverage, event counts and
  symbol/market-episode clustered confidence intervals.
- Add cost, spread, slippage, gap and portfolio exposure constraints.
- Run rolling walk-forward tests and then prospective paper validation.
- Only reconsider production after the full engine demonstrates stable incremental
  value and the predeclared confidence-bound acceptance gates are met.
