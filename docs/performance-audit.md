# API performance baseline

## Purpose

Collect request-level latency evidence before changing calculation, cache, or data-fetching behavior. This is deliberately opt-in and does not alter API responses.

## Enable request timing logs

Set the Render environment variable:

```text
API_PERF_LOGGING=1
```

Disable it by removing the variable or setting it to `0`. Each completed request writes one structured-ish log line through the `autopilot.performance` logger:

```text
api_request method=GET route=/api/health status=200 duration_ms=12.34
```

The route template is logged instead of the raw URL. Query parameters, request headers, authorization values, user identifiers, and request bodies are intentionally excluded.

## Baseline collection protocol

Collect logs over representative market sessions, including one cold start and normal warm operation. Keep cold-start observations separate from application request latency.

Measure these scenarios independently:

| Scenario | Request pattern | What it isolates |
| --- | --- | --- |
| Health | 20 sequential + 20 concurrent requests | Instance readiness and baseline overhead |
| Quote, warm cache | Repeat the same liquid symbol | Cache-hit response path |
| Quote, cold cache | Several representative symbols once each | Data-source + calculation path |
| Watchlist | 7, 20, and 40 symbols | Per-symbol fetch and calculation scaling |
| Market data | Market temperature and market spread, warm then cold | Snapshot restore and refresh paths |
| Failure fallback | Controlled upstream timeout in a test environment | Retry/fallback amplification |

For each scenario record request count, errors, P50, P95, P99, and maximum latency. Do not mix cold-start samples with warm request percentiles.

## Next-stage profiling

Request timing is the first layer only. Once endpoint-level outliers are known, add narrowly scoped timers around:
- upstream market-data providers and fallback attempts;
- L1 / Redis / Supabase cache reads and writes;
- Supabase business queries;
- strategy calculations and chart serialization.

Do not log ticker-by-ticker high-cardinality metric labels in production metrics. Use sampled, privacy-safe diagnostic logs if symbol-level tracing becomes necessary.

## Stage timing telemetry

With `API_PERF_LOGGING=1`, the quote and stock-advice paths also emit opt-in stage records:

```text
api_stage component=quote stage=market_data_fetch outcome=ok duration_ms=1234.56 rows=300
api_stage component=quote stage=analysis_calculation outcome=ok duration_ms=45.67 rows=300
api_stage component=quote stage=industry_metadata outcome=ok duration_ms=234.56
api_stage component=stock_advice stage=history_fetch_300 outcome=ok duration_ms=789.01 rows=300
data_stage stage=us_yahoo outcome=unavailable duration_ms=16002.34 attempts=2 rows=0
data_stage stage=us_stooq outcome=ok duration_ms=1234.56 rows=300
data_stage stage=us_nasdaq outcome=ok duration_ms=567.89 rows=15
```

These records intentionally omit ticker symbols, URLs, request parameters, credentials, and payloads. Provider timings cover Yahoo's two-domain attempt group, Stooq, and Nasdaq's asset-class fallback group. Use them to distinguish upstream wait from local calculation time; they do not change provider order, timeouts, retry behavior, data selection, cache policy, or API responses.

## Safety constraints

- No strategy, indicator, valuation, cache TTL, or data-source behavior changes in this baseline PR.
- No raw request URLs, query strings, tokens, account IDs, or payloads in timing logs.
- Keep `API_PERF_LOGGING` disabled unless collecting a baseline.
- Do not claim a performance improvement until before/after measurements are available.
