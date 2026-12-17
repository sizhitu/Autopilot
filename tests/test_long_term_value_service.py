from trading_tool.long_term_value_service import (
    build_long_term_value_payload,
    normalize_financial_ticker,
)


def test_normalize_financial_ticker_supports_us_and_china_symbols():
    assert normalize_financial_ticker("ETN") == "ETN"
    assert normalize_financial_ticker("AAPL.US") == "AAPL"
    assert normalize_financial_ticker("600519") == "600519.SH"
    assert normalize_financial_ticker("600519.SS") == "600519.SH"
    assert normalize_financial_ticker("300750.SZ") == "300750.SZ"
    assert normalize_financial_ticker("^GSPC") is None


def test_build_payload_recomputes_metrics_using_price_and_archive_records():
    records = []
    for year in range(2020, 2026):
        records.append({
            "ticker": "ETN",
            "fiscal_year": year,
            "cfo": 1200.0 + (year - 2020) * 100,
            "capex": 100.0,
            "diluted_shares": 100.0,
            "currency": "USD",
            "amount_unit": "USD",
            "share_count_basis": "reported_diluted_weighted_average",
            "source": "fixture",
            "revenue": 2000.0 + (year - 2020) * 100,
        })
    payload = build_long_term_value_payload({
        "ticker": "ETN",
        "fetched_at_utc": "2026-12-17T00:00:00Z",
        "records": records,
    }, current_price=30.0)

    assert payload["ticker"] == "ETN"
    assert payload["latest_fiscal_year"] == 2025
    assert payload["metrics"]["forecast_5y_fcf_per_share_cagr"]["status"] == "model_based"
    risk = payload["metrics"]["risk_adjusted_5y_annual_return"]
    assert risk["status"] == "scenario_based"
    assert risk["model"] == "dcf_implied_exit_multiple"
    assert len(risk["scenarios"]) == 3
    assert payload["metrics"]["fcf_trend"]["status"] == "positive_improving"


def test_build_payload_does_not_invent_risk_return_without_price():
    snapshot = {
        "records": [{
            "ticker": "AAPL",
            "fiscal_year": 2025,
            "cfo": 100.0,
            "capex": 10.0,
            "diluted_shares": 10.0,
            "currency": "USD",
            "amount_unit": "USD",
            "share_count_basis": "reported_diluted_weighted_average",
            "source": "fixture",
            "revenue": 200.0,
        }],
    }
    payload = build_long_term_value_payload(snapshot)
    assert payload["metrics"]["risk_adjusted_5y_annual_return"]["status"] == "not_configured"



def test_load_financial_snapshot_caches_success_for_fifteen_minutes(monkeypatch):
    import base64
    import json

    from trading_tool import long_term_value_service as service

    service._CACHE.clear()
    monkeypatch.setenv("DATA_REPO_TOKEN", "test-token")
    clock = [1_000.0]
    monkeypatch.setattr(service.time, "time", lambda: clock[0])
    calls = []
    payload = {"ticker": "ETN", "records": [{"fiscal_year": 2025}]}
    encoded = base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")

    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return json.dumps({"content": encoded}).encode("utf-8")

    def fake_urlopen(request, timeout):
        assert request.get_header("Authorization") == "Bearer test-token"
        assert timeout == 10
        calls.append(request.full_url)
        return Response()

    monkeypatch.setattr(service, "urlopen", fake_urlopen)
    first = service.load_financial_snapshot("ETN")
    clock[0] += 899
    second = service.load_financial_snapshot("ETN")
    assert first == second == payload
    assert len(calls) == 1

    clock[0] += 2
    third = service.load_financial_snapshot("ETN")
    assert third == payload
    assert len(calls) == 2
    service._CACHE.clear()
