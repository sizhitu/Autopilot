import unittest
from unittest.mock import Mock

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


if __name__ == "__main__":
    unittest.main()
