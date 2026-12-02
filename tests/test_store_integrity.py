import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from simplefin_cli import client, db, queries
from simplefin_cli import sync as sync_mod

NOW = int(time.time())
DAY = 86400
WINDOW = (NOW - 45 * DAY, NOW + DAY)
ACCESS = "https://u:p@beta-bridge.simplefin.org/simplefin"


def account(transactions=None, **extra):
    a = {"id": "A1", "name": "Chequing", "currency": "CAD", "balance": "100.00", "balance-date": NOW}
    if transactions is not None:
        a["transactions"] = transactions
    a.update(extra)
    return a


def txn(id, days_ago=1, amount="-10.00", pending=False):
    return {"id": id, "posted": 0 if pending else NOW - days_ago * DAY, "transacted_at": NOW - days_ago * DAY,
            "amount": amount, "description": id, "pending": pending}


class DbTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def ids(self):
        return sorted(r[0] for r in self.conn.execute("SELECT id FROM transactions"))


class PendingCleanupTests(DbTestCase):
    def test_pending_removed_when_account_returns_no_transactions(self):
        db.store_account_set(self.conn, {"accounts": [account([txn("hold", pending=True)])]}, WINDOW)
        self.assertEqual(self.ids(), ["hold"])
        db.store_account_set(self.conn, {"accounts": [account([])]}, WINDOW)
        self.assertEqual(self.ids(), [])

    def test_pending_replaced_by_posted(self):
        db.store_account_set(self.conn, {"accounts": [account([txn("hold", pending=True)])]}, WINDOW)
        db.store_account_set(self.conn, {"accounts": [account([txn("posted")])]}, WINDOW)
        self.assertEqual(self.ids(), ["posted"])

    def test_posted_rows_never_deleted(self):
        db.store_account_set(self.conn, {"accounts": [account([txn("p1")])]}, WINDOW)
        db.store_account_set(self.conn, {"accounts": [account([])]}, WINDOW)
        self.assertEqual(self.ids(), ["p1"])

    def test_unscoped_account_error_keeps_pending(self):
        db.store_account_set(self.conn, {"accounts": [account([txn("hold", pending=True)])]}, WINDOW)
        data = {"errlist": [{"code": "act.unavailable", "msg": "try later"}], "accounts": [account([txn("other")])]}
        db.store_account_set(self.conn, data, WINDOW)
        self.assertEqual(self.ids(), ["hold", "other"])
        self.assertTrue(db.has_data_errors(data))

    def test_v1_errors_keep_pending_and_mark_incomplete(self):
        db.store_account_set(self.conn, {"accounts": [account([txn("hold", pending=True)])]}, WINDOW)
        data = {"errors": ["Connection to Bank may need attention"], "accounts": [account([txn("other")])]}
        db.store_account_set(self.conn, data, WINDOW)
        self.assertEqual(self.ids(), ["hold", "other"])
        self.assertTrue(db.has_data_errors(data))

    def test_v2_empty_errlist_with_errors_text_is_not_unscoped(self):
        data = {"errlist": [], "errors": ["informational note"], "accounts": [account([])]}
        self.assertFalse(db.has_data_errors(data))

    def test_skipped_pending_record_keeps_stored_copy(self):
        db.store_account_set(self.conn, {"accounts": [account([txn("hold", pending=True)])]}, WINDOW)
        result = db.store_account_set(
            self.conn, {"accounts": [account([txn("hold", amount=None, pending=True)])]}, WINDOW
        )
        self.assertEqual(self.ids(), ["hold"])
        self.assertEqual(len(result["skipped"]), 1)

    def test_connection_error_under_a_shorter_id_keeps_pending(self):
        # Seen live: the Bridge reported "MBR-..." for a connection whose accounts say "MX-MBR-...".
        first = {"accounts": [account([txn("hold", pending=True)], conn_id="MX-MBR-1")]}
        db.store_account_set(self.conn, first, WINDOW)
        broken = {
            "errlist": [{"code": "con.auth", "msg": "credentials", "conn_id": "MBR-1"}],
            "connections": [{"conn_id": "MX-MBR-1", "name": "Bank"}],
            "accounts": [account([], conn_id="MX-MBR-1")],
        }
        db.store_account_set(self.conn, broken, WINDOW)
        self.assertEqual(self.ids(), ["hold"])
        self.assertEqual(db.problem_scopes(broken)[1], {"MBR-1", "MX-MBR-1"})

    def test_non_dict_errlist_entry_tolerated(self):
        data = {"errlist": ["oops"], "accounts": [account([])]}
        db.store_account_set(self.conn, data, WINDOW)
        self.assertEqual(db.collect_errors(data), ["oops"])


class BadRecordTests(DbTestCase):
    def test_invalid_amounts_skipped_not_zeroed(self):
        result = db.store_account_set(self.conn, {"accounts": [account([
            txn("good"), txn("null", amount=None), txn("comma", amount="1,234.56"),
            txn("nan", amount="NaN"), txn("inf", amount="Infinity"),
        ])]}, WINDOW)
        self.assertEqual(self.ids(), ["good"])
        self.assertEqual(len(result["skipped"]), 4)

    def test_missing_id_and_bad_posted_skipped(self):
        bad_posted = txn("bad")
        bad_posted["posted"] = "yesterday"
        no_id = txn("x")
        del no_id["id"]
        result = db.store_account_set(
            self.conn, {"accounts": [account([txn("good"), bad_posted, no_id, "junk"])]}, WINDOW
        )
        self.assertEqual(self.ids(), ["good"])
        self.assertEqual(len(result["skipped"]), 3)

    def test_overflowing_values_skipped_not_fatal(self):
        inf_posted = txn("inf_posted")
        inf_posted["posted"] = float("inf")
        inf_transacted = txn("inf_transacted")
        inf_transacted["transacted_at"] = float("inf")
        dict_description = txn("dict_description")
        dict_description["description"] = {"x": 1}
        result = db.store_account_set(self.conn, {"accounts": [account([
            txn("good"), txn("huge", amount="1e30"), inf_posted, inf_transacted, dict_description,
        ])]}, WINDOW)
        self.assertEqual(self.ids(), ["good", "inf_transacted"])  # a bad transacted_at is just dropped
        self.assertEqual(len(result["skipped"]), 3)

    def test_skip_messages_are_short_and_bounded(self):
        bad = [txn(f"bad{i}", amount="x" * 5000) for i in range(50)]
        result = db.store_account_set(self.conn, {"accounts": [account(bad)]}, WINDOW)
        self.assertEqual(len(result["skipped"]), db.MAX_SKIP_MESSAGES + 1)
        self.assertIn("30 more", result["skipped"][-1])
        self.assertTrue(all(len(m) < 200 for m in result["skipped"]))

    def test_to_cents(self):
        self.assertEqual(db.to_cents("-12.345"), -1234)
        self.assertEqual(db.to_cents(" 5 "), 500)
        self.assertIsNone(db.to_cents("abc"))
        self.assertIsNone(db.to_cents(None))
        self.assertIsNone(db.to_cents("sNaN"))


class AccountUpsertTests(DbTestCase):
    def test_missing_balance_date_still_updates_name(self):
        db.store_account_set(self.conn, {"accounts": [account()]}, None)
        db.store_account_set(
            self.conn, {"accounts": [account(name="Renamed", **{"balance-date": None, "balance": "5"})]}, None
        )
        row = self.conn.execute("SELECT name, balance FROM accounts").fetchone()
        self.assertEqual(row["name"], "Renamed")
        self.assertEqual(row["balance"], "100.00")  # an undated balance doesn't replace a dated one

    def test_older_balance_does_not_overwrite_newer(self):
        db.store_account_set(self.conn, {"accounts": [account()]}, None)
        db.store_account_set(self.conn, {"accounts": [account(balance="1.00", **{"balance-date": NOW - DAY})]}, None)
        self.assertEqual(self.conn.execute("SELECT balance FROM accounts").fetchone()[0], "100.00")

    def test_newer_balance_wins(self):
        db.store_account_set(self.conn, {"accounts": [account()]}, None)
        db.store_account_set(self.conn, {"accounts": [account(balance="7.00", **{"balance-date": NOW + 60})]}, None)
        self.assertEqual(self.conn.execute("SELECT balance FROM accounts").fetchone()[0], "7.00")


class StaleAccountTests(DbTestCase):
    def test_account_missing_from_complete_sync_is_stale(self):
        db.store_account_set(self.conn, {"accounts": [account(id="OLD"), account(id="NEW")]}, None)
        self.conn.execute("UPDATE accounts SET last_seen=?", (NOW - DAY,))
        self.conn.execute(
            "INSERT INTO sync_runs (started_at, finished_at, ok, complete) VALUES (?, ?, 1, 1)", (NOW - 10, NOW)
        )
        self.conn.execute("UPDATE accounts SET last_seen=? WHERE id='NEW'", (NOW - 5,))
        self.conn.commit()
        stale = {a["id"]: a["stale"] for a in queries.accounts(self.conn)}
        self.assertEqual(stale, {"OLD": True, "NEW": False})

    def test_no_complete_sync_means_nothing_stale(self):
        db.store_account_set(self.conn, {"accounts": [account()]}, None)
        self.assertFalse(queries.accounts(self.conn)[0]["stale"])

    def _sync(self, data):
        with mock.patch.object(client, "fetch_accounts", return_value=data):
            sync_mod.sync(self.conn, ACCESS, force=True)
        # Later syncs happen later: keep whole-second timestamps apart.
        self.conn.execute("UPDATE accounts SET last_seen=last_seen-100")
        self.conn.execute("UPDATE sync_runs SET started_at=started_at-100, finished_at=finished_at-100")
        self.conn.commit()

    def test_error_on_another_connection_does_not_hide_a_removed_account(self):
        broken = {"errlist": [{"code": "con.auth", "msg": "credentials", "conn_id": "BROKER"}]}
        bank = [account(id="OLD", conn_id="BANK"), account(id="NEW", conn_id="BANK")]
        self._sync({**broken, "accounts": bank + [account(id="INV", conn_id="BROKER")]})
        self._sync({**broken, "accounts": bank[1:] + [account(id="INV", conn_id="BROKER")]})
        stale = {a["id"]: a["stale"] for a in queries.accounts(self.conn)}
        self.assertEqual(stale, {"OLD": True, "NEW": False, "INV": False})

    def test_accounts_of_a_broken_connection_are_not_judged_by_absence(self):
        self._sync({"errlist": [], "accounts": [account(id="INV", conn_id="BROKER"), account(id="NEW", conn_id="BANK")]})
        broken = {"errlist": [{"code": "con.auth", "msg": "credentials", "conn_id": "BROKER"}]}
        self._sync({**broken, "accounts": [account(id="NEW", conn_id="BANK")]})
        self.assertFalse(any(a["stale"] for a in queries.accounts(self.conn)))

    def test_unplaceable_error_falls_back_to_the_last_complete_sync(self):
        self._sync({"errlist": [], "accounts": [account(id="OLD"), account(id="NEW")]})
        self._sync({"errors": ["something went wrong"], "accounts": [account(id="NEW")]})  # protocol v1
        self.assertFalse(any(a["stale"] for a in queries.accounts(self.conn)))

    def test_migration_adds_last_seen_idempotently(self):
        db._add_column(self.conn, "accounts", "last_seen", "INTEGER")
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(accounts)")]
        self.assertEqual(cols.count("last_seen"), 1)


class SyncTests(DbTestCase):
    def test_failure_mid_store_rolls_back_that_window(self):
        real_store = db.store_account_set
        calls = {"n": 0}

        def flaky_store(conn, data, window):
            calls["n"] += 1
            if calls["n"] == 1:
                return real_store(conn, data, window)
            conn.execute(  # half of the second window gets written, then something breaks
                "INSERT INTO transactions (account_id, id, posted, amount, amount_cents, description, "
                "first_seen, last_seen) VALUES ('A1', 'half', 1, '-1', -100, 'x', 1, 1)"
            )
            raise RuntimeError("boom")

        data = {"accounts": [account([txn("w1")])]}
        with mock.patch.object(client, "fetch_accounts", return_value=data), \
                mock.patch.object(db, "store_account_set", side_effect=flaky_store):
            with self.assertRaises(RuntimeError):
                sync_mod.sync(self.conn, ACCESS, backfill_days=60)
        self.assertEqual(self.ids(), ["w1"])  # the first window stays, the half-stored one is gone
        self.assertEqual(self.conn.execute("SELECT ok FROM sync_runs").fetchone()["ok"], 0)

    def test_skipped_records_reported_in_sync_errors(self):
        data = {"accounts": [account([txn("good"), txn("bad", amount="x")])]}
        with mock.patch.object(client, "fetch_accounts", return_value=data):
            result = sync_mod.sync(self.conn, ACCESS)
        self.assertTrue(any("bad" in e for e in result["errors"]))
        self.assertEqual(self.ids(), ["good"])


if __name__ == "__main__":
    unittest.main()
