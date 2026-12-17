from datetime import date, timedelta

import pytest

from trading_tool.long_term_value import (
    AnnualFinancial,
    FinancialDataError,
    SECProvider,
    TuShareProvider,
    _latest_tushare_annual,
    build_long_term_metrics,
    classify_fcf_trend,
    compute_cagr,
    forecast_fcf_per_share_cagr,
    historical_fcf_per_share_cagr,
    parse_sec_companyfacts,
    select_sec_financial_records_as_of,
    parse_tushare_annual_financials,
    normalize_announcement_date,
    risk_adjusted_annual_return,
    forecast_fcf_per_share_from_history,
)


def _annual(year, cfo, capex, shares, basis="reported_diluted_weighted_average"):
    return AnnualFinancial(
        ticker="TEST", fiscal_year=year, cfo=cfo, capex=capex,
        diluted_shares=shares, currency="USD", amount_unit="USD",
        share_count_basis=basis, source="fixture",
    )


def test_fcf_and_fcf_per_share_use_capex_as_cash_outflow():
    row = _annual(2025, 1_000, -200, 100)
    assert row.fcf == 800
    assert row.fcf_per_share == 8


def test_missing_fields_do_not_turn_into_zero():
    row = _annual(2025, 100, None, 10)
    assert row.fcf is None
    assert row.fcf_per_share is None


@pytest.mark.parametrize("start,end", [(0, 10), (-2, 10), (10, 0), (10, -1)])
def test_cagr_rejects_non_positive_endpoints(start, end):
    result = compute_cagr(start, end, 5)
    assert result["value"] is None
    assert result["status"] == "not_applicable"


def test_cagr_calculates_compound_growth():
    result = compute_cagr(100, 200, 5)
    assert result["status"] == "ok"
    assert result["value"] == pytest.approx(2 ** 0.2 - 1)


def test_historical_cagr_requires_exact_five_year_span_and_complete_endpoints():
    records = [_annual(y, 100 * (1.1 ** (y - 2020)), 0, 10)
               for y in range(2020, 2026)]
    result = historical_fcf_per_share_cagr(records)
    assert result["status"] == "ok"
    assert result["value"] == pytest.approx(1.1 - 1)
    assert historical_fcf_per_share_cagr(records[:-1])["status"] == "missing_data"


def test_forecast_includes_share_dilution_and_is_explicitly_assumption_based():
    result = forecast_fcf_per_share_cagr(10, annual_fcf_growth=0.12,
                                         annual_share_dilution=0.02, years=5)
    assert result["status"] == "assumption_based"
    assert result["value"] == pytest.approx((1.12 / 1.02) - 1)
    assert result["terminal_fcf_per_share"] == pytest.approx(
        10 * (1.12 / 1.02) ** 5
    )


def test_forecast_validation_flags_proxy_shares_and_high_growth():
    from trading_tool.long_term_value import validate_forecast_quality

    records = [AnnualFinancial(
        ticker="600519.SH", fiscal_year=year, cfo=100 + year, capex=10,
        diluted_shares=20, currency="CNY", amount_unit="CNY",
        share_count_basis="diluted_eps_derived_proxy", source="fixture",
        revenue=200 + year,
    ) for year in range(2020, 2026)]
    result = validate_forecast_quality(records, {"value": 0.18, "status": "model_based"})
    assert result["status"] == "caution"
    assert "估算股数" in result["interpretation"]
    assert "增长预测较高" in result["interpretation"]


def test_forecast_validation_explains_negative_growth_and_trend_conflict():
    from trading_tool.long_term_value import validate_forecast_quality

    records = [_annual(year, 100 + (year - 2020) * 10, 10, 10)
               for year in range(2020, 2026)]
    result = validate_forecast_quality(records, {"value": -0.05, "status": "model_based"})
    assert result["status"] == "caution"
    assert "收缩" in result["interpretation"]
    assert "改善方向不同" in result["interpretation"]


def test_forecast_refuses_negative_or_zero_base_fcf():
    for base in (None, 0, -1):
        result = forecast_fcf_per_share_cagr(base, 0.1)
        assert result["value"] is None
        assert result["status"] in {"missing_data", "not_applicable"}


def test_forecast_rejects_impossible_growth_rate():
    with pytest.raises(ValueError):
        forecast_fcf_per_share_cagr(10, -1.0)


def test_risk_adjusted_return_checks_probabilities_and_prices():
    with pytest.raises(ValueError):
        risk_adjusted_annual_return(100, [
            {"probability": 0.5, "terminal_price": 100},
        ])
    with pytest.raises(ValueError):
        risk_adjusted_annual_return(0, [
            {"probability": 1, "terminal_price": 100},
        ])


def test_risk_adjusted_return_penalizes_downside_scenarios():
    scenarios = [
        {"name": "bear", "probability": 0.25, "terminal_price": 70, "dividends_per_share": 0},
        {"name": "base", "probability": 0.50, "terminal_price": 130, "dividends_per_share": 5},
        {"name": "bull", "probability": 0.25, "terminal_price": 180, "dividends_per_share": 5},
    ]
    result = risk_adjusted_annual_return(100, scenarios, years=5)
    assert result["status"] == "scenario_based"
    assert result["risk_adjusted_annual_return"] < result["expected_annual_return"]
    assert len(result["scenarios"]) == 3


def test_risk_adjusted_return_with_zero_penalty_equals_expected_return():
    result = risk_adjusted_annual_return(100, [
        {"probability": 0.5, "terminal_price": 90},
        {"probability": 0.5, "terminal_price": 130},
    ], downside_penalty=0)
    assert result["risk_adjusted_annual_return"] == pytest.approx(
        result["expected_annual_return"]
    )


def test_sec_parser_uses_latest_split_adjusted_share_fact_but_first_cashflow_fact():
    payload = {"facts": {"us-gaap": {
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [
            {"start": "2024-01-01", "end": "2024-12-31", "val": 100,
             "form": "10-K", "filed": "2025-02-01"},
            {"start": "2024-01-01", "end": "2024-12-31", "val": 120,
             "form": "10-K", "filed": "2025-04-01"},
            {"start": "2025-01-01", "end": "2025-03-31", "val": 20,
             "form": "10-Q", "filed": "2025-05-01"},
        ]}},
        "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [
            {"start": "2024-01-01", "end": "2024-12-31", "val": 30,
             "form": "10-K", "filed": "2025-02-01"},
        ]}},
        "WeightedAverageNumberOfDilutedSharesOutstanding": {"units": {"shares": [
            {"start": "2024-01-01", "end": "2024-12-31", "val": 10,
             "form": "10-K", "filed": "2025-02-01"},
            {"start": "2024-01-01", "end": "2024-12-31", "val": 30,
             "form": "10-K", "filed": "2025-04-01"},
        ]}},
        "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [
            {"start": "2024-01-01", "end": "2024-12-31", "val": 1000,
             "form": "10-K", "filed": "2025-02-01"},
        ]}},
    }}}
    rows = parse_sec_companyfacts("ETN", payload, 2024, 2024)
    assert len(rows) == 1
    assert rows[0].cfo == 100
    assert rows[0].sec_fact_history["cfo"][0]["filed"] == "2025-02-01"
    assert rows[0].sec_fact_history["cfo"][1]["filed"] == "2025-04-01"
    assert rows[0].capex == 30
    assert rows[0].diluted_shares == 30
    assert rows[0].fcf_per_share == pytest.approx(70 / 30)
    assert rows[0].revenue == 1000



def test_sec_point_in_time_selection_uses_only_facts_filed_by_cutoff():
    payload = {"facts": {"us-gaap": {
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [
            {"start": "2024-01-01", "end": "2024-12-31", "val": 100,
             "form": "10-K", "filed": "2025-02-01", "accn": "0001"},
            {"start": "2024-01-01", "end": "2024-12-31", "val": 120,
             "form": "10-K", "filed": "2025-04-01", "accn": "0002"},
        ]}},
        "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [
            {"start": "2024-01-01", "end": "2024-12-31", "val": 30,
             "form": "10-K", "filed": "2025-02-01", "accn": "0001"},
        ]}},
        "WeightedAverageNumberOfDilutedSharesOutstanding": {"units": {"shares": [
            {"start": "2024-01-01", "end": "2024-12-31", "val": 10,
             "form": "10-K", "filed": "2025-02-01", "accn": "0001"},
        ]}},
        "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [
            {"start": "2024-01-01", "end": "2024-12-31", "val": 1000,
             "form": "10-K", "filed": "2025-02-01", "accn": "0001"},
        ]}},
    }}}
    rows = parse_sec_companyfacts("ETN", payload, 2024, 2024)
    before_restatement = select_sec_financial_records_as_of(rows, date(2025, 3, 1))
    after_restatement = select_sec_financial_records_as_of(rows, date(2025, 5, 1))
    assert before_restatement[0].cfo == 100
    assert before_restatement[0].announcement_date == "2025-02-01"
    assert after_restatement[0].cfo == 120
    assert after_restatement[0].diluted_shares == 10
    assert after_restatement[0].announcement_date == "2025-04-01"


def test_sec_point_in_time_selection_omits_legacy_rows_without_provenance():
    legacy = _annual(2024, 100, 20, 10)
    assert select_sec_financial_records_as_of([legacy], date(2025, 1, 1)) == []

def test_sec_parser_keeps_missing_fields_null_not_zero():
    rows = parse_sec_companyfacts("ASTS", {"facts": {"us-gaap": {}}}, 2024, 2024)
    assert rows[0].fcf is None
    assert rows[0].fcf_per_share is None


def test_sec_provider_requires_identifiable_user_agent_and_uses_timeout():
    with pytest.raises(ValueError):
        SECProvider("not-an-email")
    class Response:
        def raise_for_status(self): pass
        def json(self): return {"facts": {"us-gaap": {}}}
    class Session:
        def get(self, url, **kwargs):
            assert url.endswith("CIK0001551182.json")
            assert kwargs["timeout"] == 7
            assert "@" in kwargs["headers"]["User-Agent"]
            return Response()
    rows = SECProvider("Autopilot contact@example.com", timeout=7,
                       session=Session()).fetch_annual_financials(
                           "ETN", years=2, as_of=date(2026, 6, 1))
    assert [r.fiscal_year for r in rows] == [2024, 2025]


def test_tushare_latest_annual_prefers_update_flag_and_ignores_interim_periods():
    records = [
        {"end_date": "20241231", "ann_date": "20250301", "update_flag": "0", "n": 1},
        {"end_date": "20241231", "ann_date": "20250401", "update_flag": "1", "n": 2},
        {"end_date": "20240930", "ann_date": "20241030", "update_flag": "1", "n": 3},
    ]
    selected = _latest_tushare_annual(records, 2024, 2024)
    assert selected[2024]["n"] == 2


def test_tushare_parser_marks_diluted_eps_share_count_as_proxy():
    cashflow = [{
        "end_date": "20241231", "ann_date": "20250301",
        "n_cashflow_act": 1000, "c_pay_acq_const_fiolta": 200,
        "update_flag": "1",
    }]
    income = [{
        "end_date": "20241231", "ann_date": "20250301",
        "n_income_attr_p": 500, "diluted_eps": 2.5, "total_revenue": 2000,
        "update_flag": "1",
    }]
    row = parse_tushare_annual_financials("600519.SH", cashflow, income, 2024, 2024)[0]
    assert row.fcf == 8_000_000
    assert row.diluted_shares == 2_000_000
    assert row.fcf_per_share == 4
    assert row.share_count_basis == "diluted_eps_derived_proxy"
    assert row.revenue == 20_000_000
    assert row.amount_unit == "CNY"
    assert row.announcement_date == "2025-03-01"


def test_tushare_parser_does_not_use_nine_month_ytd_as_annual_data():
    cashflow = [{"end_date": "20240930", "ann_date": "20241030",
                 "n_cashflow_act": 900, "c_pay_acq_const_fiolta": 100}]
    rows = parse_tushare_annual_financials("300750.SZ", cashflow, [], 2024, 2024)
    assert rows[0].cfo is None
    assert rows[0].fcf is None


def test_tushare_provider_raises_provider_error_and_uses_token():
    class Response:
        def raise_for_status(self): pass
        def json(self): return {"code": 2002, "msg": "invalid token"}
    class Session:
        def post(self, url, **kwargs):
            assert kwargs["json"]["token"] == "secret"
            assert kwargs["timeout"] == 9
            return Response()
    provider = TuShareProvider("secret", timeout=9, session=Session())
    with pytest.raises(FinancialDataError):
        provider.fetch_annual_financials("600519.SH", years=1,
                                         as_of=date(2026, 1, 1))


def test_metrics_do_not_auto_invent_forecast_or_risk_estimate():
    rows = [_annual(y, 1000 + (y - 2020) * 100, 100, 100)
            for y in range(2020, 2026)]
    result = build_long_term_metrics(rows)
    assert result["forecast_5y_fcf_per_share_cagr"]["status"] == "missing_data"
    assert result["risk_adjusted_5y_annual_return"]["status"] == "not_configured"
    assert result["data_quality"] == "partial_history"


def test_metrics_flag_proxy_share_count_quality():
    row = AnnualFinancial(
        ticker="TEST", fiscal_year=2025, cfo=100, capex=10,
        diluted_shares=10, currency="USD", amount_unit="USD",
        share_count_basis="diluted_eps_derived_proxy",
        source="fixture", revenue=100,
    )
    assert build_long_term_metrics([row])["data_quality"] == "proxy_share_count"


def test_history_based_forecast_uses_revenue_growth_fcf_margin_and_share_dilution():
    rows = []
    for year in range(2020, 2026):
        n = year - 2020
        revenue = 1000 * (1.10 ** n)
        shares = 100 * (1.01 ** n)
        rows.append(AnnualFinancial(
            ticker="TEST", fiscal_year=year, cfo=revenue * 0.25,
            capex=revenue * 0.05, diluted_shares=shares, currency="USD",
            amount_unit="USD", share_count_basis="reported_diluted_weighted_average",
            source="fixture", revenue=revenue,
        ))
    result = forecast_fcf_per_share_from_history(rows, years=5)
    assert result["status"] == "model_based"
    assert result["assumptions"]["revenue_cagr"] == pytest.approx(0.10)
    assert result["assumptions"]["median_historical_fcf_margin"] == pytest.approx(0.20)
    assert result["assumptions"]["diluted_share_cagr"] == pytest.approx(0.01)
    assert result["value"] == pytest.approx(1.10 / 1.01 - 1)


def test_history_based_forecast_refuses_negative_fcf_margin():
    rows = []
    for year in range(2020, 2026):
        rows.append(AnnualFinancial(
            ticker="TEST", fiscal_year=year, cfo=10, capex=20,
            diluted_shares=100, currency="USD", amount_unit="USD",
            share_count_basis="reported_diluted_weighted_average",
            source="fixture", revenue=100,
        ))
    result = forecast_fcf_per_share_from_history(rows)
    assert result["status"] == "not_applicable"
    assert result["value"] is None


def test_build_metrics_derives_both_five_year_indicators_when_inputs_exist():
    rows = []
    for year in range(2020, 2026):
        n = year - 2020
        revenue = 1000 * (1.10 ** n)
        shares = 100 * (1.01 ** n)
        rows.append(AnnualFinancial(
            ticker="TEST", fiscal_year=year, cfo=revenue * 0.25,
            capex=revenue * 0.05, diluted_shares=shares, currency="USD",
            amount_unit="USD", share_count_basis="reported_diluted_weighted_average",
            source="fixture", revenue=revenue,
        ))
    result = build_long_term_metrics(rows, current_price=100)
    assert result["forecast_5y_fcf_per_share_cagr"]["status"] == "model_based"
    risk = result["risk_adjusted_5y_annual_return"]
    assert risk["status"] == "scenario_based"
    assert risk["model"] == "dcf_implied_exit_multiple"
    assert risk["valuation_quality"] == "assumption_based"
    assert len(risk["scenarios"]) == 3


def test_risk_adjusted_fcf_return_refuses_negative_current_fcf():
    from trading_tool.long_term_value import risk_adjusted_return_from_fcf
    result = risk_adjusted_return_from_fcf(100, -1, 2)
    assert result["status"] == "not_applicable"



def test_tushare_provider_success_fetches_both_statements_and_parses_annual_record():
    class Response:
        def __init__(self, body): self.body = body
        def raise_for_status(self): pass
        def json(self): return self.body

    class Session:
        def __init__(self): self.calls = []
        def post(self, url, **kwargs):
            self.calls.append(kwargs["json"]["api_name"])
            api = kwargs["json"]["api_name"]
            if api == "cashflow":
                return Response({"code": 0, "data": {
                    "fields": ["end_date", "ann_date", "n_cashflow_act",
                               "c_pay_acq_const_fiolta", "update_flag"],
                    "items": [["20251231", "20260320", 1000, 200, "1"]],
                }})
            return Response({"code": 0, "data": {
                "fields": ["end_date", "ann_date", "total_revenue",
                           "n_income_attr_p", "diluted_eps", "update_flag"],
                "items": [["20251231", "20260320", 2000, 500, 2.5, "1"]],
            }})

    session = Session()
    rows = TuShareProvider("token", session=session).fetch_annual_financials(
        "600519.SH", years=1, as_of=date(2026, 12, 1)
    )
    assert session.calls == ["cashflow", "income"]
    assert len(rows) == 1
    assert rows[0].fiscal_year == 2025
    assert rows[0].fcf_per_share == pytest.approx(4)
    assert rows[0].revenue == 20_000_000
    assert rows[0].cfo == 10_000_000
    assert rows[0].diluted_shares == 2_000_000
    assert rows[0].amount_unit == "CNY"
    assert rows[0].announcement_date == "2026-03-20"


def test_sec_provider_retries_rate_limit_with_backoff(monkeypatch):
    from trading_tool import long_term_value as module
    sleeps = []
    monkeypatch.setattr(module.time, "sleep", lambda seconds: sleeps.append(seconds))
    class Response:
        def __init__(self, status): self.status_code = status; self.headers = {}
        def raise_for_status(self):
            if self.status_code == 429:
                raise module.requests.HTTPError("rate limited")
        def json(self): return {"facts": {"us-gaap": {}}}
    class Session:
        def __init__(self): self.calls = 0
        def get(self, *args, **kwargs):
            self.calls += 1
            return Response(429 if self.calls == 1 else 200)
    session = Session()
    provider = SECProvider("Autopilot contact@example.com", session=session,
                           min_interval=0, max_retries=2)
    rows = provider.fetch_annual_financials("ETN", years=1, as_of=date(2026, 6, 1))
    assert len(rows) == 1
    assert session.calls == 2
    assert sleeps == [1]


def test_metrics_flag_partial_history_when_required_fields_are_missing():
    complete = AnnualFinancial(
        ticker="TEST", fiscal_year=2024, cfo=100, capex=10,
        diluted_shares=10, currency="USD", amount_unit="USD",
        share_count_basis="reported_diluted_weighted_average",
        source="fixture", revenue=100,
    )
    incomplete = AnnualFinancial(
        ticker="TEST", fiscal_year=2025, cfo=-100, capex=20,
        diluted_shares=None, currency="USD", amount_unit="USD",
        share_count_basis="reported_diluted_weighted_average",
        source="fixture", revenue=None,
    )
    assert build_long_term_metrics([complete, incomplete])["data_quality"] == "partial_history"


@pytest.mark.parametrize("previous,latest,expected", [
    (-100, -60, "negative_narrowing"),
    (-60, -100, "negative_widening"),
    (-100, 20, "turned_positive"),
    (20, -10, "turned_negative"),
    (100, 140, "positive_improving"),
    (140, 100, "positive_declining"),
])
def test_classify_fcf_trend_handles_negative_and_sign_changes(previous, latest, expected):
    rows = [_annual(2024, previous, 0, 10), _annual(2025, latest, 0, 10)]
    result = classify_fcf_trend(rows)
    assert result["status"] == expected
    assert result["latest_fcf"] == latest
    assert result["previous_fcf"] == previous


def test_classify_fcf_trend_requires_two_consecutive_complete_years():
    rows = [_annual(2023, -100, 0, 10), _annual(2025, -60, 0, 10)]
    assert classify_fcf_trend(rows)["status"] == "missing_data"
    rows = [_annual(2024, 100, None, 10), _annual(2025, -60, 0, 10)]
    assert classify_fcf_trend(rows)["status"] == "missing_data"


def test_historical_cagr_rejects_window_with_intermediate_negative_fcf():
    records = [_annual(y, 100, 0, 10) for y in range(2020, 2026)]
    records[1] = _annual(2021, -50, 0, 10)
    result = historical_fcf_per_share_cagr(records)
    assert result["value"] is None
    assert result["status"] == "not_applicable"
    assert "2021" in result["reason"]


def test_historical_cagr_rejects_missing_intermediate_fcf():
    records = [_annual(y, 100, 0, 10) for y in range(2020, 2026)]
    records[2] = _annual(2022, 100, None, 10)
    result = historical_fcf_per_share_cagr(records)
    assert result["value"] is None
    assert result["status"] == "missing_data"



@pytest.mark.parametrize("penalty", [float("nan"), float("inf"), float("-inf"), -0.01])
def test_risk_adjusted_return_rejects_non_finite_or_negative_penalty(penalty):
    with pytest.raises(ValueError):
        risk_adjusted_annual_return(
            100,
            [{"probability": 1.0, "terminal_price": 120}],
            downside_penalty=penalty,
        )


def test_risk_adjusted_return_accepts_zero_penalty_and_zero_terminal_value():
    result = risk_adjusted_annual_return(
        100,
        [{"probability": 1.0, "terminal_price": 0, "dividends_per_share": 0}],
        downside_penalty=0,
    )
    assert result["expected_annual_return"] == pytest.approx(-1.0)
    assert result["risk_adjusted_annual_return"] == pytest.approx(-1.0)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_cagr_and_explicit_forecast_reject_non_finite_inputs(value):
    assert compute_cagr(value, 10)["status"] == "missing_data"
    forecast = forecast_fcf_per_share_cagr(10, annual_fcf_growth=value)
    assert forecast["status"] == "missing_data"
    assert forecast["value"] is None


def test_risk_adjusted_return_rejects_non_finite_scenario_inputs():
    for field in ("probability", "terminal_price", "dividends_per_share"):
        scenario = {
            "probability": 1.0,
            "terminal_price": 100.0,
            "dividends_per_share": 0.0,
        }
        scenario[field] = float("nan")
        with pytest.raises(ValueError):
            risk_adjusted_annual_return(100, [scenario])



@pytest.mark.parametrize(
    "raw,expected",
    [
        ("20260320", "2026-03-20"),
        ("2026-03-20", "2026-03-20"),
        ("2026-03-20T10:30:00Z", "2026-03-20"),
        (None, None),
        ("not-a-date", None),
    ],
)
def test_announcement_dates_normalize_to_iso(raw, expected):
    assert normalize_announcement_date(raw) == expected



def test_forecast_validation_flags_large_jump_in_proxy_share_count():
    from trading_tool.long_term_value import validate_forecast_quality

    records = [
        AnnualFinancial(
            ticker="300750.SZ", fiscal_year=2021, cfo=100, capex=20,
            diluted_shares=2_300, currency="CNY", amount_unit="CNY",
            share_count_basis="diluted_eps_derived_proxy", source="test",
            revenue=500,
        ),
        AnnualFinancial(
            ticker="300750.SZ", fiscal_year=2022, cfo=200, capex=40,
            diluted_shares=4_300, currency="CNY", amount_unit="CNY",
            share_count_basis="diluted_eps_derived_proxy", source="test",
            revenue=1_000,
        ),
    ]
    result = validate_forecast_quality(records, {"value": 0.10})
    assert result["status"] == "caution"
    assert any("股数存在年度大幅跳变" in item for item in result["checks"] + [result["interpretation"]])
    assert any("2021-2022 年 +87.0%" in item for item in result["checks"])


def test_forecast_validation_does_not_flag_small_proxy_share_changes():
    from trading_tool.long_term_value import validate_forecast_quality

    records = [
        AnnualFinancial(
            ticker="TEST", fiscal_year=2021, cfo=100, capex=20,
            diluted_shares=2_300, currency="CNY", amount_unit="CNY",
            share_count_basis="diluted_eps_derived_proxy", source="test",
            revenue=500,
        ),
        AnnualFinancial(
            ticker="TEST", fiscal_year=2022, cfo=100, capex=20,
            diluted_shares=2_350, currency="CNY", amount_unit="CNY",
            share_count_basis="diluted_eps_derived_proxy", source="test",
            revenue=520,
        ),
    ]
    result = validate_forecast_quality(records, {"value": 0.10})
    assert not any("股数跳变" in item for item in result["checks"])


def _forecast_window_with_margins(margins, bases=None):
    rows = []
    bases = bases or ["reported_diluted_weighted_average"] * 6
    for index, year in enumerate(range(2020, 2026)):
        revenue = 1000 * (1.08 ** index)
        fcf = revenue * margins[index]
        rows.append(AnnualFinancial(
            ticker="TEST", fiscal_year=year, cfo=fcf + 100,
            capex=100, diluted_shares=100 * (1.01 ** index),
            currency="USD", amount_unit="USD", share_count_basis=bases[index],
            source="fixture", revenue=revenue,
        ))
    return rows


def test_history_forecast_refuses_missing_intermediate_fiscal_year():
    rows = _forecast_window_with_margins([0.15] * 6)
    rows = [row for row in rows if row.fiscal_year != 2022]
    result = forecast_fcf_per_share_from_history(rows)
    assert result["value"] is None
    assert result["status"] == "missing_data"
    assert "2022" in result["reason"]


@pytest.mark.parametrize("field", ["cfo", "capex", "diluted_shares", "revenue"])
def test_history_forecast_refuses_incomplete_required_annual_fields(field):
    rows = _forecast_window_with_margins([0.15] * 6)
    row = rows[2]
    rows[2] = AnnualFinancial(
        **{**row.__dict__, field: None}
    )
    result = forecast_fcf_per_share_from_history(rows)
    assert result["value"] is None
    assert result["status"] == "missing_data"
    assert "2022" in result["reason"]


def test_history_forecast_refuses_share_count_basis_change():
    rows = _forecast_window_with_margins(
        [0.15] * 6,
        ["reported_diluted_weighted_average"] * 5 + ["diluted_eps_derived_proxy"],
    )
    result = forecast_fcf_per_share_from_history(rows)
    assert result["value"] is None
    assert result["status"] == "caution"
    assert "股数口径发生变化" in result["reason"]


def test_forecast_validation_flags_fcf_margin_instability():
    from trading_tool.long_term_value import validate_forecast_quality

    rows = _forecast_window_with_margins([0.30, 0.28, 0.25, 0.08, 0.05, 0.03])
    result = validate_forecast_quality(
        rows, {"value": 0.08, "status": "model_based"}
    )
    assert result["status"] == "caution"
    assert any("FCF/收入范围" in item or "FCF/收入区间" in item
               for item in result["checks"])
    assert any("最近三年 FCF 利润率" in item
               for item in result["interpretation"].split("；"))


def test_forecast_validation_flags_share_count_methodology_change():
    from trading_tool.long_term_value import validate_forecast_quality

    rows = _forecast_window_with_margins(
        [0.15] * 6,
        ["reported_diluted_weighted_average"] * 5 + ["diluted_eps_derived_proxy"],
    )
    result = validate_forecast_quality(
        rows, {"value": 0.08, "status": "model_based"}
    )
    assert result["status"] == "caution"
    assert any("股数来源变化" in item for item in result["checks"])



def test_risk_adjusted_fcf_return_uses_independent_dcf_exit_multiple_and_is_price_sensitive():
    from trading_tool.long_term_value import risk_adjusted_return_from_fcf

    cheap = risk_adjusted_return_from_fcf(50.0, 5.0, 8.0)
    fair = risk_adjusted_return_from_fcf(100.0, 5.0, 8.0)
    expensive = risk_adjusted_return_from_fcf(200.0, 5.0, 8.0)
    assert cheap["status"] == fair["status"] == expensive["status"] == "scenario_based"
    assert cheap["risk_adjusted_annual_return"] > fair["risk_adjusted_annual_return"]
    assert fair["risk_adjusted_annual_return"] > expensive["risk_adjusted_annual_return"]
    assert cheap["model"] == "dcf_implied_exit_multiple"
    assert cheap["valuation_quality"] == "assumption_based"
    assert len(cheap["scenarios"]) == 3
    assert cheap["scenarios"][0]["exit_multiple"] != pytest.approx(50.0 / 5.0)


def test_risk_adjusted_fcf_return_refuses_invalid_fcf_and_forecast():
    from trading_tool.long_term_value import risk_adjusted_return_from_fcf

    assert risk_adjusted_return_from_fcf(100, -1, 8)["status"] == "not_applicable"
    assert risk_adjusted_return_from_fcf(100, 5, None)["status"] == "not_applicable"



def test_historical_multiple_return_uses_pit_percentiles_and_reports_sample_quality():
    from trading_tool.long_term_value import risk_adjusted_return_from_historical_multiples

    multiples = [float(value) for value in range(10, 110)]
    result = risk_adjusted_return_from_historical_multiples(
        current_price=100, terminal_fcf_per_share=10,
        historical_p_fcf_multiples=multiples, minimum_observations=50,
    )
    assert result["status"] == "scenario_based"
    assert result["model"] == "pit_historical_p_fcf_percentiles"
    assert result["valuation_quality"] == "historical_pit_calibrated"
    assert result["model_role"] == "cross_check_only"
    assert result["recommended_for_primary_forecast"] is False
    assert result["historical_observation_count"] == 100
    assert result["historical_multiple_percentiles"]["p25"] < result["historical_multiple_percentiles"]["p50"]
    assert result["historical_multiple_percentiles"]["p50"] < result["historical_multiple_percentiles"]["p75"]
    assert len(result["scenarios"]) == 3
    assert result["scenarios"][0]["exit_multiple"] == pytest.approx(34.75)


def test_historical_multiple_return_refuses_insufficient_history():
    from trading_tool.long_term_value import risk_adjusted_return_from_historical_multiples

    result = risk_adjusted_return_from_historical_multiples(
        current_price=100, terminal_fcf_per_share=10,
        historical_p_fcf_multiples=[10, 20, 30], minimum_observations=252,
    )
    assert result["status"] == "insufficient_history"
    assert result["historical_observation_count"] == 3


def test_historical_multiple_return_filters_invalid_values_and_is_price_sensitive():
    from trading_tool.long_term_value import risk_adjusted_return_from_historical_multiples

    multiples = [10, 20, 30, 40, 50, float("nan"), -1, None]
    cheap = risk_adjusted_return_from_historical_multiples(
        50, 8, multiples, minimum_observations=5
    )
    expensive = risk_adjusted_return_from_historical_multiples(
        100, 8, multiples, minimum_observations=5
    )
    assert cheap["historical_observation_count"] == 5
    assert cheap["risk_adjusted_annual_return"] > expensive["risk_adjusted_annual_return"]


def test_multistage_fcf_return_uses_explicit_growth_fade_not_fixed_exit_multiple():
    from trading_tool.long_term_value import risk_adjusted_return_from_multistage_fcf

    result = risk_adjusted_return_from_multistage_fcf(
        current_price=100,
        current_fcf_per_share=5,
        forecast_5y_growth=0.10,
        scenarios=[{
            "name": "base", "probability": 1.0, "fcf_factor": 1.0,
            "cost_of_equity": 0.10, "terminal_growth": 0.025,
        }],
    )
    assert result["status"] == "scenario_based"
    assert result["model"] == "multi_stage_fcf_fade_dcf"
    assert result["market_exit_multiple_used"] is False
    assert result["scenarios"][0]["terminal_fcf_per_share"] == pytest.approx(5 * 1.1 ** 5)
    assert result["scenarios"][0]["exit_multiple"] > 0
    assert result["valuation_quality"] == "fundamental_assumption_based"


def test_multistage_fcf_value_increases_with_lower_discount_rate():
    from trading_tool.long_term_value import risk_adjusted_return_from_multistage_fcf

    def estimate(rate):
        return risk_adjusted_return_from_multistage_fcf(
            100, 5, 0.08,
            scenarios=[{
                "name": "base", "probability": 1.0, "fcf_factor": 1.0,
                "cost_of_equity": rate, "terminal_growth": 0.025,
            }],
        )["scenarios"][0]["terminal_price"]

    assert estimate(0.09) > estimate(0.11)


def test_multistage_fcf_rejects_invalid_discount_and_terminal_growth():
    from trading_tool.long_term_value import risk_adjusted_return_from_multistage_fcf

    result = risk_adjusted_return_from_multistage_fcf(
        100, 5, 0.08,
        scenarios=[{
            "name": "invalid", "probability": 1.0, "fcf_factor": 1.0,
            "cost_of_equity": 0.025, "terminal_growth": 0.03,
        }],
    )
    assert result["status"] == "not_applicable"


def test_multistage_fcf_rejects_invalid_growth_input():
    from trading_tool.long_term_value import risk_adjusted_return_from_multistage_fcf

    for growth in (None, -1.1, 1.1):
        result = risk_adjusted_return_from_multistage_fcf(100, 5, growth)
        assert result["status"] == "not_applicable"


def test_historical_pit_series_excludes_as_of_and_future_observations():
    from trading_tool.long_term_value import risk_adjusted_return_from_historical_pit_series

    as_of = date(2026, 12, 17)
    rows = [
        {"date": (as_of - timedelta(days=100 - i)).isoformat(), "p_fcf_proxy": 20 + i / 10}
        for i in range(100)
    ]
    rows.extend([
        {"date": as_of.isoformat(), "p_fcf_proxy": 999},
        {"date": (as_of + timedelta(days=1)).isoformat(), "p_fcf_proxy": 1000},
    ])
    result = risk_adjusted_return_from_historical_pit_series(
        100, 10, rows, as_of.isoformat(),
        lookback_days=120, sample_step=5, minimum_observations=10,
    )
    assert result["status"] == "scenario_based"
    assert result["model"] == "rolling_pit_historical_p_fcf_percentiles"
    assert result["as_of_date"] == as_of.isoformat()
    assert result["historical_sample_end"] < as_of.isoformat()
    assert result["historical_multiple_percentiles"]["p75"] < 100


def test_historical_pit_series_refuses_short_or_invalid_history():
    from trading_tool.long_term_value import risk_adjusted_return_from_historical_pit_series

    result = risk_adjusted_return_from_historical_pit_series(
        100, 10,
        [{"date": "2026-12-01", "p_fcf_proxy": 20},
         {"date": "bad-date", "p_fcf_proxy": 30},
         {"date": "2026-12-16", "p_fcf_proxy": -5}],
        "2026-12-17",
        lookback_days=365, sample_step=1, minimum_observations=24,
    )
    assert result["status"] == "insufficient_history"
    assert result["historical_observation_count"] == 1


def test_historical_pit_series_deduplicates_same_day_and_filters_future_data():
    from trading_tool.long_term_value import risk_adjusted_return_from_historical_pit_series

    as_of = date(2026, 12, 17)
    rows = []
    for i in range(40):
        day = as_of - timedelta(days=40 - i)
        rows.append({"date": day.isoformat(), "p_fcf_proxy": 15 + i})
        if i == 10:
            rows.append({"date": day.isoformat(), "p_fcf_proxy": 25})
    result = risk_adjusted_return_from_historical_pit_series(
        100, 10, rows, as_of.isoformat(),
        lookback_days=60, sample_step=1, minimum_observations=24,
    )
    assert result["status"] == "scenario_based"
    assert result["historical_observation_count"] == 40


def test_historical_pit_series_requires_three_year_monthly_sample_by_default():
    from trading_tool.long_term_value import risk_adjusted_return_from_historical_pit_series

    as_of = date(2026, 12, 17)
    rows = [
        {"date": (as_of - timedelta(days=30 - i)).isoformat(), "p_fcf_proxy": 20 + i}
        for i in range(25)
    ]
    result = risk_adjusted_return_from_historical_pit_series(
        100, 10, rows, as_of.isoformat(), lookback_days=60, sample_step=1,
    )
    assert result["status"] == "insufficient_history"
    assert result["minimum_observations"] == 36


def test_reverse_dcf_solves_market_implied_fcf_growth():
    from trading_tool.long_term_value import implied_5y_fcf_growth_from_price

    result = implied_5y_fcf_growth_from_price(
        current_price=407.17,
        current_fcf_per_share=6.8671,
        cost_of_equity=0.10,
        terminal_growth=0.025,
    )
    assert result["status"] == "ok"
    assert result["implied_5y_fcf_per_share_cagr"] == pytest.approx(0.3018, abs=0.001)
    assert result["intrinsic_value_at_implied_growth"] == pytest.approx(407.17, rel=1e-8)


def test_reverse_dcf_implied_growth_rises_with_market_price():
    from trading_tool.long_term_value import implied_5y_fcf_growth_from_price

    low_price = implied_5y_fcf_growth_from_price(300, 6.8, 0.10, 0.025)
    high_price = implied_5y_fcf_growth_from_price(450, 6.8, 0.10, 0.025)
    assert high_price["implied_5y_fcf_per_share_cagr"] > low_price["implied_5y_fcf_per_share_cagr"]


def test_reverse_dcf_reports_unbracketed_prices_and_invalid_discount_rates():
    from trading_tool.long_term_value import implied_5y_fcf_growth_from_price

    too_expensive = implied_5y_fcf_growth_from_price(
        1_000_000, 5, 0.10, 0.025,
    )
    invalid = implied_5y_fcf_growth_from_price(100, 5, 0.02, 0.03)
    assert too_expensive["status"] == "not_bracketed"
    assert invalid["status"] == "not_applicable"


def test_multistage_fcf_return_reports_market_implied_growth_gap():
    from trading_tool.long_term_value import risk_adjusted_return_from_multistage_fcf

    result = risk_adjusted_return_from_multistage_fcf(407.17, 6.8671, 0.077)
    base = next(row for row in result["scenarios"] if row["name"] == "base")
    assert base["market_implied_5y_fcf_per_share_cagr"] == pytest.approx(0.3018, abs=0.001)
    assert base["forecast_vs_market_implied_growth_gap"] < 0
