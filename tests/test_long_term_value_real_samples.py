import json
from pathlib import Path

import pytest

from trading_tool.long_term_value import AnnualFinancial
from trading_tool.long_term_value_service import build_long_term_value_payload


_FIXTURE_PATH = Path(__file__).parent / "fixtures" / "long_term_value_real_samples.json"
_FIXTURES = json.loads(_FIXTURE_PATH.read_text(encoding="utf-8"))["snapshots"]


@pytest.mark.parametrize(
    "ticker,history_status,history_value,forecast_status,forecast_value,data_quality",
    [
        ("ETN", "ok", 0.07507153831663382, "model_based", 0.08672109918789217, "verified_fields"),
        ("ISRG", "ok", 0.1674120525349283, "model_based", 0.0771237945236507, "verified_fields"),
        ("ASTS", "missing_data", None, "missing_data", None, "partial_history"),
        ("600519_SH", "ok", 0.033697160209424926, "model_based", 0.17108671269262676, "proxy_share_count"),
        ("300750_SZ", "not_applicable", None, "caution", None, "partial_history_proxy_share_count"),
        ("002415_SZ", "ok", 0.09254456215753115, "model_based", -0.058593970541046314, "proxy_share_count"),
    ],
)
def test_real_cold_archive_samples_regression(
    ticker, history_status, history_value, forecast_status, forecast_value, data_quality
):
    snapshot = _FIXTURES[ticker]
    payload = build_long_term_value_payload({"records": snapshot["records"]})
    metrics = payload["metrics"]
    historical = metrics["historical_5y_fcf_per_share_cagr"]
    forecast = metrics["forecast_5y_fcf_per_share_cagr"]

    assert historical["status"] == history_status
    if history_value is None:
        assert historical["value"] is None
    else:
        assert historical["value"] == pytest.approx(history_value, abs=1e-8)

    assert forecast["status"] == forecast_status
    if ticker == "300750_SZ":
        assert "股数口径核实前不进行五年外推" in forecast["reason"]
    if forecast_value is None:
        assert forecast["value"] is None
    else:
        assert forecast["value"] == pytest.approx(forecast_value, abs=1e-8)

    assert metrics["data_quality"] == data_quality
    assert metrics["risk_adjusted_5y_annual_return"]["status"] == "not_configured"


def test_cat_historical_cagr_rejects_negative_intermediate_year_and_ignores_stale_snapshot_metric():
    snapshot = _FIXTURES["300750_SZ"]
    records = [
        AnnualFinancial(**{key: value for key, value in row.items()
                           if key in AnnualFinancial.__dataclass_fields__})
        for row in snapshot["records"]
    ]
    year_2021 = next(row for row in records if row.fiscal_year == 2021)
    assert year_2021.fcf_per_share < 0

    # The archived metrics field was produced by an older calculation and claimed +54.85%.
    payload = build_long_term_value_payload({
        "records": snapshot["records"],
        "metrics": {
            "historical_5y_fcf_per_share_cagr": {
                "status": "ok", "value": 0.5484585873184349
            }
        },
    })
    historical = payload["metrics"]["historical_5y_fcf_per_share_cagr"]
    assert historical["status"] == "not_applicable"
    assert historical["value"] is None
    assert "2021" in historical["reason"]


def test_asts_negative_fcf_does_not_generate_risk_adjusted_return():
    snapshot = _FIXTURES["ASTS"]
    payload = build_long_term_value_payload({"records": snapshot["records"]}, current_price=100)
    assert payload["latest_fcf_per_share"] < 0
    assert payload["metrics"]["risk_adjusted_5y_annual_return"]["status"] == "not_applicable"



def test_real_catl_sample_flags_proxy_share_count_discontinuity():
    snapshot = _FIXTURES["300750_SZ"]
    payload = build_long_term_value_payload({"records": snapshot["records"]})
    validation = payload["metrics"]["forecast_validation"]

    assert validation["status"] == "caution"
    assert any("股数跳变" in item and "2021-2022 年 +84.4%" in item
               for item in validation["checks"])


def test_forecast_validation_flags_large_gap_between_five_and_three_year_revenue_growth():
    from trading_tool.long_term_value import validate_forecast_quality

    snapshot = _FIXTURES["300750_SZ"]
    records = [
        AnnualFinancial(**{key: value for key, value in row.items()
                           if key in AnnualFinancial.__dataclass_fields__})
        for row in snapshot["records"]
    ]
    validation = validate_forecast_quality(
        records, {"value": 0.20, "status": "model_based"}
    )
    assert validation["status"] == "caution"
    assert any("收入增速窗口对比" in item for item in validation["checks"])
    assert any("过去五年 +53.1%" in item and "最近三年 +8.8%" in item
               for item in validation["checks"])


def test_forecast_validation_does_not_flag_consistent_revenue_growth_windows():
    from trading_tool.long_term_value import validate_forecast_quality

    snapshot = _FIXTURES["ETN"]
    records = [
        AnnualFinancial(**{key: value for key, value in row.items()
                           if key in AnnualFinancial.__dataclass_fields__})
        for row in snapshot["records"]
    ]
    validation = validate_forecast_quality(
        records, {"value": 0.08, "status": "model_based"}
    )
    assert not any("收入增速窗口对比" in item for item in validation["checks"])
