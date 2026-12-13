# Long-term trend research workspace

## Current stage

The monthly/weekly engine and event-driven paper-trial simulator are isolated
from production. Unit tests cover pivot confirmation timing, data validation,
as-of filtering, daily-input non-interference, walk-forward chronology, and
virtual-trial event accounting.

## Reproduce the current-watchlist case study

From the repository root:

```bash
python -m pip install -r trading_tool/requirements.txt
python research/long_term_trend/collect_case_study_data.py --days 3500
PYTHONPATH=. python research/long_term_trend/evaluate_case_study.py
```

Outputs:
- `research_data/long_term_trend_case_study/manifest.json`: provider and per-symbol coverage.
- `research_results/long_term_trend_case_study/strategy_comparison.csv`: MA baseline, structure-only and full-engine trial summaries.
- `research_results/long_term_trend_case_study/paper_trials.csv`: individual virtual-trial events.
- `research_results/long_term_trend_case_study/report.json`: scope and limitations.

The automated case-study workflow stores these outputs as a 30-day Actions artifact.
It is limited to current watchlist symbols and SPY/QQQ. This is a useful engineering
smoke test, not a statistically valid broad-universe test: it has selection and
survivorship bias, few independent market episodes, and no transaction costs.

## Pilot result

See [PILOT_FINDINGS.md](PILOT_FINDINGS.md) for the current exploratory comparison.
The first deduplicated pilot did not pass the production gate: the full engine
underperformed the MA baseline and had negative gross R expectancy. Do not merge
or expose this research engine as a production decision signal.

## Before any production integration

A separate survivorship-bias-aware point-in-time universe is required. Freeze
labels and parameters before a holdout test; report clustered confidence intervals
by symbol/market episode, coverage, false positives/negatives, regime splits,
cost-adjusted returns, exposure and drawdown. The 95% target is not passed by a
high point estimate alone. The lower bound of the predeclared 95% confidence
interval must meet the threshold on a sufficiently large independent event set.
