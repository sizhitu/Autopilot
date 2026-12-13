# Long-Term Trend Intelligence 2.0

Research-only branch: `research/long-term-trend-intelligence-v2`.

## Current implementation
- `trading_tool/long_term_trend/engine_v2.py`: directional multi-horizon momentum, signed weekly path efficiency, structural state and forward outcome labels.
- `research/long_term_trend_v2/PROTOCOL.md`: frozen hypotheses and validation gates.
- `research/long_term_trend_v2/evaluate_v2.py`: 13/26/52-week outcomes, 20/50/100 bps cost sensitivity, chronological partitions, MA baseline comparison and volume ablation.
- `tests/test_long_term_trend_v2.py`: no-lookahead, directional-efficiency, state confirmation and forward-label tests.

## Run
```bash
python -m pip install -r trading_tool/requirements.txt
python research/long_term_trend/collect_case_study_data.py --days 3500
PYTHONPATH=. python research/long_term_trend_v2/evaluate_v2.py
```

The current listed universe is exploratory and survivorship/selection biased. The report is not an acceptance test for production. The holdout is only a chronological diagnostic until a point-in-time universe including delisted securities is available. Do not tune parameters after inspecting the holdout.

- Confirmation validation exports separate raw-phase and confirmed-phase forward-outcome summaries, plus per-symbol transition-delay diagnostics. The paired summaries use the same event dates and costs, isolating label quality rather than claiming portfolio performance.
