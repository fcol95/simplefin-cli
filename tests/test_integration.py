"""Behaviour that needs several topic branches together (stale accounts x recurring detection)."""
import tempfile
import time
import unittest
from pathlib import Path

from simplefin_cli import db, recurring

NOW = int(time.time())
DAY = 86400


class StaleAccountRecurringTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_subscription_on_removed_account_is_not_active_forever(self):
        old = NOW - 200 * DAY
        db.store_account_set(self.conn, {"errlist": [], "accounts": [{
            "id": "OLD", "name": "Old Visa", "currency": "CAD", "balance": "0", "balance-date": old,
            "transactions": [
                {"id": f"n{i}", "posted": old - (90 - 30 * i) * DAY, "amount": "-16.49", "description": "NETFLIX.COM"}
                for i in range(4)
            ],
        }]}, None)
        self.conn.execute("UPDATE accounts SET last_seen=?", (old,))
        # A later complete sync no longer returned the account.
        self.conn.execute(
            "INSERT INTO sync_runs (started_at, finished_at, ok, complete) VALUES (?, ?, 1, 1)", (NOW - 60, NOW)
        )
        self.conn.commit()
        result = recurring.find_recurring(self.conn, include_inactive=True)
        self.assertEqual(result["recurring"][0]["status"], "possibly cancelled")
        self.assertEqual(result["active_monthly_totals"], {})

    def test_account_that_stopped_refreshing_but_is_returned_keeps_subscription_active(self):
        last_refresh = NOW - 55 * DAY
        db.store_account_set(self.conn, {"errlist": [], "accounts": [{
            "id": "A1", "name": "Visa", "currency": "CAD", "balance": "0", "balance-date": last_refresh,
            "transactions": [
                {"id": f"n{i}", "posted": NOW - (150 - 30 * i) * DAY, "amount": "-16.49", "description": "NETFLIX.COM"}
                for i in range(4)
            ],
        }]}, None)
        self.conn.execute(
            "INSERT INTO sync_runs (started_at, finished_at, ok, complete) VALUES (?, ?, 1, 1)", (NOW - 60, NOW)
        )
        self.conn.execute("UPDATE accounts SET last_seen=?", (NOW - 30,))
        self.conn.commit()
        result = recurring.find_recurring(self.conn, include_inactive=True)
        self.assertEqual(result["recurring"][0]["status"], "active")


if __name__ == "__main__":
    unittest.main()
