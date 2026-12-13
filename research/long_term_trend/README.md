# Long-term trend research workspace

## Current stage

The monthly/weekly engine and event-driven paper-trial simulator are isolated
from production. Unit tests cover pivot confirmation timing, data validation,
as-of filtering, daily-input non-interference, walk-forward chronology, and
virtual-trial event accounting.

## Expanded exploratory universe

The checked-in `universe.csv` freezes a sector-stratified list of approximately
100 currently listed US equities plus the user's research names and SPY/QQQ
benchmarks. It covers the major GICS-style sectors and several industry groups.
This improves breadth versus a ten-symbol watchlist, but it is still a
curated current-survivor sample: it does **not** remove survivorship or
selection bias and is not a substitute for point-in-time index constituents
and delisted securities.

Run from the repository root:

```bash
python -m pip install -r trading_tool/requirements.txt
python research/long_term_trend/collect_case_study_data.py --days 3500
PYTHONPATH=. python research/long_term_trend/evaluate_case_study.py
```

A small smoke test can use `--limit 10`; the full frozen universe is used
when `--limit` is omitted. The collector uses Yahoo Finance v8 adjusted OHLCV
only, records sector and industry-group coverage, and never silently mixes
data vendors.

Outputs:
- `research_data/long_term_trend_case_study/manifest.json`: provider, coverage, dates, sector, and collection status.
- `research_results/long_term_trend_case_study/strategy_comparison.csv`: MA baseline, structure-only, and full-engine trial summaries per symbol.
- `research_results/long_term_trend_case_study/sector_comparison.csv`: descriptive sector-level trial outcomes.
- `research_results/long_term_trend_case_study/paper_trials.csv`: individual virtual-trial events.
- `research_results/long_term_trend_case_study/report.json`: aggregate results, sector coverage, and limitations.

The automated workflow stores these outputs as a 30-day Actions artifact.
The larger sample is exploratory only. Sector-level estimates can still be
small and correlated; overlapping signals are not independent observations.

## Pilot result and production gate

See [PILOT_FINDINGS.md](PILOT_FINDINGS.md) for the initial ten-symbol pilot.
It did not pass the production gate: the full engine underperformed the MA
baseline and had negative gross R expectancy. Do not merge or expose this
research engine as a production decision signal.

The next study must compare all three frozen modes on the same symbols and
dates, disclose coverage failures, and report symbol/market-episode clustered
uncertainty, false positives/negatives, regime splits, cost-adjusted returns,
exposure and drawdown. Do not tune thresholds against the expanded sample and
then reuse it as a holdout.

## Before any production integration

A survivorship-bias-aware point-in-time universe is still required. Freeze
labels and parameters before a genuinely untouched holdout test; report
clustered confidence intervals by symbol/market episode, coverage,
false positives/negatives, regime splits, cost-adjusted returns, exposure and
drawdown. The 95% target is not passed by a high point estimate alone. The
lower bound of a predeclared 95% confidence interval must meet the threshold
on a sufficiently large independent event set. Until then, the engine remains
research-only and the production branch remains untouched.
