from datetime import date

from scripts.validate_financial_pit import (
    first_fully_disclosed_record,
    next_session_close,
    build_daily_pit_valuation_series,
    restore_split_adjusted_close,
)


def test_pit_selection_waits_until_all_required_facts_are_filed():
    from trading_tool.long_term_value import AnnualFinancial

    row = AnnualFinancial(
        ticker="ETN", fiscal_year=2024, cfo=100, capex=20,
        diluted_shares=10, currency="USD", amount_unit="USD",
        share_count_basis="reported_diluted_weighted_average",
        source="SEC fixture",
        sec_fact_history={
            "cfo": [{"filed": "2025-02-01", "accn": "1", "val": 100, "tag": "cfo", "unit": "USD"}],
            "capex": [{"filed": "2025-02-03", "accn": "2", "val": 20, "tag": "capex", "unit": "USD"}],
            "diluted_shares": [{"filed": "2025-02-05", "accn": "3", "val": 10, "tag": "shares", "unit": "shares"}],
        },
    )
    selected = first_fully_disclosed_record(row)
    assert selected is not None
    cutoff, pit_row, field_dates = selected
    assert cutoff == date(2025, 2, 5)
    assert pit_row.fcf == 80
    assert field_dates == {"cfo": "2025-02-01", "capex": "2025-02-03",
                           "diluted_shares": "2025-02-05"}


def test_pit_selection_uses_latest_restatement_known_by_cutoff():
    from trading_tool.long_term_value import AnnualFinancial

    row = AnnualFinancial(
        ticker="ETN", fiscal_year=2024, cfo=120, capex=20,
        diluted_shares=10, currency="USD", amount_unit="USD",
        share_count_basis="reported_diluted_weighted_average",
        source="SEC fixture",
        sec_fact_history={
            "cfo": [
                {"filed": "2025-02-01", "accn": "1", "val": 100, "tag": "cfo", "unit": "USD"},
                {"filed": "2025-04-01", "accn": "2", "val": 120, "tag": "cfo", "unit": "USD"},
            ],
            "capex": [{"filed": "2025-02-01", "accn": "1", "val": 20, "tag": "capex", "unit": "USD"}],
            "diluted_shares": [{"filed": "2025-02-01", "accn": "1", "val": 10, "tag": "shares", "unit": "shares"}],
        },
    )
    selected = first_fully_disclosed_record(row)
    assert selected is not None
    cutoff, pit_row, _ = selected
    assert cutoff == date(2025, 2, 1)
    assert pit_row.cfo == 100


def test_next_session_price_is_strictly_after_filing_cutoff():
    rows = [
        {"date": "2025-02-05", "close_as_traded_estimate": 100},
        {"date": "2025-02-06", "close_as_traded_estimate": 101},
    ]
    assert next_session_close(rows, date(2025, 2, 5))["date"] == "2025-02-06"




def test_split_restoration_uses_only_splits_after_the_price_date():
    splits = [
        {"timestamp": 200, "ratio": 3.0},
        {"timestamp": 300, "ratio": 2.0},
    ]
    restored, factor = restore_split_adjusted_close(10.0, 100, splits)
    assert factor == 6.0
    assert restored == 60.0
    restored_on_split_date, factor_on_split_date = restore_split_adjusted_close(10.0, 200, splits)
    assert factor_on_split_date == 2.0
    assert restored_on_split_date == 20.0


def test_next_session_close_skips_weekends_and_rejects_large_price_gaps():
    rows = [
        {"date": "2025-02-08", "close_as_traded_estimate": 100},
        {"date": "2025-02-10", "close_as_traded_estimate": 101},
    ]
    assert next_session_close(rows, date(2025, 2, 7))["date"] == "2025-02-10"
    assert next_session_close(
        [{"date": "2025-02-14", "close_as_traded_estimate": 101}],
        date(2025, 2, 7),
    ) is None


def test_yahoo_utc_midnight_timestamp_does_not_shift_session_to_previous_day():
    from datetime import datetime, timezone
    timestamp = int(datetime(2025, 2, 3, tzinfo=timezone.utc).timestamp())
    assert datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat() == "2025-02-03"


def test_daily_pit_series_uses_latest_public_facts_and_rolls_shares_through_splits():
    from trading_tool.long_term_value import AnnualFinancial

    record = AnnualFinancial(
        ticker="ETN", fiscal_year=2024, cfo=100, capex=20,
        diluted_shares=10, currency="USD", amount_unit="USD",
        share_count_basis="reported_diluted_weighted_average",
        source="SEC fixture",
        sec_fact_history={
            "cfo": [{"filed": "2025-02-06", "accn": "2", "val": 100, "tag": "cfo", "unit": "USD"}],
            "capex": [{"filed": "2025-02-06", "accn": "2", "val": 20, "tag": "capex", "unit": "USD"}],
            "diluted_shares": [{"filed": "2025-02-05", "accn": "1", "val": 10, "tag": "shares", "unit": "shares"}],
        },
    )
    prices = [
        {"date": "2025-02-07", "close_as_traded_estimate": 100 / 3},
        {"date": "2025-02-10", "close_as_traded_estimate": 40},
    ]
    splits = [{"date": "2025-02-07", "ratio": 3.0, "timestamp": 1}]
    series = build_daily_pit_valuation_series([record], prices, splits)
    assert len(series) == 2
    assert abs(series[0]["p_fcf_proxy"] - 12.5) < 1e-9
    assert series[0]["diluted_shares_in_session_units"] == 30
    assert series[1]["diluted_shares_in_session_units"] == 30
    assert series[1]["diluted_shares_filed_date"] == "2025-02-05"
    assert abs(series[1]["p_fcf_proxy"] - 15.0) < 1e-9


def test_forward_backtest_uses_trailing_history_only_and_adjusted_close_returns():
    from scripts.validate_financial_pit import build_forward_return_backtest

    prices = []
    valuations = []
    # 800 trading sessions; quarterly samples; enough trailing history.
    for i in range(800):
        day = f"2020-{(i // 28) % 12 + 1:02d}-{(i % 28) + 1:02d}"
        # Avoid requiring real calendar continuity in this pure index-based fixture.
        prices.append({"date": day, "adjusted_close_total_return": 100.0 + i})
        if i < 300:
            multiple = 20.0
        elif i < 550:
            multiple = 25.0
        else:
            multiple = 30.0
        valuations.append({"date": day, "p_fcf_proxy": multiple})

    report = build_forward_return_backtest(
        valuations, prices, horizons={"1y": 20}, sample_step=10, lookback=252
    )
    assert report["return_basis"].startswith("Yahoo adjusted close")
    assert report["sample_count"] > 0
    assert report["overlapping_samples"] is True
    assert all("max_drawdown" in row and "total_return" in row for row in report["samples"])
    assert all(group["count"] >= 0 for group in
               report["summary_by_horizon_and_valuation_bucket"]["1y"].values())


def test_forward_backtest_fails_closed_when_trailing_history_is_insufficient():
    from scripts.validate_financial_pit import build_forward_return_backtest

    prices = [{"date": f"2025-01-{i:02d}", "adjusted_close_total_return": 100 + i}
              for i in range(1, 20)]
    valuations = [{"date": row["date"], "p_fcf_proxy": 20.0} for row in prices]
    report = build_forward_return_backtest(
        valuations, prices, horizons={"1y": 2}, sample_step=1, lookback=252
    )
    assert report["sample_count"] == 0
    assert report["summary_by_horizon_and_valuation_bucket"]["1y"]["低估值（≤历史P25）"]["count"] == 0



def test_robustness_checks_include_annual_sampling_and_alternate_lookback():
    from scripts.validate_financial_pit import build_robustness_checks

    prices, valuations = [], []
    for i in range(1600):
        day = f"2020-{(i // 28) % 12 + 1:02d}-{(i % 28) + 1:02d}"
        prices.append({"date": day, "adjusted_close_total_return": 100.0 + i * 0.1})
        valuations.append({"date": day, "p_fcf_proxy": 20.0 + (i % 400) / 100.0})

    report = build_robustness_checks(valuations, prices)
    variants = report["variants"]
    assert set(variants) == {
        "baseline_quarterly_3y_lookback",
        "semiannual_3y_lookback",
        "annual_entries_3y_lookback",
        "quarterly_2y_lookback",
    }
    annual = variants["annual_non_overlapping_3y_lookback"]
    assert annual["sampling"]["step_trading_days"] == 252
    assert annual["overlapping_samples"] is True
    assert annual["overlapping_horizons"] == ["3y", "5y"]
    assert annual["non_overlapping_horizons"] == ["1y"]
    assert variants["quarterly_2y_lookback"]["sampling"]["lookback_trading_days"] == 504
    for variant in variants.values():
        for buckets in variant["summary_by_horizon_and_valuation_bucket"].values():
            for metrics in buckets.values():
                assert metrics["sample_quality"] in {
                    "insufficient", "small", "limited", "more_usable"
                }


def test_daily_pit_keeps_selected_fiscal_year_sec_provenance_attached():
    from trading_tool.long_term_value import AnnualFinancial

    older = AnnualFinancial(
        ticker="ETN", fiscal_year=2023, cfo=100, capex=20,
        diluted_shares=10, currency="USD", amount_unit="USD",
        share_count_basis="reported_diluted_weighted_average",
        source="SEC fixture",
        sec_fact_history={
            "cfo": [{"filed": "2024-02-01", "accn": "old", "val": 100, "tag": "cfo", "unit": "USD"}],
            "capex": [{"filed": "2024-02-01", "accn": "old", "val": 20, "tag": "capex", "unit": "USD"}],
            "diluted_shares": [{"filed": "2024-02-01", "accn": "old", "val": 10, "tag": "shares", "unit": "shares"}],
        },
    )
    newer = AnnualFinancial(
        ticker="ETN", fiscal_year=2024, cfo=120, capex=30,
        diluted_shares=11, currency="USD", amount_unit="USD",
        share_count_basis="reported_diluted_weighted_average",
        source="SEC fixture",
        sec_fact_history={
            "cfo": [{"filed": "2026-02-01", "accn": "new", "val": 120, "tag": "cfo", "unit": "USD"}],
            "capex": [{"filed": "2026-02-01", "accn": "new", "val": 30, "tag": "capex", "unit": "USD"}],
            "diluted_shares": [{"filed": "2026-02-01", "accn": "new", "val": 11, "tag": "shares", "unit": "shares"}],
        },
    )
    prices = [{"date": "2025-02-10", "close_as_traded_estimate": 100}]
    series = build_daily_pit_valuation_series([older, newer], prices, [])
    assert len(series) == 1
    assert series[0]["latest_public_fiscal_year"] == 2023
    assert series[0]["diluted_shares_filed_date"] == "2024-02-01"
    assert abs(series[0]["p_fcf_proxy"] - 12.5) < 1e-9
