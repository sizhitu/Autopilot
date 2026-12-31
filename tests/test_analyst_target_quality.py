import unittest
from unittest.mock import Mock

from trading_tool import data_fetcher
from trading_tool.data_fetcher import DataFetcher


class AnalystTargetQualityTests(unittest.TestCase):
    def make_fetcher(self, rows):
        fetcher = DataFetcher.__new__(DataFetcher)
        fetcher.session = Mock()
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"data": rows}
        fetcher.session.get.return_value = response
        return fetcher

    def test_uses_latest_report_per_distinct_broker(self):
        fetcher = self.make_fetcher([
            {"orgSName": "甲券商", "publishDate": "2026-12-20", "indvObjectivePrice": "100"},
            {"orgSName": "甲券商", "publishDate": "2026-12-28", "indvObjectivePrice": "120"},
            {"orgSName": "乙券商", "publishDate": "2026-12-25", "indvObjectivePrice": "140"},
            {"orgSName": "丙券商", "publishDate": "2026-12-26", "indvObjectivePrice": "130"},
        ])
        self.assertAlmostEqual(fetcher._fetch_em_target_mean("600519"), 130.0)

    def test_rejects_single_broker_and_old_reports(self):
        one_broker = self.make_fetcher([
            {"orgSName": "甲券商", "publishDate": "2026-12-28", "indvObjectivePrice": "120"},
            {"orgSName": "甲券商", "publishDate": "2026-12-20", "indvObjectivePrice": "100"},
        ])
        stale = self.make_fetcher([
            {"orgSName": "甲券商", "publishDate": "2026-01-01", "indvObjectivePrice": "120"},
            {"orgSName": "乙券商", "publishDate": "2026-01-02", "indvObjectivePrice": "140"},
        ])
        self.assertIsNone(one_broker._fetch_em_target_mean("600519"))
        self.assertIsNone(stale._fetch_em_target_mean("600519"))

    def test_rejects_ranges_and_missing_metadata(self):
        fetcher = self.make_fetcher([
            {"orgSName": "甲券商", "publishDate": "2026-12-28", "indvObjectivePrice": "100-120"},
            {"orgSName": "乙券商", "publishDate": "2026-12-27", "indvObjectivePrice": "130"},
            {"orgSName": "", "publishDate": "2026-12-26", "indvObjectivePrice": "140"},
        ])
        self.assertIsNone(fetcher._fetch_em_target_mean("600519"))

    def test_beijing_market_prefix_is_preserved_and_inferred(self):
        fetcher = DataFetcher.__new__(DataFetcher)
        self.assertEqual(fetcher._normalize_cn_symbol("bj430047"), "bj430047")
        self.assertEqual(fetcher._normalize_cn_symbol("430047"), "bj430047")
        self.assertEqual(fetcher._normalize_cn_symbol("920000"), "bj920000")


    def test_yahoo_target_uses_session_cookie_and_crumb(self):
        fetcher = DataFetcher.__new__(DataFetcher)
        fetcher.session = Mock()
        bootstrap = Mock(status_code=404)
        crumb = Mock(status_code=200, text="valid-crumb")
        target = Mock(status_code=200)
        target.json.return_value = {"quoteSummary": {"result": [{"financialData": {"targetMeanPrice": {"raw": 123.45}}}]}}
        fetcher.session.get.side_effect = [bootstrap, crumb, target]
        data_fetcher._clear_yahoo_cooldown()
        self.assertEqual(fetcher._fetch_yahoo_target_mean("ASTS"), 123.45)
        self.assertEqual(fetcher.session.get.call_count, 3)
        self.assertEqual(fetcher.session.get.call_args.kwargs["params"]["crumb"], "valid-crumb")

    def test_yahoo_auth_failure_enters_cooldown(self):
        fetcher = DataFetcher.__new__(DataFetcher)
        fetcher.session = Mock()
        fetcher.session.get.side_effect = [Mock(status_code=404), Mock(status_code=200, text="valid-crumb"), Mock(status_code=401)]
        data_fetcher._clear_yahoo_cooldown()
        self.assertIsNone(fetcher._fetch_yahoo_target_mean("PLTR"))
        self.assertTrue(data_fetcher._yahoo_in_cooldown())

    def test_nasdaq_timeout_enters_global_cooldown(self):
        fetcher = DataFetcher.__new__(DataFetcher)
        fetcher.session = Mock()
        fetcher.session.get.side_effect = data_fetcher.requests.exceptions.Timeout()
        data_fetcher._NASDAQ_COOLDOWN_UNTIL = 0
        self.assertIsNone(fetcher._fetch_nasdaq_target_mean("OUST"))
        self.assertGreater(data_fetcher._NASDAQ_COOLDOWN_UNTIL, data_fetcher.time.time())
        fetcher.session.get.reset_mock()
        self.assertIsNone(fetcher._fetch_nasdaq_target_mean("FLY"))
        fetcher.session.get.assert_not_called()

    def test_nasdaq_accepts_only_current_consensus_target(self):
        fetcher = DataFetcher.__new__(DataFetcher)
        fetcher.session = Mock()
        response = Mock(status_code=200)
        response.json.return_value = {"data": {"consensusOverview": {"priceTarget": "88.5"}}}
        fetcher.session.get.return_value = response
        data_fetcher._NASDAQ_COOLDOWN_UNTIL = 0
        self.assertEqual(fetcher._fetch_nasdaq_target_mean("HIMS"), 88.5)

if __name__ == "__main__":
    unittest.main()
