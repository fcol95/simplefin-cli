"""Merchant normalization, recurring-charge detection and merchant spending rollups."""

import re
import sqlite3
import statistics
import time
from collections import Counter, defaultdict
from decimal import Decimal

from . import queries
from .client import untrusted
from .queries import TX_DATE, day, parse_date, utc

DAY = 86400

# Payment wrappers and processors that prefix the real merchant name.
_PREFIXES = re.compile(
    r"^(?:APLPAY|APPLE PAY|GOOGLE \*|GOOGLE\b|PAYPAL \*|PAYPAL\b|PP\*|SQ \*|SQ\*|TST\* ?|TST\*|SP \*|SP |"
    r"DD \*|DOORDASH\*|IC\* ?|PY \*|CKO\*|BT\*|FS \*|WPY\*|POS |ACH |DEBIT |RECURRING |PURCHASE )\s*",
    re.I,
)
# US states and Canadian provinces/territories, which banks append after the merchant's city.
_REGIONS = set(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
    "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC "
    "AB BC MB NB NL NS NT NU ON PE QC SK YT".split()
)

# Money moving between the user's own accounts or paying off a card, not spending. Payments to
# other people (Zelle, Interac e-Transfer / Virement Interac) stay in: rent and the like are real
# spending.
_TRANSFER = re.compile(
    r"ONLINE TRANSFER|(?<!E-)\bTRANSFER (TO|FROM)|AUTOPAY|AUTO PAY|PAYMENT[ -]*THANK YOU|MOBILE PAYMENT|"
    r"ONLINE PAYMENT|PAYMENT RECEIVED|AMERICAN EXPRESS (CREDIT|TRA)|CREDIT CARD PAYMENT|EPAYMENT|EPAY |"
    # Canadian banks, English and French: "TFR-TO C/C", "Online Banking transfer", "PAYMENT FROM -
    # *****12*3456" (card side), "Virement entre folios", "Transfert entre comptes",
    # "Paiement Visa Desjardins", "Paiement facture - AccesD Internet /Visa Desjardins",
    # "PAIEMENT - MERCI".
    r"\bTFR-|ONLINE BANKING TRANSFER|^PAYMENT FROM\b|\bVIREMENT ENTRE\b|\bTRANSFERT ENTRE\b|"
    r"PAIEMENT[ -]*MERCI|PAIEMENT (CARTE (DE )?CR[E\u00c9]DIT|VISA|MASTERCARD|MC\b|AMEX|AMERICAN EXPRESS)|"
    # Desjardins in English, as SimpleFIN Bridge (via MX) passes it on: "Transfer between folios
    # /to XXX1111-PCA", "Transfer - AccesD - Internet /to XXX2222-PCA" (the member's own folios
    # are masked; a transfer to someone else's account shows its number and stays in), "Bill
    # payment - AccesD - Internet /Platinum Visa Rewards Card", and on the card side
    # "PAIEMENT CAISSE" / "BRANCH PAYMENT".
    r"\bTRANSFER BETWEEN\b|^(TRANSFER|VIREMENT)\b.*/\s*(TO|FROM|[A\u00c0]|DE)\s+XXX\d|"
    r"^PAIEMENT CAISSE\b|\bBRANCH PAYMENT\b|"
    r"^(PAIEMENT FACTURE|BILL PAYMENT)\b.*/\s*MC\b|"
    r"^(PAIEMENT FACTURE|BILL PAYMENT)\b.*/.*\b(VISA|MASTERCARD|AMEX|AMERICAN EXPRESS)\b",
    re.I,
)
# Desjardins bill payments name the payee after a slash: "Paiement facture - AccesD Internet
# /Hydro-Quebec", "Bill payment - AccesD - Internet /Hydro-Quebec". Without this every bill
# would share one merchant name.
_BILL_PAYMENT = re.compile(r"^(?:PAIEMENT FACTURE|BILL PAYMENT)\b.*/\s*(\S.*)$", re.I)
# Interac e-Transfers name the other person after a slash: "Interac e-Transfer to /JOHN DOE/".
_INTERAC = re.compile(r"^(?:INTERAC E-TRANSFER|VIREMENT INTERAC)\b[^/]*/\s*(?P<who>[^/]*[^/\s])", re.I)
# A web domain ending, which aggregators add to a merchant's name one month and not the next.
_DOMAIN_END = re.compile(r"\.(?:COM|CA|NET|ORG|IO|AI|CO)$")
# Card-present (tap to pay) purchases are almost never subscriptions.
_CARD_PRESENT = re.compile(r"^(APLPAY|APPLE PAY)\b", re.I)

# Cadence name, nominal days, accepted interval range.
CADENCES = [
    ("weekly", 7, (5, 9)),
    ("biweekly", 14, (12, 17)),
    ("monthly", 30.44, (25, 36)),
    ("quarterly", 91.3, (80, 100)),
    ("yearly", 365.25, (340, 390)),
]


def merchant_key(description: str) -> str:
    """Reduce a raw bank description to a stable merchant name, e.g.
    'PAYPAL *AUTODESK 4029357733 CA' -> 'AUTODESK', 'AplPay CHICK-FIL-A #JACKSONVILLE FL' -> 'CHICK-FIL-A'.
    """
    text = description.upper().strip()
    if bill := _BILL_PAYMENT.match(text):
        text = bill.group(1)
    for _ in range(3):
        stripped = _PREFIXES.sub("", text)
        if stripped == text:
            break
        text = stripped
    tokens = []
    for raw in re.split(r"\s+", text):
        token = raw.strip(".,;:*")
        if not token or token.startswith("#"):
            continue
        # Phone numbers, store and reference ids; but a short number that starts the name is
        # part of it (407 ETR). Store numbers usually carry a leading zero, so those still go.
        leading_name_number = not tokens and token.isdigit() and len(token) <= 4 and not token.startswith("0")
        if sum(ch.isdigit() for ch in token) >= 3 and not leading_name_number:
            continue
        tokens.append(token)
    while len(tokens) > 1 and tokens[-1] in _REGIONS:
        tokens.pop()
    # Domains like APPLE.COM/BILL keep only the domain.
    tokens = [re.sub(r"(\.COM|\.NET|\.IO|\.AI|\.CO)/.*$", r"\1", t) for t in tokens]
    key = " ".join(tokens[:3]) if tokens else description.upper().strip()
    return key or "UNKNOWN"


def merchant_name(row) -> str:
    """The merchant a transaction belongs to: its payee when the bank or aggregator gave one,
    else its description, normalized by merchant_key.

    Interac e-Transfers are named after the other person instead: aggregators (MX, behind
    SimpleFIN Bridge) give every one of them the payee "Interac e-Transfer", which would lump the
    rent in with every payment to or from a friend.
    """
    if who := _INTERAC.match(row["description"] or ""):
        return "INTERAC " + merchant_key(who.group("who"))
    return merchant_key(row["payee"] or row["description"])


def _group_key(name: str) -> str:
    """Names that differ only by a domain ending are one merchant: the same monthly charge has
    arrived as "Spotify" one month and "Spotify.com" the next."""
    return _DOMAIN_END.sub("", name)


def _rows(conn: sqlite3.Connection, start: int | None, end: int | None) -> list[sqlite3.Row]:
    where, params = ["t.pending = 0"], []
    if start is not None:
        where.append(f"{TX_DATE} >= ?")
        params.append(start)
    if end is not None:
        where.append(f"{TX_DATE} < ?")
        params.append(end)
    return conn.execute(
        f"""SELECT t.description, t.payee, t.memo, t.amount_cents, {TX_DATE} AS date, a.name AS account,
                   t.account_id, COALESCE(a.currency, '') AS currency
            FROM transactions t JOIN accounts a ON a.id = t.account_id
            WHERE {' AND '.join(where)} ORDER BY date""",
        params,
    ).fetchall()


def is_transfer(row: sqlite3.Row) -> bool:
    return bool(_TRANSFER.search(row["description"] or "") or _TRANSFER.search(row["payee"] or ""))


def _money(cents: float) -> str:
    return f"{Decimal(round(cents)) / 100:.2f}"


def _reference_times(conn: sqlite3.Connection) -> dict[str, float]:
    """Per account, the time to judge "still active" against: when the bank last refreshed that
    account (its balance date), not the wall clock. Otherwise a connection that stopped updating,
    or weeks of failed syncs, would make every subscription on it look cancelled.

    An account the Bridge no longer returns (stale: closed, or re-linked under a new id) is judged
    against the wall clock instead, so its subscriptions don't stay "active" forever.
    """
    now = time.time()
    stale_ids = {a["id"] for a in queries.accounts(conn) if a["stale"]}
    return {
        r["id"]: now if r["id"] in stale_ids or not r["balance_date"] else min(now, r["balance_date"])
        for r in conn.execute("SELECT id, balance_date FROM accounts")
    }


_NOMINAL = {name: (nominal, band) for name, nominal, band in CADENCES}


def _continue_after_price_change(
    hit: dict, bucket: list[sqlite3.Row], charges: list[sqlite3.Row], now: float
) -> list[sqlite3.Row]:
    """Extend an exact-price series with the charges that follow it at a new, steady price.

    A price increase ends the old series; the new price may have been charged only once so far.
    The later charges must come one cadence after the old series and after each other, and agree
    with each other within 2%, so an in-app purchase or a separate add-on doesn't count.
    Returns the charges it took over (empty when there was no price change).
    """
    nominal, (low, high) = _NOMINAL[hit["cadence"]]
    old_amount = statistics.median(abs(c["amount_cents"]) for c in bucket)
    last = max(c["date"] for c in bucket)
    later = sorted((c for c in charges if c["date"] > last), key=lambda c: c["date"])
    if not later:
        return []
    new_amount = abs(later[0]["amount_cents"])
    if abs(new_amount - old_amount) > old_amount * 0.25 or new_amount == old_amount:
        return []

    def at_new_price(c: sqlite3.Row) -> bool:
        return abs(abs(c["amount_cents"]) - new_amount) <= max(50, new_amount * 0.02)

    # The new price must start after the old one stopped: if it was also charged while the old
    # series ran, it's a second subscription at the same merchant, not a price change.
    if any(at_new_price(c) for c in charges if c["date"] <= last):
        return []
    previous = last
    for c in later:
        gap = (c["date"] - previous) / DAY
        if not low <= gap <= high or not at_new_price(c):
            return []
        previous = c["date"]
    newest = later[-1]
    next_expected = newest["date"] + nominal * DAY
    hit.update({
        "previous_amount": hit["typical_amount"],
        "typical_amount": _money(new_amount),
        "latest_amount": _money(abs(newest["amount_cents"])),
        "monthly_cost": _money(new_amount * 30.44 / nominal),
        "yearly_cost": _money(new_amount * 365.25 / nominal),
        "occurrences": hit["occurrences"] + len(later),
        "last_charged": day(newest["date"]),
        "next_expected": day(next_expected),
        "status": "active" if (now - next_expected) / DAY <= max(7, nominal * 0.5) else "possibly cancelled",
        "example": untrusted(newest["description"]),
    })
    return later


def _cadence_for(intervals: list[float]) -> tuple[str, float] | None:
    median = statistics.median(intervals)
    for name, nominal, (low, high) in CADENCES:
        if low <= median <= high:
            in_band = sum(1 for d in intervals if low <= d <= high)
            # Allow one skipped or doubled period when there's enough data.
            if in_band >= max(1, len(intervals) - 1) or in_band / len(intervals) >= 0.75:
                return name, nominal
    return None


def _fixed_buckets(charges: list[sqlite3.Row]) -> list[list[sqlite3.Row]]:
    """Group charges whose amounts are within 2% (min 50 cents) of each other."""
    ordered = sorted(charges, key=lambda c: abs(c["amount_cents"]))
    buckets: list[list[sqlite3.Row]] = []
    for c in ordered:
        amount = abs(c["amount_cents"])
        if buckets:
            anchor = abs(buckets[-1][0]["amount_cents"])
            if amount - anchor <= max(50, anchor * 0.02):
                buckets[-1].append(c)
                continue
        buckets.append([c])
    return [b for b in buckets if len(b) >= 2]


def _evaluate(
    matched: list[sqlite3.Row], charges: list[sqlite3.Row], now: float, min_occurrences: int, *, fixed: bool
) -> dict | None:
    if len(matched) < max(2, min_occurrences):
        return None
    amounts = [abs(c["amount_cents"]) for c in matched]
    mean = statistics.mean(amounts)
    cv = statistics.pstdev(amounts) / mean if mean else 1.0
    # Collapse same-day duplicates (split charges) before measuring intervals.
    days = sorted({int(c["date"] // DAY) for c in matched})
    occurrences = len(days)
    if occurrences < max(2, min_occurrences):
        return None
    cadence = _cadence_for([b - a for a, b in zip(days, days[1:])])
    if cadence is None:
        return None
    name, nominal = cadence
    frequent = name in ("weekly", "biweekly")
    # A few visits a week apart is a habit (the Friday coffee), not a subscription.
    if frequent and (occurrences < 4 or cv > 0.12):
        return None
    # Tap-to-pay purchases are shopping unless identical and monthly or longer (a membership
    # paid in person). A loose cluster at a merchant that mostly charges other amounts is too.
    card_present = all(_CARD_PRESENT.match(c["description"] or "") for c in matched)
    # An exact-price pair among dozens of other purchases (two Amazon orders a month apart within
    # 50 cents) is chance; a second subscription next to another one at the merchant isn't.
    mostly_other = len(matched) / len(charges) < (0.25 if fixed else 0.6)
    if (card_present or mostly_other) and not (occurrences >= 3 and cv <= 0.02 and not frequent):
        return None
    last = max(c["date"] for c in matched)
    next_expected = last + nominal * DAY
    active = (now - next_expected) / DAY <= max(7, nominal * 0.5)
    typical = statistics.median(amounts)
    if occurrences >= (6 if frequent else 3) and cv <= 0.05:
        confidence = "high"
    elif occurrences >= 3 or cv <= 0.02:
        confidence = "medium"
    else:
        confidence = "low"
    latest = max(matched, key=lambda c: c["date"])
    example = latest["description"]
    if example.upper().startswith("PLAN FEE"):
        kind = "installment plan fee"
    elif cv > 0.05:
        kind = "bill"
    else:
        kind = "subscription"
    return {
        "kind": kind,
        "cadence": name,
        "typical_amount": _money(typical),
        "latest_amount": _money(abs(latest["amount_cents"])),
        "currency": latest["currency"],
        "amount_varies": cv > 0.05,
        "monthly_cost": _money(typical * 30.44 / nominal),
        "yearly_cost": _money(typical * 365.25 / nominal),
        "occurrences": occurrences,
        "first_seen": day(min(c["date"] for c in matched)),
        "last_charged": day(last),
        "next_expected": day(next_expected),
        "status": "active" if active else "possibly cancelled",
        "confidence": confidence,
        "accounts": sorted({untrusted(c["account"]) for c in matched}),
        "example": untrusted(example),
    }


def find_recurring(
    conn: sqlite3.Connection,
    *,
    since: str | None = None,
    min_occurrences: int = 2,
    include_inactive: bool = False,
    include_income: bool = False,
) -> dict:
    """Detect charges that repeat on a regular cadence with a consistent amount."""
    reference = _reference_times(conn)
    rows = _rows(conn, parse_date(since), None)
    # Per account: the same subscription on two cards (or two family plans) is two series, and
    # interleaving them would hide both behind irregular intervals.
    groups: dict[tuple[str, str, str], list[sqlite3.Row]] = defaultdict(list)
    names: dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        if r["amount_cents"] == 0 or (r["amount_cents"] > 0 and not include_income) or is_transfer(r):
            continue
        direction = "out" if r["amount_cents"] < 0 else "in"
        name = merchant_name(r)
        names[_group_key(name)][name] += 1
        groups[(_group_key(name), r["account_id"], direction)].append(r)

    results = []
    for (key, account_id, direction), charges in groups.items():
        if len(charges) < max(2, min_occurrences):
            continue
        merchant = names[key].most_common(1)[0][0]
        now = reference.get(account_id, time.time())
        # First look for exact-price series (one merchant can bill several subscriptions, e.g.
        # Apple or Google); fall back to a looser cluster for bills that vary (utilities, phone).
        fixed = []
        for bucket in _fixed_buckets(charges):
            hit = _evaluate(bucket, charges, now, min_occurrences, fixed=True)
            if hit:
                fixed.append((bucket, hit))
        # A series followed by steady charges at a new price is one subscription after a price
        # change; drop any series made only of the charges it took over.
        taken: set[int] = set()
        for bucket, hit in fixed:
            if not any(id(c) in taken for c in bucket):
                taken.update(id(c) for c in _continue_after_price_change(hit, bucket, charges, now))
        found = [hit for bucket, hit in fixed if not all(id(c) in taken for c in bucket)]
        if not found:
            amounts = [abs(c["amount_cents"]) for c in charges]
            median_amount = statistics.median(amounts)
            tolerance = max(200, median_amount * 0.15)
            cluster = [c for c in charges if abs(abs(c["amount_cents"]) - median_amount) <= tolerance]
            hit = _evaluate(cluster, charges, now, min_occurrences, fixed=False)
            if hit:
                found.append(hit)
        for hit in found:
            if hit["status"] != "active" and not include_inactive:
                continue
            label = untrusted(merchant)
            hit["merchant"] = label if len(found) == 1 else f"{label} ({hit['typical_amount']})"
            hit["direction"] = direction
            if direction == "in":
                hit["kind"] = "income"
            results.append(hit)

    results.sort(key=lambda r: -float(r["monthly_cost"]))
    outflows = [r for r in results if r["direction"] == "out" and r["status"] == "active"]
    data_start = conn.execute(f"SELECT MIN({TX_DATE}) FROM transactions t").fetchone()[0]
    return {
        "recurring": results,
        # Per currency: adding CAD and USD charges together would give a meaningless number.
        "active_monthly_totals": _totals_by_currency(outflows, "monthly_cost"),
        "active_yearly_totals": _totals_by_currency(outflows, "yearly_cost"),
        "history_from": day(data_start),
        "note": "Yearly and quarterly charges need history longer than one period to be detected.",
    }


def _totals_by_currency(series: list[dict], field: str) -> dict[str, str]:
    cents: dict[str, int] = defaultdict(int)
    for s in series:
        cents[s["currency"]] += round(Decimal(s[field]) * 100)
    return {currency: _money(total) for currency, total in sorted(cents.items())}


def top_merchants(
    conn: sqlite3.Connection,
    *,
    since: str | None = "30d",
    until: str | None = None,
    limit: int = 20,
    include_transfers: bool = False,
) -> dict:
    """Spending (outflows, excluding pending and transfers) grouped by normalized merchant and
    currency: the same merchant charged in CAD and USD is two lines, never one mixed total."""
    start, end = parse_date(since), parse_date(until, end=True)
    totals: dict[tuple[str, str], dict] = {}
    for r in _rows(conn, start, end):
        if r["amount_cents"] >= 0 or (not include_transfers and is_transfer(r)):
            continue
        name = merchant_name(r)
        entry = totals.setdefault(
            (_group_key(name), r["currency"]),
            {"names": Counter(), "currency": r["currency"], "cents": 0, "transactions": 0, "accounts": set()},
        )
        entry["names"][name] += 1
        entry["cents"] += -r["amount_cents"]
        entry["transactions"] += 1
        entry["accounts"].add(r["account"])
    ranked = sorted(totals.values(), key=lambda e: -e["cents"])[: max(1, limit)]
    for e in ranked:
        e["merchant"] = e["names"].most_common(1)[0][0]
    return {
        "since": utc(start),
        "until_exclusive": utc(end),
        "merchants": [
            {
                "merchant": untrusted(e["merchant"]),
                "currency": e["currency"],
                "spent": _money(e["cents"]),
                "transactions": e["transactions"],
                "average": _money(e["cents"] / e["transactions"]),
                "accounts": sorted({untrusted(a) for a in e["accounts"]}),
            }
            for e in ranked
        ],
    }
