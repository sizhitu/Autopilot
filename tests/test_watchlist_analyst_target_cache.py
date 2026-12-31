import unittest
from unittest.mock import patch

from trading_tool import watchlist


class CachedAnalystTargetRefreshTests(unittest.TestCase):
    def test_legacy_cached_target_is_replaced_and_upside_recalculated(self):
        row = {"code": "600519", "price": 100, "analyst_target": 80, "analyst_upside_pct": -20}
        with patch.object(watchlist.fetcher, "fetch_analyst_mean_target", return_value=125), \
             patch.object(watchlist, "_status_cache_put") as put:
            refreshed = watchlist._refresh_cached_analyst_target(row, "600519")
        self.assertEqual(refreshed["analyst_target"], 125.0)
        self.assertEqual(refreshed["analyst_upside_pct"], 25.0)
        self.assertEqual(refreshed["analyst_target_version"], 3)
        put.assert_called_once()

    def test_force_refresh_bypasses_row_level_target_ttl(self):
        import time
        row = {
            "code": "ASTS", "price": 50, "analyst_target": 60,
            "analyst_upside_pct": 20, "analyst_target_version": 2,
            "analyst_target_checked_at": time.time(),
        }
        with patch.object(watchlist.fetcher, "fetch_analyst_mean_target", return_value=75) as fetch:
            with patch.object(watchlist, "_status_cache_put"):
                refreshed = watchlist._refresh_cached_analyst_target(row, "ASTS", force=True)
        fetch.assert_called_once_with("ASTS")
        self.assertEqual(refreshed["analyst_target"], 75.0)
        self.assertEqual(refreshed["analyst_upside_pct"], 50.0)

    def test_missing_target_is_cleared_not_kept_as_stale_value(self):
        row = {"code": "600519", "price": 100, "analyst_target": 180, "analyst_upside_pct": 80}
        with patch.object(watchlist.fetcher, "fetch_analyst_mean_target", return_value=None), \
             patch.object(watchlist, "_status_cache_put"):
            refreshed = watchlist._refresh_cached_analyst_target(row, "600519")
        self.assertIsNone(refreshed["analyst_target"])
        self.assertIsNone(refreshed["analyst_upside_pct"])
        self.assertEqual(refreshed["analyst_target_version"], 2)

    def test_convertible_bond_uses_its_own_reference_model(self):
        with patch.object(watchlist.fetcher, "fetch_convertible_bond_reference", return_value=118.02) as cb, \
             patch.object(watchlist.fetcher, "fetch_analyst_mean_target") as stock:
            target = watchlist._fetch_reference_target("113056")
        self.assertEqual(target, 118.02)
        cb.assert_called_once_with("113056")
        stock.assert_not_called()

    def test_equity_still_uses_analyst_target(self):
        with patch.object(watchlist.fetcher, "fetch_analyst_mean_target", return_value=125) as stock, \
             patch.object(watchlist.fetcher, "fetch_convertible_bond_reference") as cb:
            target = watchlist._fetch_reference_target("600519")
        self.assertEqual(target, 125)
        stock.assert_called_once_with("600519")
        cb.assert_not_called()


if __name__ == "__main__":
    unittest.main()
