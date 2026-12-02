import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from simplefin_cli import client, db, mcp_server, queries

NOW = int(time.time())
DAY = 86400


def acct(id, name, currency, n):
    return {
        "id": id, "name": name, "currency": currency, "balance": "0", "balance-date": NOW,
        "transactions": [
            {"id": f"{id}-{i}", "posted": NOW - (i + 1) * 3600, "amount": "-1.00", "description": f"T{i}"}
            for i in range(n)
        ],
    }


class QueryTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "test.db"
        self.conn = db.connect(self.path)
        db.store_account_set(self.conn, {"accounts": [
            acct("A1", "Chequing", "CAD", 3),
            acct("A2", "US Chequing", "USD", 2),
            acct("A3", "Visa 100%_Cash", "CAD", 1),
        ]}, None)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()


class TruncationTests(QueryTestCase):
    def test_truncated_flag(self):
        page = queries.transaction_page(self.conn, since=None, limit=4)
        self.assertEqual(page["returned"], 4)
        self.assertTrue(page["truncated"])

    def test_not_truncated_when_everything_fits(self):
        page = queries.transaction_page(self.conn, since=None, limit=6)
        self.assertEqual(page["returned"], 6)
        self.assertFalse(page["truncated"])

    def test_list_wrapper_still_returns_list(self):
        self.assertEqual(len(queries.transactions(self.conn, since=None, limit=2)), 2)

    def test_mcp_tool_caps_limit_and_reports_truncation(self):
        with mock.patch.object(db, "default_db_path", return_value=self.path):
            page = mcp_server.list_transactions(since=None, limit=100000)
        self.assertEqual(page["limit"], 1000)
        self.assertFalse(page["truncated"])
        self.assertEqual(page["returned"], 6)


class AccountMatchTests(QueryTestCase):
    def test_exact_name_beats_substring(self):
        self.assertEqual(queries.resolve_account_ids(self.conn, "Chequing"), ["A1"])
        self.assertEqual(queries.resolve_account_ids(self.conn, "chequing"), ["A1"])

    def test_exact_id(self):
        self.assertEqual(queries.resolve_account_ids(self.conn, "A2"), ["A2"])

    def test_substring_fallback(self):
        self.assertEqual(sorted(queries.resolve_account_ids(self.conn, "cheq")), ["A1", "A2"])

    def test_blank_filter_means_no_filter(self):
        self.assertIsNone(queries.resolve_account_ids(self.conn, "   "))
        self.assertIsNone(queries.transaction_page(self.conn, since=None)["matched_accounts"])

    def test_accented_names_match_case_insensitively(self):
        db.store_account_set(self.conn, {"accounts": [acct("A4", "\u00c9pargne avec op\u00e9rations", "CAD", 0)]}, None)
        self.assertEqual(queries.resolve_account_ids(self.conn, "\u00e9pargne"), ["A4"])

    def test_spacing_dashes_and_accents_dont_matter(self):
        # Names as Desjardins sends them through SimpleFIN Bridge.
        for i, name in enumerate(("TS1 TFSA  (1111)", "TS1 TFSA - Savings Account (1111)",
                                  "PCA \u2013 Everyday transaction account (3333)", "\u00c9pargne stable")):
            db.store_account_set(self.conn, {"accounts": [acct(f"D{i}", name, "CAD", 0)]}, None)
        self.assertEqual(queries.resolve_account_ids(self.conn, "ts1 tfsa (1111)"), ["D0"])
        self.assertEqual(queries.resolve_account_ids(self.conn, "PCA - Everyday"), ["D2"])
        self.assertEqual(queries.resolve_account_ids(self.conn, "PCA \u2014 everyday  transaction"), ["D2"])
        self.assertEqual(queries.resolve_account_ids(self.conn, "epargne"), ["D3"])

    def test_like_wildcards_are_literal(self):
        self.assertEqual(queries.resolve_account_ids(self.conn, "100%_C"), ["A3"])
        self.assertEqual(queries.resolve_account_ids(self.conn, "%"), ["A3"])
        self.assertEqual(queries.resolve_account_ids(self.conn, "_"), ["A3"])

    def test_no_match(self):
        self.assertEqual(queries.resolve_account_ids(self.conn, "Mastercard"), [])
        page = queries.transaction_page(self.conn, account="Mastercard", since=None)
        self.assertEqual(page["matched_accounts"], [])
        self.assertEqual(page["transactions"], [])

    def test_page_lists_matched_accounts_with_currency(self):
        page = queries.transaction_page(self.conn, account="cheq", since=None)
        self.assertEqual({(a["name"], a["currency"]) for a in page["matched_accounts"]},
                         {("Chequing", "CAD"), ("US Chequing", "USD")})


class SummaryTests(QueryTestCase):
    def test_summary_rows_have_account_ids(self):
        result = queries.summary(self.conn, since="30d")
        self.assertEqual({r["account_id"] for r in result["accounts"]}, {"A1", "A2", "A3"})
        self.assertNotIn("matched_accounts", result)

    def test_summary_with_filter_lists_matches(self):
        result = queries.summary(self.conn, since="30d", account="Chequing")
        self.assertEqual([a["id"] for a in result["matched_accounts"]], ["A1"])


class AmountFilterTests(QueryTestCase):
    def test_non_finite_amount_rejected(self):
        for bad in ("NaN", "Infinity", "-inf", "abc", "1e999999", "1e30"):
            with self.assertRaises(client.SimpleFINError):
                queries.to_cents(bad)

    def test_amount_rounds(self):
        self.assertEqual(queries.to_cents("-100.005"), -10000)
        self.assertEqual(queries.to_cents("-100.015"), -10002)


if __name__ == "__main__":
    unittest.main()
