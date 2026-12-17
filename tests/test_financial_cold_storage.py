from datetime import date
from trading_tool.financial_cold_storage import AKShareProvider, _report_year, _unit_multiplier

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
    assert row.share_count_basis=="diluted_eps_derived_proxy"\n    assert row.announcement_date=="2025-04-01"\n    assert row.amount_unit=="CNY"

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
