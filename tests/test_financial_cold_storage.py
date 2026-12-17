import pytest
from datetime import date
from trading_tool.financial_cold_storage import AKShareProvider, _report_year, _unit_multiplier, format_ingest_warnings

class FakeAK:
    def stock_financial_report_sina(self, stock, symbol):
        if symbol == "现金流量表":
            return [
                {"报告日":"2024-12-31","单位":"元","经营活动产生的现金流量净额":"1,000,000",
                 "购建固定资产、无形资产和其他长期资产支付的现金":"200,000","公告日期":"2025-04-01"},
                {"报告日":"2024-09-30","单位":"元","经营活动产生的现金流量净额":"700,000"},
            ]
        return [{"报告日":"2024-12-31","单位":"元","营业总收入":"5,000,000",
                 "归属于母公司所有者的净利润":"900,000","稀释每股收益":"0.9",
                 "公告日期":"2025-04-01"}]

def test_akshare_provider_annual_rows_and_proxy_shares():
    rows=AKShareProvider(FakeAK()).fetch_annual_financials("600519.SH",1,date(2025,1,1))
    assert len(rows)==1
    row=rows[0]
    assert row.fiscal_year==2024
    assert row.fcf==800_000
    assert row.revenue==5_000_000
    assert row.diluted_shares==1_000_000
    assert row.share_count_basis=="diluted_eps_derived_proxy"
    assert row.announcement_date=="2025-04-01"
    assert row.amount_unit=="CNY"

def test_akshare_unit_conversion():
    assert _unit_multiplier({"单位":"万元"})==(10_000,"CNY")

def test_report_year_excludes_quarterly_rows():
    assert _report_year({"报告日":"2024-12-31"})==2024
    assert _report_year({"报告日":"2024-09-30"}) is None


def test_akshare_provider_paces_requests_and_retries(monkeypatch):
    import trading_tool.financial_cold_storage as module
    sleeps = []
    ticks = iter([0.0, 1.0, 4.0])
    monkeypatch.setattr(module.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(module.time, "sleep", lambda seconds: sleeps.append(seconds))
    class FakeAK:
        def __init__(self): self.calls = 0
        def stock_financial_report_sina(self, stock, symbol):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("temporary upstream error")
            return []
    provider = AKShareProvider(FakeAK(), min_interval=2, max_retries=1)
    try:
        provider._fetch_statement("600519", "现金流量表")
    except RuntimeError:
        pass
    # Retry backoff after the first failed request; next request observes the
    # configured minimum interval as well (the fake monotonic clock is controlled).
    assert provider._ak.calls == 2
    assert sleeps == [1, 1]


def test_akshare_provider_supports_current_symbol_indicator_signature():
    class CurrentAK:
        def __init__(self):
            self.calls = []
        def stock_financial_report_sina(self, symbol, indicator):
            self.calls.append((symbol, indicator))
            if indicator == "现金流量表":
                return [{
                    "报告日": "2024-12-31", "单位": "元",
                    "经营活动产生的现金流量净额": 1_000_000,
                    "购建固定资产、无形资产和其他长期资产支付的现金": 200_000,
                }]
            return [{
                "报告日": "2024-12-31", "单位": "元",
                "营业总收入": 5_000_000,
                "归属于母公司所有者的净利润": 900_000,
                "稀释每股收益": 0.9,
            }]

    provider = AKShareProvider(CurrentAK(), min_interval=0)
    rows = provider.fetch_annual_financials("600519.SH", 1, date(2025, 1, 1))
    assert provider._ak.calls == [
        ("sh600519", "现金流量表"), ("sh600519", "利润表")
    ]
    assert rows[0].fcf == 800_000
    assert rows[0].revenue == 5_000_000
    assert rows[0].diluted_shares == 1_000_000


def test_akshare_provider_uses_sz_prefix_for_shenzhen_tickers():
    class CurrentAK:
        def __init__(self): self.calls = []
        def stock_financial_report_sina(self, symbol, indicator):
            self.calls.append(symbol)
            return []

    provider = AKShareProvider(CurrentAK(), min_interval=0)
    provider.fetch_annual_financials("300750.SZ", 1, date(2025, 1, 1))
    assert provider._ak.calls == ["sz300750", "sz300750"]


from trading_tool.financial_cold_storage import validate_annual_record, write_staging_snapshot
from trading_tool.long_term_value import AnnualFinancial


def _quality_row(**overrides):
    values = dict(
        ticker="ETN", fiscal_year=2025, cfo=100.0, capex=20.0,
        diluted_shares=10.0, currency="USD", amount_unit="USD",
        share_count_basis="reported_diluted_weighted_average",
        source="SEC CompanyFacts", revenue=200.0,
    )
    values.update(overrides)
    return AnnualFinancial(**values)


def test_quality_gate_accepts_complete_reported_annual_record():
    result = validate_annual_record(_quality_row(), "ETN", 2016, 2025)
    assert result == {"status": "accepted", "quality": "pass", "errors": [], "warnings": []}


def test_quality_gate_does_not_reject_legitimate_negative_fcf():
    row = _quality_row(cfo=-100.0, capex=20.0)
    result = validate_annual_record(row, "ETN", 2016, 2025)
    assert result["status"] == "accepted"
    assert row.fcf == -120.0


def test_quality_gate_accepts_proxy_shares_with_explicit_warning():
    result = validate_annual_record(
        _quality_row(share_count_basis="diluted_eps_derived_proxy"), "ETN", 2016, 2025
    )
    assert result["status"] == "accepted"
    assert result["quality"] == "warning"
    assert "proxy_share_count" in result["warnings"]


@pytest.mark.parametrize("overrides,expected", [
    ({"ticker": "ISRG"}, "ticker_mismatch"),
    ({"fiscal_year": 2015}, "fiscal_year_out_of_range"),
    ({"currency": "EUR"}, "unsupported_currency"),
    ({"amount_unit": "CNY"}, "amount_unit_currency_mismatch"),
    ({"diluted_shares": 0}, "non_positive_diluted_shares"),
    ({"cfo": None, "capex": None, "revenue": None, "diluted_shares": None}, "no_usable_financial_facts"),
])
def test_quality_gate_rejects_structural_or_unusable_records(overrides, expected):
    result = validate_annual_record(_quality_row(**overrides), "ETN", 2016, 2025)
    assert result["status"] == "rejected"
    assert expected in result["errors"]


def test_normalized_staging_snapshot_is_written_outside_archive(tmp_path):
    target = tmp_path / "staging" / "ETN" / "run.json"
    entry = {
        "record": {"ticker": "ETN", "fiscal_year": 2025, "cfo": 100},
        "validation": {"status": "accepted", "quality": "pass", "errors": [], "warnings": []},
    }
    write_staging_snapshot(target, "ETN", "2026-12-17T00:00:00+00:00", [entry])
    import json
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["stage"] == "normalized_before_archive"
    assert payload["records"] == [entry]
    assert not target.with_suffix(".json.tmp").exists()


from trading_tool.financial_cold_storage import validate_existing_archive_rows


def test_legacy_archive_cleanup_quarantines_empty_rows_but_keeps_negative_fcf():
    valid = _quality_row(cfo=-100.0, capex=20.0).to_dict()
    invalid = _quality_row(cfo=None, capex=None, diluted_shares=None,
                           revenue=None, currency=None, amount_unit=None).to_dict()
    retained, rejected = validate_existing_archive_rows(
        [valid, invalid], "ETN", 2016, 2025
    )
    assert len(retained) == 1
    assert retained[0]["cfo"] == -100.0
    assert len(rejected) == 1
    assert rejected[0]["origin"] == "existing_archive"
    assert "no_usable_financial_facts" in rejected[0]["validation"]["errors"]


def test_legacy_archive_cleanup_rejects_wrong_ticker_and_keeps_other_valid_rows():
    valid = _quality_row().to_dict()
    wrong = _quality_row(ticker="ASTS").to_dict()
    retained, rejected = validate_existing_archive_rows(
        [valid, wrong], "ETN", 2016, 2025
    )
    assert len(retained) == 1
    assert len(rejected) == 1
    assert "ticker_mismatch" in rejected[0]["validation"]["errors"]


def test_archive_script_imports_legacy_validation_helper():
    import ast
    from pathlib import Path

    source = Path("scripts/archive/financial_cold_storage.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "financial_cold_storage"
        for alias in node.names
    }
    assert "validate_annual_record" in imported
    assert "validate_existing_archive_rows" in imported
    assert "write_staging_snapshot" in imported


def test_archive_clean_handles_multi_value_array_like_recursively(monkeypatch):
    import importlib.util
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    # _clean only needs pandas.isna; isolate this helper test from the optional
    # pandas/NumPy runtime dependencies used by the full archive job.
    monkeypatch.setitem(sys.modules, "pandas", SimpleNamespace(isna=lambda value: False))

    class MultiValueArray:
        def tolist(self):
            return [
                {"filed": "2025-02-20", "val": 100},
                {"filed": "2026-02-20", "val": 120},
            ]

        def item(self):
            raise ValueError("only size-1 arrays can be converted to Python scalars")

    script = Path("scripts/archive/financial_cold_storage.py")
    spec = importlib.util.spec_from_file_location("financial_cold_storage_script", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    value = {"sec_fact_history": {"cfo": MultiValueArray()}}
    cleaned = module._clean(value)
    assert cleaned["sec_fact_history"]["cfo"] == [
        {"filed": "2025-02-20", "val": 100},
        {"filed": "2026-02-20", "val": 120},
    ]


def test_ingest_warnings_keep_parquet_string_schema():
    assert format_ingest_warnings(["proxy_share_count", "missing_revenue"]) == "proxy_share_count; missing_revenue"
    assert format_ingest_warnings("proxy_share_count") == "proxy_share_count"
    assert format_ingest_warnings(None) == ""
