import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from simplefin_cli import client, db, mcp_server
from simplefin_cli import sync as sync_mod

DAY = sync_mod.DAY


class DbTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "test.db"
        self.conn = db.connect(self.path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def record_sync(self, finished_at, complete=1, ok=1):
        self.conn.execute(
            "INSERT INTO sync_runs (started_at, finished_at, ok, complete) VALUES (?, ?, ?, ?)",
            (finished_at - 5, finished_at, ok, complete),
        )
        self.conn.commit()


class PlanWindowsTests(DbTestCase):
    def test_first_sync_is_one_window(self):
        windows = sync_mod.plan_windows(self.conn, None)
        self.assertEqual(len(windows), 1)

    def test_routine_sync_rereads_a_full_window(self):
        now = int(time.time())
        self.record_sync(now - 12 * 3600)  # synced 12 hours ago
        windows = sync_mod.plan_windows(self.conn, None)
        self.assertEqual(len(windows), 1)
        start, end = windows[0]
        self.assertEqual(end - start, sync_mod.WINDOW_DAYS * DAY)
        # A transaction posted 30 days ago but only now visible at the Bridge is inside the window.
        self.assertLess(start, now - 30 * DAY)

    def test_gap_since_last_complete_sync_is_refetched(self):
        now = int(time.time())
        self.record_sync(now - 60 * DAY)
        windows = sync_mod.plan_windows(self.conn, None)
        self.assertEqual(len(windows), 2)
        self.assertLessEqual(windows[-1][0], now - 65 * DAY)

    def test_routine_sync_never_exceeds_two_windows(self):
        self.record_sync(int(time.time()) - 400 * DAY)
        self.assertEqual(len(sync_mod.plan_windows(self.conn, None)), 2)

    def test_future_last_sync_still_plans_a_window(self):
        self.record_sync(int(time.time()) + 10 * DAY)  # clock was ahead when it was written
        windows = sync_mod.plan_windows(self.conn, None)
        self.assertEqual(len(windows), 1)
        self.assertLess(windows[0][0], windows[0][1])

    def test_backfill_request_counts(self):
        self.assertEqual(len(sync_mod.plan_windows(self.conn, 44)), 1)
        self.assertEqual(len(sync_mod.plan_windows(self.conn, 89)), 2)
        self.assertEqual(len(sync_mod.plan_windows(self.conn, 365)), 9)

    def test_windows_are_contiguous_and_bounded(self):
        windows = sync_mod.plan_windows(self.conn, 365)
        for newer, older in zip(windows, windows[1:], strict=False):
            self.assertEqual(older[1], newer[0])
        for start, end in windows:
            self.assertLessEqual(end - start, sync_mod.WINDOW_DAYS * DAY)


class ClockSkewTests(DbTestCase):
    def test_real_sync_after_a_future_one_is_the_latest(self):
        now = int(time.time())
        self.record_sync(now + 3 * DAY)  # written while the clock was ahead
        self.record_sync(now - 60)  # a real sync a minute ago
        self.assertFalse(sync_mod.is_stale(self.conn, 12 * 3600))
        self.assertEqual(sync_mod.last_successful_sync(self.conn)["finished_at"], now - 60)
        self.assertEqual(sync_mod.last_complete_sync(self.conn)["finished_at"], now - 60)

    def test_future_sync_counts_as_stale(self):
        self.record_sync(int(time.time()) + 3 * DAY)
        self.assertTrue(sync_mod.is_stale(self.conn, 12 * 3600))

    def test_recent_sync_not_stale(self):
        self.record_sync(int(time.time()) - 60)
        self.assertFalse(sync_mod.is_stale(self.conn, 12 * 3600))

    def test_requests_logged_far_in_future_do_not_block_quota(self):
        for _ in range(sync_mod.DAILY_BUDGET):
            self.conn.execute("INSERT INTO requests (at, ok) VALUES (?, 1)", (int(time.time()) + 365 * DAY,))
        self.conn.commit()
        self.assertEqual(db.requests_last_24h(self.conn), 0)
        sync_mod.check_quota(self.conn, 2)  # doesn't raise

    def test_far_future_lease_does_not_block_forever(self):
        self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('sync_lease', ?)", (int(time.time()) + 30 * DAY,))
        self.conn.commit()
        self.assertTrue(sync_mod.claim_sync_lease(self.conn, 600))

    def test_revoked_backoff_pauses_and_claim_resets(self):
        with mock.patch.object(client, "load_access_url", return_value="https://u:p@beta-bridge.simplefin.org/simplefin"), \
                mock.patch.object(sync_mod, "sync", side_effect=client.AccessRevoked("revoked")):
            self.assertIn("error", sync_mod.maybe_sync(self.conn))
        self.assertFalse(sync_mod.claim_sync_lease(self.conn, sync_mod.AUTO_SYNC_RETRY_SECONDS))
        self.assertIsNotNone(sync_mod.paused_until(self.conn))
        sync_mod.reset_lease(self.conn)
        self.assertIsNone(sync_mod.paused_until(self.conn))

    def test_lease_slightly_in_future_is_not_reported_as_paused(self):
        # The clock stepped back a couple of minutes after an auto-sync claimed the lease.
        self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('sync_lease', ?)", (int(time.time()) + 120,))
        self.conn.commit()
        self.assertIsNone(sync_mod.paused_until(self.conn))


class SyncNowTests(DbTestCase):
    def call_sync_now(self):
        fake_result = {"requests": 1, "window_start": 0, "window_end": 0}
        with mock.patch.object(db, "default_db_path", return_value=self.path), \
                mock.patch.object(client, "load_access_url", return_value="https://u:p@beta-bridge.simplefin.org/simplefin"), \
                mock.patch.object(sync_mod, "sync", return_value=fake_result) as sync:
            return mcp_server.sync_now(), sync

    def test_claims_lease_then_syncs(self):
        result, sync = self.call_sync_now()
        sync.assert_called_once()
        self.assertTrue(sync.call_args.kwargs["_lease_held"])
        self.assertFalse(sync_mod.claim_sync_lease(self.conn, 600))  # lease is now held
        self.assertNotIn("skipped", result)

    def test_second_call_skips(self):
        self.call_sync_now()
        result, sync = self.call_sync_now()
        self.assertTrue(result.get("skipped"))
        sync.assert_not_called()

    def test_recent_success_skips_without_touching_lease(self):
        self.record_sync(int(time.time()) - 60)
        result, sync = self.call_sync_now()
        self.assertTrue(result.get("skipped"))
        sync.assert_not_called()
        self.assertTrue(sync_mod.claim_sync_lease(self.conn, 600))  # lease was left free

    def test_over_budget_refuses_without_taking_the_lease(self):
        for _ in range(sync_mod.DAILY_BUDGET):
            db.begin_request(self.conn)
        result, sync = self.call_sync_now()
        self.assertIn("error", result)
        sync.assert_not_called()
        self.assertTrue(sync_mod.claim_sync_lease(self.conn, 600))  # lease was left free

    def test_paused_after_revoked_reports_why(self):
        self.conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('sync_paused_until', ?)", (int(time.time()) + DAY,)
        )
        self.conn.commit()
        result, sync = self.call_sync_now()
        self.assertIn("paused_until", result)
        sync.assert_not_called()


if __name__ == "__main__":
    unittest.main()
