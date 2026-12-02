import json
import os
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .client import sanitize

SCHEMA = """
CREATE TABLE IF NOT EXISTS connections (
    conn_id TEXT PRIMARY KEY,
    name TEXT,
    org_id TEXT,
    org_name TEXT,
    org_url TEXT,
    sfin_url TEXT,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    conn_id TEXT,
    name TEXT NOT NULL,
    currency TEXT,
    balance TEXT,
    available_balance TEXT,
    balance_date INTEGER,
    extra TEXT,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS balance_snapshots (
    account_id TEXT NOT NULL,
    balance_date INTEGER NOT NULL,
    balance TEXT NOT NULL,
    available_balance TEXT,
    PRIMARY KEY (account_id, balance_date)
);
CREATE TABLE IF NOT EXISTS transactions (
    account_id TEXT NOT NULL,
    id TEXT NOT NULL,
    posted INTEGER NOT NULL,
    transacted_at INTEGER,
    amount TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    description TEXT NOT NULL,
    payee TEXT,
    memo TEXT,
    pending INTEGER NOT NULL DEFAULT 0,
    extra TEXT,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    PRIMARY KEY (account_id, id)
);
DROP INDEX IF EXISTS transactions_by_date;
CREATE INDEX IF NOT EXISTS transactions_by_tx_date ON transactions (COALESCE(NULLIF(posted, 0), transacted_at, first_seen));
CREATE TABLE IF NOT EXISTS requests (
    at INTEGER NOT NULL,
    ok INTEGER NOT NULL,
    note TEXT
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value INTEGER
);
CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at INTEGER NOT NULL,
    finished_at INTEGER,
    window_start INTEGER,
    window_end INTEGER,
    ok INTEGER NOT NULL DEFAULT 0,
    complete INTEGER NOT NULL DEFAULT 0,
    accounts INTEGER,
    transactions_new INTEGER,
    transactions_updated INTEGER,
    errors TEXT
);
"""


def default_db_path() -> Path:
    override = os.environ.get("SIMPLEFIN_DB")
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "simplefin-cli" / "simplefin.db"


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or default_db_path()
    if not path.parent.exists():
        path.parent.mkdir(parents=True, mode=0o700)
    created = not path.exists()
    conn = sqlite3.connect(path, timeout=30)
    if created:
        os.chmod(path, 0o600)
    conn.row_factory = sqlite3.Row
    # Searches match the text as displayed (see client.untrusted), not hidden characters in it.
    conn.create_function("sf_clean", 1, lambda text: None if text is None else sanitize(text), deterministic=True)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    _add_column(conn, "sync_runs", "complete", "INTEGER NOT NULL DEFAULT 0")
    _add_column(conn, "accounts", "last_seen", "INTEGER")
    _add_column(conn, "sync_runs", "problems", "TEXT")
    return conn


def _add_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    if column in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
        return
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc):  # another process migrated it first
            raise


@contextmanager
def session(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    conn = connect(path)
    try:
        yield conn
    finally:
        conn.close()


MAX_AMOUNT = Decimal(10) ** 13  # far beyond any real transaction, well inside SQLite's INTEGER
MAX_TIMESTAMP = 10**11  # year 5138: anything later is garbage, and int(inf) would overflow


def to_cents(amount: object) -> int | None:
    """Whole cents for a SimpleFIN amount string, or None when it isn't a finite number."""
    if amount is None or isinstance(amount, bool):
        return None
    try:
        value = Decimal(str(amount).strip())
    except InvalidOperation:
        return None
    if not value.is_finite() or abs(value) >= MAX_AMOUNT:
        return None
    return int((value * 100).to_integral_value())


def begin_request(conn: sqlite3.Connection) -> int:
    """Record a request before sending it, so failures mid-flight still count against the quota."""
    row_id = conn.execute("INSERT INTO requests (at, ok) VALUES (?, 0)", (int(time.time()),)).lastrowid
    conn.commit()
    return row_id


def finish_request(conn: sqlite3.Connection, row_id: int, ok: bool, note: str = "") -> None:
    conn.execute("UPDATE requests SET ok=?, note=? WHERE rowid=?", (int(ok), note, row_id))
    conn.commit()


def requests_last_24h(conn: sqlite3.Connection) -> int:
    # Requests logged more than a day "in the future" were recorded while the clock was wrong;
    # counting them would block syncing until real time caught up with them.
    now = int(time.time())
    row = conn.execute(
        "SELECT COUNT(*) FROM requests WHERE at > ? AND at <= ?", (now - 86400, now + 86400)
    ).fetchone()
    return row[0]


def problem_scopes(data: dict) -> tuple[set[str], set[str], bool]:
    """Account and connection ids the Bridge reported act./con. errors for, and whether some
    problem couldn't be tied to one (which makes every account's data suspect)."""
    accounts, connections, unscoped = set(), set(), False
    errlist = data.get("errlist") or []
    for e in errlist:
        if not isinstance(e, dict):
            unscoped = True
            continue
        code = str(e.get("code") or "")
        if code.startswith("act."):
            if e.get("account_id"):
                accounts.add(e["account_id"])
            else:
                unscoped = True
        elif code.startswith("con."):
            if e.get("conn_id"):
                connections.add(e["conn_id"])
            else:
                unscoped = True
    # Protocol v1 only has free-text `errors`, which can't be tied to an account. (v2 responses
    # always carry an `errlist` key, even when empty.)
    if "errlist" not in data and data.get("errors"):
        unscoped = True
    return accounts, _resolve_connection_ids(data, connections), unscoped


def _resolve_connection_ids(data: dict, reported: set[str]) -> set[str]:
    """The connection ids in this response that the reported ones refer to.

    The Bridge has been seen reporting a connection error as "MBR-ab12..." while the same
    connection's accounts and entry in `connections` say "MX-MBR-ab12...", so a reported id also
    matches a known one that ends with "-<id>" (and the other way round).
    """
    if not reported:
        return reported
    known = {c.get("conn_id") for c in data.get("connections") or [] if isinstance(c, dict)}
    known |= {a.get("conn_id") for a in data.get("accounts") or [] if isinstance(a, dict)}
    resolved = set(reported)
    for k in known:
        if isinstance(k, str) and k and any(
            isinstance(r, str) and (k.endswith("-" + r) or r.endswith("-" + k)) for r in reported
        ):
            resolved.add(k)
    return resolved


def has_data_errors(data: dict) -> bool:
    accounts, connections, unscoped = problem_scopes(data)
    return bool(accounts or connections or unscoped)


def store_account_set(conn: sqlite3.Connection, data: dict, window: tuple[int, int] | None) -> dict:
    """Upsert one /accounts response. Returns counts of new and updated transactions."""
    now = int(time.time())
    new = updated = 0
    skipped: list[str] = []
    bad_accounts, bad_connections, unscoped_problem = problem_scopes(data)

    for c in data.get("connections") or []:
        conn.execute(
            """INSERT INTO connections (conn_id, name, org_id, org_name, org_url, sfin_url, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(conn_id) DO UPDATE SET name=excluded.name, org_id=excluded.org_id,
                 org_name=excluded.org_name, org_url=excluded.org_url, sfin_url=excluded.sfin_url,
                 updated_at=excluded.updated_at""",
            (c.get("conn_id"), c.get("name"), c.get("org_id"), c.get("org_name"), c.get("org_url"), c.get("sfin_url"), now),
        )

    for a in data.get("accounts") or []:
        if not isinstance(a, dict) or not a.get("id"):
            skipped.append("Skipped an account with no id")
            continue
        account_id = a["id"]
        conn_id = a.get("conn_id") or (a.get("org") or {}).get("id")
        # Name, currency and connection always follow the latest response; the balance only moves
        # forward in time, so an older window processed later can't overwrite a newer balance.
        newer = "(accounts.balance_date IS NULL OR excluded.balance_date >= accounts.balance_date)"
        conn.execute(
            f"""INSERT INTO accounts (id, conn_id, name, currency, balance, available_balance,
                  balance_date, extra, updated_at, last_seen)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET conn_id=excluded.conn_id, name=excluded.name,
                 currency=excluded.currency, extra=excluded.extra, updated_at=excluded.updated_at,
                 last_seen=excluded.last_seen,
                 balance=CASE WHEN {newer} THEN excluded.balance ELSE accounts.balance END,
                 available_balance=CASE WHEN {newer} THEN excluded.available_balance
                                        ELSE accounts.available_balance END,
                 balance_date=CASE WHEN {newer} THEN excluded.balance_date ELSE accounts.balance_date END""",
            (
                account_id, conn_id, a.get("name") or account_id, a.get("currency"), a.get("balance"),
                a.get("available-balance"), a.get("balance-date"),
                json.dumps(a["extra"]) if a.get("extra") else None, now, now,
            ),
        )
        if a.get("balance") is not None and a.get("balance-date"):
            conn.execute(
                """INSERT OR REPLACE INTO balance_snapshots (account_id, balance_date, balance, available_balance)
                   VALUES (?, ?, ?, ?)""",
                (account_id, a["balance-date"], a["balance"], a.get("available-balance")),
            )

        transactions = a.get("transactions")
        if transactions is None:
            continue
        seen_ids = []
        for t in transactions:
            problem = _transaction_problem(t)
            if problem:
                # One malformed record must not block every other account's sync, and must not
                # be stored as $0 where it would silently drop out of totals. It still counts as
                # seen, so a stored copy isn't deleted as a stale pending row.
                if isinstance(t, dict) and isinstance(t.get("id"), str) and t["id"]:
                    seen_ids.append(t["id"])
                label = _short(t.get("id") if isinstance(t, dict) else "?")
                skipped.append(f"Skipped transaction {label} in account {_short(account_id)}: {problem}")
                continue
            seen_ids.append(t["id"])
            existing = conn.execute(
                "SELECT 1 FROM transactions WHERE account_id=? AND id=?", (account_id, t["id"])
            ).fetchone()
            values = (
                int(t.get("posted") or 0), _int_or_none(t.get("transacted_at")), str(t["amount"]).strip(),
                to_cents(t["amount"]), t.get("description") or "", t.get("payee"), t.get("memo"),
                int(bool(t.get("pending"))), json.dumps(t["extra"]) if t.get("extra") else None,
            )
            if existing:
                conn.execute(
                    """UPDATE transactions SET posted=?, transacted_at=?, amount=?, amount_cents=?,
                         description=?, payee=?, memo=?, pending=?, extra=?, last_seen=?
                       WHERE account_id=? AND id=?""",
                    (*values, now, account_id, t["id"]),
                )
                updated += 1
            else:
                conn.execute(
                    """INSERT INTO transactions (posted, transacted_at, amount, amount_cents, description,
                         payee, memo, pending, extra, account_id, id, first_seen, last_seen)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (*values, account_id, t["id"], now, now),
                )
                new += 1

        # A pending transaction usually reappears under a new id once it posts, so pending rows
        # in the fetched window that the server no longer returns are stale.
        if (
            window is not None
            and not unscoped_problem
            and account_id not in bad_accounts
            and conn_id not in bad_connections
        ):
            # With nothing returned, `id NOT IN (NULL)` would match no row, so leave the clause out.
            not_seen = f"AND id NOT IN ({','.join('?' * len(seen_ids))})" if seen_ids else ""
            conn.execute(
                f"""DELETE FROM transactions WHERE account_id=? AND pending=1
                    AND COALESCE(NULLIF(posted, 0), transacted_at, first_seen) >= ?
                    AND COALESCE(NULLIF(posted, 0), transacted_at, first_seen) < ?
                    {not_seen}""",
                (account_id, window[0], window[1], *seen_ids),
            )

    conn.commit()
    if len(skipped) > MAX_SKIP_MESSAGES:  # keep sync status readable when a whole feed is malformed
        skipped = skipped[:MAX_SKIP_MESSAGES] + [f"...and {len(skipped) - MAX_SKIP_MESSAGES} more skipped records"]
    return {"new": new, "updated": updated, "skipped": skipped}


MAX_SKIP_MESSAGES = 20


def _short(value: object, limit: int = 60) -> str:
    text = sanitize(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _timestamp(value: object) -> int | None:
    """An epoch timestamp, or None when missing or not a plausible one."""
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        ts = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return ts if 0 <= ts <= MAX_TIMESTAMP else None


def _int_or_none(value: object) -> int | None:
    return _timestamp(value)


def _transaction_problem(t: object) -> str | None:
    if not isinstance(t, dict):
        return "not an object"
    if not isinstance(t.get("id"), str) or not t["id"]:
        return "no id"
    if to_cents(t.get("amount")) is None:
        return f"amount {_short(t.get('amount'))!r} is not a number"
    if t.get("posted") not in (None, 0, "") and _timestamp(t.get("posted")) is None:
        return f"posted {_short(t.get('posted'))!r} is not a timestamp"
    for field in ("description", "payee", "memo"):
        if t.get(field) is not None and not isinstance(t[field], str):
            return f"{field} is not text"
    return None


def collect_errors(data: dict) -> list[str]:
    errors = [
        sanitize((e.get("msg") or e.get("code") or e) if isinstance(e, dict) else e)
        for e in data.get("errlist") or []
    ]
    errors += [sanitize(e) for e in data.get("errors") or [] if sanitize(e) not in errors]
    return errors
