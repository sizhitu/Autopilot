import unittest
from unittest.mock import Mock

from trading_tool.data_fetcher import DataFetcher


class ConvertibleBondReferenceTests(unittest.TestCase):
    def test_reference_uses_live_conversion_value_and_neutral_premium(self):
        fetcher = DataFetcher()
        response = Mock()
        response.json.return_value = {
            "result": {
                "data": [{
                    "TRANSFER_VALUE": "116.16",
                    "TRANSFER_PRICE": "9.22",
                    "CURRENT_BOND_PRICE": "117.88",
                }]
            }
        }
        response.raise_for_status.return_value = None
        fetcher.session.get = Mock(return_value=response)

        self.assertEqual(fetcher.fetch_convertible_bond_reference("113056"), 118.02)
        args, kwargs = fetcher.session.get.call_args
        self.assertIn("RPT_BOND_CB_LIST", args[0])
        self.assertEqual(kwargs["params"]["filter"], '(SECURITY_CODE="113056")')

    def test_missing_conversion_value_returns_none(self):
        fetcher = DataFetcher()
        response = Mock()
        response.json.return_value = {"result": {"data": []}}
        response.raise_for_status.return_value = None
        fetcher.session.get = Mock(return_value=response)

        self.assertIsNone(fetcher.fetch_convertible_bond_reference("113056"))

    def test_non_convertible_symbol_is_ignored(self):
        fetcher = DataFetcher()
        fetcher.session.get = Mock()
        self.assertIsNone(fetcher.fetch_convertible_bond_reference("600519"))
        fetcher.session.get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
