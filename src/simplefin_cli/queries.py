import json
import datetime as dt
import re
import sqlite3
import unicodedata
from decimal import Decimal, InvalidOperation

from .client import SimpleFINError, sanitize, untrusted

TX_DATE = "COALESCE(NULLIF(t.posted, 0), t.transacted_at, t.first_seen)"


_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_date(value: str | None, *, end: bool = False) -> int | None:
    """Accepts YYYY-MM-DD, an ISO datetime, or a relative 'Nd' (N days ago).

    A bare YYYY-MM-DD is a UTC calendar day, the way SimpleFIN dates transactions (and the way
    budgeting apps such as Actual import them). With end=True it is inclusive: the bound becomes
    the start of the next day. A datetime without a zone is local time, and is used as given.
    """
    if not value:
        return None
    value = value.strip()
    if value.endswith("d") and value[:-1].isdigit():
        return int((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=int(value[:-1]))).timestamp())
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        raise SimpleFINError(f"Invalid date {value!r}: use YYYY-MM-DD or e.g. 30d") from None
    if _DATE_ONLY.match(value):
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
        if end:
            parsed += dt.timedelta(days=1)
    elif parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return int(parsed.timestamp())


def iso(ts: int | None) -> str | None:
    """A moment (sync time, balance time) in local time."""
    if not ts:
        return None
    return dt.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def day(ts: float | None) -> str | None:
    """A transaction's calendar day: the UTC date of its timestamp, as SimpleFIN means it."""
    if not ts:
        return None
    return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).date().isoformat()


def utc(ts: int | None) -> str | None:
    """A query bound, in UTC so it lines up with transaction days."""
    if ts is None:
        return None
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat(timespec="seconds")


def accounts(conn: sqlite3.Connection) -> list[dict]:
    # An account the Bridge left out of the latest trustworthy sync was removed or re-linked under
    # a new id there; its balance here is frozen and it would double up with its replacement.
    since, bad_accounts, bad_connections = _account_list_reference(conn)
    rows = conn.execute(
        """SELECT a.id, a.conn_id, a.name, a.currency, a.balance, a.available_balance, a.balance_date,
                  COALESCE(a.last_seen, a.updated_at) AS last_seen,
                  c.name AS connection, COALESCE(c.org_name, c.org_url) AS institution
           FROM accounts a LEFT JOIN connections c ON c.conn_id = a.conn_id
           ORDER BY institution, a.name"""
    ).fetchall()
    return [
        {
            "id": r["id"],
            "name": untrusted(r["name"]),
            "institution": untrusted(r["institution"]),
            "connection": untrusted(r["connection"]),
            "currency": r["currency"],
            "balance": r["balance"],
            "available_balance": r["available_balance"],
            "balance_date": iso(r["balance_date"]),
            "stale": bool(
                since and r["last_seen"] and r["last_seen"] < since
                and r["id"] not in bad_accounts and r["conn_id"] not in bad_connections
            ),
        }
        for r in rows
    ]


def _account_list_reference(conn: sqlite3.Connection) -> tuple[int | None, set[str], set[str]]:
    """When the latest trustworthy account list was fetched, and which accounts and connections in
    it had errors (and so can't be judged by their absence).

    A sync whose errors were all tied to particular accounts or connections still vouches for the
    rest; only an error that couldn't be placed (or an older run, recorded before problems were
    kept) needs a fully complete sync.
    """
    for r in conn.execute(
        "SELECT started_at, complete, problems FROM sync_runs WHERE ok=1 ORDER BY id DESC LIMIT 50"
    ):
        if r["complete"]:
            return r["started_at"], set(), set()
        try:
            problems = json.loads(r["problems"]) if r["problems"] else None
        except ValueError:
            problems = None
        if isinstance(problems, dict) and not problems.get("unscoped"):
            return r["started_at"], set(problems.get("accounts") or []), set(problems.get("connections") or [])
    return None, set(), set()


def to_cents(value: str) -> int:
    try:
        amount = Decimal(str(value).strip())
        if not amount.is_finite() or abs(amount) >= 10**13:
            raise InvalidOperation
        return int((amount * 100).to_integral_value())
    except ArithmeticError:  # InvalidOperation, Overflow
        raise SimpleFINError(f"Invalid amount {value!r}") from None


_DASHES = dict.fromkeys(map(ord, "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"), "-")


def _name_key(text: str) -> str:
    """An account name as it compares: ignoring case, accents, the kind of dash and runs of
    spaces, none of which people or agents reliably reproduce. Banks send names like
    "TS1 TFSA  (1111)" and "PCA \u2013 Everyday", which Markdown shows as "TS1 TFSA (1111)" and
    people type as "PCA - Everyday"; French names get typed without their accents."""
    text = unicodedata.normalize("NFKD", text).translate(_DASHES)
    return " ".join("".join(ch for ch in text if not unicodedata.combining(ch)).casefold().split())


def resolve_account_ids(conn: sqlite3.Connection, account: str | None) -> list[str] | None:
    """Match an account by exact id, then exact name, then name substring.

    The most specific rule that matches anything wins, so "Chequing" picks the account named
    exactly that rather than also sweeping in "US Chequing". Names compare by _name_key, folded in
    Python rather than by SQLite (which only folds ASCII case).
    """
    account = (account or "").strip()
    if not account:
        return None
    rows = conn.execute("SELECT id, name FROM accounts ORDER BY name").fetchall()
    # Compare the names as displayed (see client.untrusted), without hidden characters.
    wanted = _name_key(sanitize(account))
    shown = {r["id"]: _name_key(sanitize(r["name"] or "")) for r in rows}
    for matches in (
        lambda r: r["id"] == account,
        lambda r: shown[r["id"]] == wanted,
        lambda r: wanted in shown[r["id"]],
    ):
        ids = [r["id"] for r in rows if matches(r)]
        if ids:
            return ids
    return []


def matched_accounts(conn: sqlite3.Connection, ids: list[str] | None) -> list[dict] | None:
    if ids is None:
        return None
    if not ids:
        return []
    rows = conn.execute(
        f"SELECT id, name, currency FROM accounts WHERE id IN ({','.join('?' * len(ids))}) ORDER BY name",
        ids,
    ).fetchall()
    return [{"id": r["id"], "name": untrusted(r["name"]), "currency": r["currency"]} for r in rows]


def transactions(
    conn: sqlite3.Connection,
    *,
    account: str | None = None,
    since: str | None = None,
    until: str | None = None,
    search: str | None = None,
    min_amount: str | None = None,
    max_amount: str | None = None,
    pending: bool | None = None,
    limit: int = 100,
) -> list[dict]:
    return transaction_page(
        conn, account=account, since=since, until=until, search=search, min_amount=min_amount,
        max_amount=max_amount, pending=pending, limit=limit,
    )["transactions"]


def transaction_page(
    conn: sqlite3.Connection,
    *,
    account: str | None = None,
    since: str | None = None,
    until: str | None = None,
    search: str | None = None,
    min_amount: str | None = None,
    max_amount: str | None = None,
    pending: bool | None = None,
    limit: int = 100,
    max_limit: int = 5000,
) -> dict:
    """Transactions plus whether the limit cut the list short, and which accounts matched."""
    limit = max(1, min(int(limit), max_limit))
    where, params = [], []
    ids = resolve_account_ids(conn, account)
    page = {
        "transactions": [], "returned": 0, "truncated": False, "limit": limit,
        "matched_accounts": matched_accounts(conn, ids),  # None when no account filter was given
    }
    if ids is not None:
        if not ids:
            return page
        where.append(f"t.account_id IN ({','.join('?' * len(ids))})")
        params += ids
    if (start := parse_date(since)) is not None:
        where.append(f"{TX_DATE} >= ?")
        params.append(start)
    if (end := parse_date(until, end=True)) is not None:
        where.append(f"{TX_DATE} < ?")
        params.append(end)
    if search:
        where.append("(sf_clean(t.description) LIKE ? OR sf_clean(t.payee) LIKE ? OR sf_clean(t.memo) LIKE ?)")
        params += [f"%{sanitize(search)}%"] * 3
    if min_amount is not None:
        where.append("t.amount_cents >= ?")
        params.append(to_cents(min_amount))
    if max_amount is not None:
        where.append("t.amount_cents <= ?")
        params.append(to_cents(max_amount))
    if pending is not None:
        where.append("t.pending = ?")
        params.append(int(pending))
    sql = f"""SELECT t.*, a.name AS account_name, a.currency, {TX_DATE} AS date
              FROM transactions t LEFT JOIN accounts a ON a.id = t.account_id
              {'WHERE ' + ' AND '.join(where) if where else ''}
              ORDER BY date DESC, t.id DESC LIMIT ?"""
    params.append(limit + 1)  # one extra row tells us whether there were more
    rows = conn.execute(sql, params).fetchall()
    page["truncated"] = len(rows) > limit
    page["transactions"] = [
        {
            "date": day(r["date"]),
            "account": untrusted(r["account_name"]),
            "account_id": r["account_id"],
            "id": r["id"],
            "amount": r["amount"],
            "currency": r["currency"],
            "description": untrusted(r["description"]),
            "payee": untrusted(r["payee"]),
            "memo": untrusted(r["memo"]),
            "pending": bool(r["pending"]),
        }
        for r in rows[:limit]
    ]
    page["returned"] = len(page["transactions"])
    return page


def balance_history(conn: sqlite3.Connection, account: str, since: str | None = None) -> list[dict]:
    ids = resolve_account_ids(conn, account) or []
    if not ids:
        return []
    start = parse_date(since) or 0
    rows = conn.execute(
        f"""SELECT s.*, a.name FROM balance_snapshots s JOIN accounts a ON a.id = s.account_id
            WHERE s.account_id IN ({','.join('?' * len(ids))}) AND s.balance_date >= ?
            ORDER BY s.balance_date DESC""",
        (*ids, start),
    ).fetchall()
    return [
        {"account": untrusted(r["name"]), "date": iso(r["balance_date"]), "balance": r["balance"], "available_balance": r["available_balance"]}
        for r in rows
    ]


def summary(conn: sqlite3.Connection, *, since: str | None = "30d", until: str | None = None, account: str | None = None) -> dict:
    """Money in/out per account over a period, from posted (non-pending) transactions."""
    where, params = ["t.pending = 0"], []
    ids = resolve_account_ids(conn, account)
    if ids is not None:
        if not ids:
            return {"accounts": [], "matched_accounts": []}
        where.append(f"t.account_id IN ({','.join('?' * len(ids))})")
        params += ids
    if (start := parse_date(since)) is not None:
        where.append(f"{TX_DATE} >= ?")
        params.append(start)
    if (end := parse_date(until, end=True)) is not None:
        where.append(f"{TX_DATE} < ?")
        params.append(end)
    rows = conn.execute(
        f"""SELECT t.account_id, a.name, a.currency, COUNT(*) AS n,
                   SUM(CASE WHEN t.amount_cents > 0 THEN t.amount_cents ELSE 0 END) AS money_in,
                   SUM(CASE WHEN t.amount_cents < 0 THEN -t.amount_cents ELSE 0 END) AS money_out
            FROM transactions t JOIN accounts a ON a.id = t.account_id
            WHERE {' AND '.join(where)} GROUP BY t.account_id ORDER BY money_out DESC""",
        params,
    ).fetchall()
    fmt = lambda cents: f"{Decimal(cents or 0) / 100:.2f}"
    return {
        "since": utc(start),
        "until_exclusive": utc(end),
        "accounts": [
            {
                "account": untrusted(r["name"]), "account_id": r["account_id"], "currency": r["currency"],
                "transactions": r["n"], "money_in": fmt(r["money_in"]), "money_out": fmt(r["money_out"]),
            }
            for r in rows
        ],
        **({"matched_accounts": matched_accounts(conn, ids)} if ids is not None else {}),
    }
