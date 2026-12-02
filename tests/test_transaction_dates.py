import calendar
import os
import tempfile
import time
import unittest
from pathlib import Path

from simplefin_cli import db, queries, recurring


_saved_tz = None


def setUpModule():
    # Run west of UTC where the old local-time behaviour was wrong, so these tests catch it on a
    # UTC CI runner too. time.tzset only exists on POSIX; Windows uses the machine's zone.
    global _saved_tz
    if hasattr(time, "tzset"):
        _saved_tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/Toronto"
        time.tzset()


def tearDownModule():
    if hasattr(time, "tzset"):
        if _saved_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = _saved_tz
        time.tzset()


def utc_ts(y, m, d, hh=0, mm=0):
    return calendar.timegm((y, m, d, hh, mm, 0))


def make_db(transactions):
    tmp = tempfile.TemporaryDirectory()
    conn = db.connect(Path(tmp.name) / "test.db")
    db.store_account_set(
        conn,
        {"accounts": [{"id": "A1", "name": "Chequing", "currency": "CAD", "balance": "0",
                       "balance-date": int(time.time()), "transactions": transactions}]},
        None,
    )
    return tmp, conn


class ParseDateTests(unittest.TestCase):
    def test_date_only_is_utc_midnight(self):
        self.assertEqual(queries.parse_date("2026-11-01"), utc_ts(2026, 11, 1))

    def test_date_only_end_is_inclusive(self):
        self.assertEqual(queries.parse_date("2026-11-30", end=True), utc_ts(2026, 12, 1))

    def test_explicit_zone_respected(self):
        self.assertEqual(queries.parse_date("2026-11-01T00:00:00-05:00"), utc_ts(2026, 11, 1, 5))

    def test_datetime_end_not_extended(self):
        self.assertEqual(queries.parse_date("2026-11-01T00:00:00+00:00", end=True), utc_ts(2026, 11, 1))

    def test_relative_days(self):
        self.assertAlmostEqual(queries.parse_date("30d"), time.time() - 30 * 86400, delta=5)

    def test_day_is_utc(self):
        self.assertEqual(queries.day(utc_ts(2026, 11, 1)), "2026-11-01")
        self.assertEqual(queries.day(utc_ts(2026, 11, 1, 23, 59)), "2026-11-01")
        self.assertIsNone(queries.day(None))


class MonthBoundaryTests(unittest.TestCase):
    def setUp(self):
        # Date-only banks report posted as midnight UTC of the posting day.
        self.tmp, self.conn = make_db([
            {"id": "oct31", "posted": utc_ts(2026, 10, 31), "amount": "-1.00", "description": "A"},
            {"id": "nov1", "posted": utc_ts(2026, 11, 1), "amount": "-2.00", "description": "B"},
            {"id": "nov30", "posted": utc_ts(2026, 11, 30), "amount": "-3.00", "description": "C"},
            {"id": "dec1", "posted": utc_ts(2026, 12, 1), "amount": "-4.00", "description": "D"},
        ])

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_november_contains_exactly_its_days(self):
        rows = queries.transactions(self.conn, since="2026-11-01", until="2026-11-30")
        self.assertEqual(sorted(r["id"] for r in rows), ["nov1", "nov30"])
        self.assertEqual({r["date"] for r in rows}, {"2026-11-01", "2026-11-30"})

    def test_summary_month(self):
        result = queries.summary(self.conn, since="2026-11-01", until="2026-11-30")
        self.assertEqual(result["accounts"][0]["money_out"], "5.00")
        self.assertEqual(result["since"], "2026-11-01T00:00:00+00:00")
        self.assertEqual(result["until_exclusive"], "2026-12-01T00:00:00+00:00")

    def test_top_merchants_month(self):
        result = recurring.top_merchants(self.conn, since="2026-11-01", until="2026-11-30")
        self.assertEqual(sum(m["transactions"] for m in result["merchants"]), 2)


class RecurringDatesTests(unittest.TestCase):
    def test_recurring_dates_are_utc_days(self):
        tmp, conn = make_db([
            {"id": f"n{i}", "posted": utc_ts(2026, m, 1), "amount": "-16.49", "description": "NETFLIX.COM"}
            for i, m in enumerate((8, 9, 10, 11))
        ])
        with tmp:
            result = recurring.find_recurring(conn, include_inactive=True)
            conn.close()
        series = result["recurring"][0]
        self.assertEqual(series["first_seen"], "2026-08-01")
        self.assertEqual(series["last_charged"], "2026-11-01")
        self.assertEqual(result["history_from"], "2026-08-01")


if __name__ == "__main__":
    unittest.main()
