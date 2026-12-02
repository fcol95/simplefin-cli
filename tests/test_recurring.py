import tempfile
import time
import unittest
from pathlib import Path

from simplefin_cli import db, recurring

NOW = int(time.time())
DAY = 86400


def monthly(prefix, description, amounts, start_days_ago):
    """One charge every 30 days, oldest first, ending start_days_ago - 30*(n-1) days ago."""
    return [
        {"id": f"{prefix}{i}", "posted": NOW - (start_days_ago - 30 * i) * DAY, "amount": f"-{a}",
         "description": description}
        for i, a in enumerate(amounts)
    ]


class RecurringTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def store(self, *accounts):
        db.store_account_set(self.conn, {"accounts": [
            {"id": aid, "name": name, "currency": cur, "balance": "0", "balance-date": NOW, "transactions": txns}
            for aid, name, cur, txns in accounts
        ]}, None)


class CurrencyTests(RecurringTestCase):
    def test_top_merchants_split_by_currency(self):
        self.store(
            ("C", "Visa CAD", "CAD", [{"id": "c1", "posted": NOW - DAY, "amount": "-1000.00", "description": "BESTBUY"}]),
            ("U", "Visa USD", "USD", [{"id": "u1", "posted": NOW - DAY, "amount": "-1000.00", "description": "BESTBUY"}]),
        )
        merchants = recurring.top_merchants(self.conn)["merchants"]
        self.assertEqual(sorted((m["currency"], m["spent"]) for m in merchants),
                         [("CAD", "1000.00"), ("USD", "1000.00")])

    def test_recurring_totals_per_currency(self):
        self.store(
            ("C", "Visa CAD", "CAD", monthly("c", "NETFLIX.COM", ["16.49"] * 4, 95)),
            ("U", "Visa USD", "USD", monthly("u", "GITHUB", ["10.00"] * 4, 95)),
        )
        result = recurring.find_recurring(self.conn)
        self.assertEqual(set(result["active_monthly_totals"]), {"CAD", "USD"})
        self.assertNotIn("active_monthly_total", result)

    def test_same_subscription_on_two_accounts_detected_twice(self):
        self.store(
            ("C", "Visa CAD", "CAD", monthly("c", "SPOTIFY", ["10.99"] * 5, 125)),
            ("U", "Visa USD", "USD", monthly("u", "SPOTIFY", ["10.99"] * 5, 120)),
        )
        series = [r for r in recurring.find_recurring(self.conn)["recurring"] if r["merchant"].startswith("SPOTIFY")]
        self.assertEqual(sorted(r["currency"] for r in series), ["CAD", "USD"])


class DetectionTests(RecurringTestCase):
    def netflix(self, include_inactive=False):
        result = recurring.find_recurring(self.conn, include_inactive=include_inactive)
        return [r for r in result["recurring"] if r["merchant"].startswith("NETFLIX")], result

    def test_price_increase_reported_at_new_price(self):
        self.store(("C", "Visa", "CAD", monthly("n", "NETFLIX.COM", ["16.49"] * 5 + ["18.99"], 155)))
        netflix, result = self.netflix()
        self.assertEqual(len(netflix), 1)
        series = netflix[0]
        self.assertEqual(
            (series["status"], series["kind"], series["confidence"]), ("active", "subscription", "high")
        )
        self.assertEqual((series["typical_amount"], series["previous_amount"]), ("18.99", "16.49"))
        self.assertEqual(series["monthly_cost"], "18.99")
        self.assertEqual(result["active_monthly_totals"], {"CAD": "18.99"})

    def test_price_increase_after_old_series_lapsed(self):
        # The new price was charged once, long enough ago that the old series alone looks cancelled.
        self.store(("C", "Visa", "CAD", monthly("n", "NETFLIX.COM", ["16.49"] * 5 + ["18.99"], 175)))
        netflix, _ = self.netflix()
        self.assertEqual(len(netflix), 1)
        self.assertEqual((netflix[0]["status"], netflix[0]["typical_amount"]), ("active", "18.99"))

    def test_price_increase_charged_twice_is_one_series(self):
        self.store(("C", "Visa", "CAD", monthly("n", "NETFLIX.COM", ["16.49"] * 5 + ["18.99"] * 2, 185)))
        netflix, _ = self.netflix(include_inactive=True)
        self.assertEqual(len(netflix), 1)
        self.assertEqual(netflix[0]["typical_amount"], "18.99")

    def test_two_subscriptions_at_one_merchant_are_not_a_price_change(self):
        # Two Apple subscriptions on one card, billed a few days apart every month.
        charges = monthly("a", "APPLE.COM/BILL", ["10.99"] * 5, 148) + monthly("b", "APPLE.COM/BILL", ["12.99"] * 5, 121)
        self.store(("C", "Visa", "CAD", charges))
        result = recurring.find_recurring(self.conn)
        apple = sorted(s["typical_amount"] for s in result["recurring"])
        self.assertEqual(apple, ["10.99", "12.99"])
        self.assertTrue(all("previous_amount" not in s for s in result["recurring"]))
        self.assertEqual(result["active_monthly_totals"], {"CAD": "23.98"})

    def test_one_off_purchase_is_not_a_price_change(self):
        charges = monthly("a", "APPLE.COM/BILL", ["12.99"] * 6, 155)
        charges.append({"id": "inapp", "posted": NOW - 15 * DAY, "amount": "-14.99", "description": "APPLE.COM/BILL"})
        self.store(("C", "Visa", "CAD", charges))
        apple = recurring.find_recurring(self.conn)["recurring"]
        self.assertEqual(len(apple), 1)
        self.assertEqual((apple[0]["kind"], apple[0]["typical_amount"]), ("subscription", "12.99"))
        self.assertNotIn("previous_amount", apple[0])

    def test_add_on_next_to_varying_bill_both_kept(self):
        addon = monthly("s", "BELL CANADA", ["10.00"] * 6, 165)
        bill = [
            {"id": f"b{i}", "posted": NOW - (167 - 15 * i) * DAY, "amount": f"-{a}", "description": "BELL CANADA"}
            for i, a in enumerate(["72.10", "87.40", "79.50", "75.00", "84.20", "79.90", "73.30", "86.00",
                                   "78.10", "80.00", "76.40", "82.60"])
        ]
        self.store(("C", "Chequing", "CAD", addon + bill))
        series = recurring.find_recurring(self.conn)["recurring"]
        self.assertIn("10.00", [s["typical_amount"] for s in series])

    def test_four_weekly_coffees_not_high_confidence(self):
        self.store(("C", "Debit", "CAD", [
            {"id": f"t{i}", "posted": NOW - (1 + 7 * i) * DAY, "amount": "-5.00", "description": "TIM HORTONS #1234"}
            for i in range(4)
        ]))
        hits = recurring.find_recurring(self.conn)["recurring"]
        for h in hits:
            self.assertNotEqual(h["confidence"], "high")

    def test_three_weekly_visits_are_a_habit(self):
        self.store(("C", "Debit", "CAD", [
            {"id": f"t{i}", "posted": NOW - (1 + 7 * i) * DAY, "amount": "-5.00", "description": "TIM HORTONS #1234"}
            for i in range(3)
        ]))
        self.assertEqual(recurring.find_recurring(self.conn)["recurring"], [])

    def test_status_judged_against_when_the_account_last_refreshed(self):
        self.store(("C", "Visa", "CAD", monthly("n", "NETFLIX.COM", ["16.49"] * 4, 150)))
        # Last charge was 60 days ago: cancelled by the wall clock, but the bank stopped refreshing
        # this account 55 days ago.
        self.conn.execute("UPDATE accounts SET balance_date=?", (NOW - 55 * DAY,))
        self.conn.commit()
        result = recurring.find_recurring(self.conn, include_inactive=True)
        self.assertEqual(result["recurring"][0]["status"], "active")

    def test_refreshed_account_still_reports_cancellation(self):
        self.store(("C", "Visa", "CAD", monthly("n", "NETFLIX.COM", ["16.49"] * 4, 150)))
        result = recurring.find_recurring(self.conn, include_inactive=True)
        self.assertEqual(result["recurring"][0]["status"], "possibly cancelled")


class TransferTests(unittest.TestCase):
    def row(self, description):
        return {"description": description, "payee": None}

    def test_canadian_transfers_and_card_payments(self):
        for d in ("TFR-TO C/C 1234", "Virement entre folios", "Virement entre comptes",
                  "Transfert entre comptes", "Paiement Visa Desjardins", "PAIEMENT - MERCI",
                  "Paiement carte de cr\u00e9dit", "Online Banking transfer - 1234",
                  "PAYMENT FROM - *****12*3456", "Paiement facture - AccesD Internet /Visa Desjardins",
                  "ONLINE TRANSFER TO SAVINGS"):
            self.assertTrue(recurring.is_transfer(self.row(d)), d)

    def test_spending_is_not_a_transfer(self):
        for d in ("INTERAC E-TRF SENT LANDLORD", "INTERAC e-Transfer To: John", "ETRANSFER TO LANDLORD",
                  "Virement Interac \u00e0 JEAN TREMBLAY", "Virement Interac envoy\u00e9",
                  "VIREMENT INTERAC A: PROPRIO", "Transfert Interac", "Virement - Paiement de loyer",
                  "Paiement facture - AccesD Internet /Hydro-Quebec", "PAIEMENT CARTE DEBIT METRO",
                  "NETFLIX.COM", "TIM HORTONS #1234 MONTREAL QC"):
            self.assertFalse(recurring.is_transfer(self.row(d)), d)

    def test_payroll_is_not_a_card_payment(self):
        self.assertFalse(recurring.is_transfer(self.row("PAYROLL PAYMENT FROM ACME")))


class MerchantKeyTests(unittest.TestCase):
    def test_provinces_stripped(self):
        self.assertEqual(recurring.merchant_key("TIM HORTONS #1234 MONTREAL QC"), "TIM HORTONS MONTREAL")
        self.assertEqual(recurring.merchant_key("NETFLIX.COM 866-579-7172 ON"), "NETFLIX.COM")

    def test_prefixes_need_word_boundary(self):
        self.assertEqual(recurring.merchant_key("GOOGLEPLEX CAFE"), "GOOGLEPLEX CAFE")
        self.assertEqual(recurring.merchant_key("GOOGLE *YOUTUBE PREMIUM"), "YOUTUBE PREMIUM")
        self.assertEqual(recurring.merchant_key("PAYPAL *AUTODESK 4029357733 CA"), "AUTODESK")

    def test_leading_number_kept(self):
        self.assertEqual(recurring.merchant_key("407 ETR 123456789"), "407 ETR")
        self.assertEqual(recurring.merchant_key("STORE 12345 TORONTO"), "STORE TORONTO")
        self.assertEqual(recurring.merchant_key("0123 TIM HORTONS MONTREAL QC"), "TIM HORTONS MONTREAL")

    def test_desjardins_bill_payment_named_by_payee(self):
        self.assertEqual(
            recurring.merchant_key("Paiement facture - AccesD Internet /Hydro-Quebec"), "HYDRO-QUEBEC"
        )
        self.assertEqual(recurring.merchant_key("Paiement facture - AccesD Internet /Bell Canada"), "BELL CANADA")


if __name__ == "__main__":
    unittest.main()
