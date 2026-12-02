import json
import os
import sqlite3
import sys
import threading
import time

from . import client, db

DAY = 86400
OVERLAP_DAYS = 5
WINDOW_DAYS = 45  # Bridge allows 90 but warns above 45 and says it may cap there.
DAILY_BUDGET = 20  # Bridge expects <=24 requests/day and disables tokens that keep exceeding it.
DEFAULT_AUTO_SYNC_HOURS = 12
# Minimum gap between automatic attempts across every process sharing the database, so failures
# (or several MCP servers running at once) can't burn the quota: at most 8 auto attempts a day.
AUTO_SYNC_RETRY_SECONDS = 3 * 3600


class QuotaExceeded(client.SimpleFINError):
    pass


# The latest run is the one written last (highest id), not the one with the highest finished_at:
# a run recorded while the clock was ahead would otherwise hide every real run after it.
def last_successful_sync(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM sync_runs WHERE ok=1 ORDER BY id DESC LIMIT 1").fetchone()


def last_complete_sync(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM sync_runs WHERE ok=1 AND complete=1 ORDER BY id DESC LIMIT 1"
    ).fetchone()


def auto_sync_interval() -> int:
    """Seconds after which data counts as stale; 0 disables auto-sync. Env: SIMPLEFIN_AUTO_SYNC_HOURS."""
    raw = os.environ.get("SIMPLEFIN_AUTO_SYNC_HOURS", "")
    try:
        hours = float(raw) if raw.strip() else DEFAULT_AUTO_SYNC_HOURS
    except ValueError:
        hours = DEFAULT_AUTO_SYNC_HOURS
    return max(0, int(hours * 3600))


def claim_sync_lease(conn: sqlite3.Connection, min_gap: int) -> bool:
    """Atomically claim the right to sync if nobody claimed it in the last `min_gap` seconds.

    A lease may sit up to a day in the future (the back-off after a revoked token); one further
    out can only come from a clock that was wrong, and is ignored rather than blocking forever.
    """
    now = int(time.time())
    conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('sync_lease', 0)")
    claimed = conn.execute(
        "UPDATE meta SET value=? WHERE key='sync_lease' AND (value <= ? OR value > ?)",
        (now, now - min_gap, now + DAY),
    ).rowcount == 1
    conn.commit()
    return claimed


def is_stale(conn: sqlite3.Connection, interval: int | None = None) -> bool:
    interval = auto_sync_interval() if interval is None else interval
    if interval <= 0:
        return False
    last = last_successful_sync(conn)
    if last is None:
        return True
    age = time.time() - last["finished_at"]
    return age >= interval or age < 0  # a sync "from the future" means the clock was wrong


def maybe_sync(conn: sqlite3.Connection) -> dict | None:
    """Sync if auto-sync is on, credentials exist, data is stale, and no recent attempt anywhere.

    Returns the sync result, {"error": ...} on failure, or None when nothing was attempted.
    """
    if auto_sync_interval() <= 0 or not is_stale(conn):
        return None
    try:
        access_url = client.load_access_url()
    except client.KeychainError as exc:
        return {"error": client.sanitize(exc)}
    if not access_url or not claim_sync_lease(conn, AUTO_SYNC_RETRY_SECONDS):
        return None
    try:
        return sync(conn, access_url, _lease_held=True)
    except (client.AccessRevoked, client.PaymentRequired) as exc:
        # Won't fix itself: back off a day instead of retrying every few hours. `claim` resets this.
        next_try = int(time.time()) + DAY
        conn.execute("UPDATE meta SET value=? WHERE key='sync_lease'", (next_try - AUTO_SYNC_RETRY_SECONDS,))
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('sync_paused_until', ?)", (next_try,))
        conn.commit()
        return {"error": client.sanitize(exc)}
    except client.SimpleFINError as exc:
        return {"error": client.sanitize(exc)}


def paused_until(conn: sqlite3.Connection) -> int | None:
    """When auto-sync backed off after the Bridge refused access or asked for payment, until when."""
    row = conn.execute("SELECT value FROM meta WHERE key='sync_paused_until'").fetchone()
    now = time.time()
    if row and row[0] and now < row[0] <= now + 2 * DAY:
        return row[0]
    return None


def reset_lease(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('sync_lease', 0)")
    conn.execute("DELETE FROM meta WHERE key='sync_paused_until'")
    conn.commit()


def check_quota(conn: sqlite3.Connection, requests: int) -> None:
    used = db.requests_last_24h(conn)
    if used + requests > DAILY_BUDGET:
        raise QuotaExceeded(
            f"{used} SimpleFIN requests in the last 24h; this sync needs {requests} more and the "
            f"local budget is {DAILY_BUDGET}/day (the Bridge disables tokens that keep exceeding ~24/day). "
            "Try later, or pass --force."
        )


def start_background_sync(check_every: int = 600) -> threading.Thread | None:
    """Keep data fresh while a long-running process (the MCP server) is alive."""
    if auto_sync_interval() <= 0:
        return None

    def loop() -> None:
        while True:
            try:
                with db.session() as conn:
                    result = maybe_sync(conn)
                if result and "error" in result:
                    print(f"simplefin auto-sync failed: {result['error']}", file=sys.stderr)
            except Exception as exc:  # never let the thread die; retry on the next tick
                print(f"simplefin auto-sync error: {client.sanitize(exc)}", file=sys.stderr)
            time.sleep(check_every)

    thread = threading.Thread(target=loop, name="simplefin-auto-sync", daemon=True)
    thread.start()
    return thread


def plan_windows(conn: sqlite3.Connection, backfill_days: int | None) -> list[tuple[int, int]]:
    now = int(time.time())
    end = now + DAY
    if backfill_days is not None:
        if backfill_days < 1:
            raise client.SimpleFINError("--days must be at least 1")
        start = now - backfill_days * DAY
    elif (last := last_complete_sync(conn)) is not None:
        # Always re-read at least one full window: it costs the same single request as a short
        # one, and catches transactions that reach the Bridge days after their posted date
        # (late settlements, back-dated postings, a connection that quietly stopped refreshing).
        # Reach further back to the last sync with no account/connection errors, so gaps get
        # re-fetched, but never more than two windows on a routine sync.
        resume = min(last["finished_at"], now) - OVERLAP_DAYS * DAY
        start = max(min(resume, end - WINDOW_DAYS * DAY), end - 2 * WINDOW_DAYS * DAY)
    else:
        start = end - WINDOW_DAYS * DAY
    windows = []
    cursor = end
    while cursor > start:
        window_start = max(start, cursor - WINDOW_DAYS * DAY)
        windows.append((window_start, cursor))
        cursor = window_start
    return windows


def sync(
    conn: sqlite3.Connection,
    access_url: str,
    *,
    backfill_days: int | None = None,
    force: bool = False,
    _lease_held: bool = False,
) -> dict:
    windows = plan_windows(conn, backfill_days)
    if not force:
        check_quota(conn, len(windows))

    if not _lease_held:
        # Manual syncs always run, but they push back automatic ones in other processes.
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('sync_lease', ?)", (int(time.time()),))
    started = int(time.time())
    run_id = conn.execute(
        "INSERT INTO sync_runs (started_at, window_start, window_end) VALUES (?, ?, ?)",
        (started, windows[-1][0], windows[0][1]),
    ).lastrowid
    conn.commit()

    totals = {"new": 0, "updated": 0}
    errors: list[str] = []
    complete = True
    accounts: set[str] = set()
    # Which accounts and connections this run couldn't vouch for: the others' account lists are
    # still trustworthy, so one broken connection doesn't hide a removed account on another.
    problems: dict = {"accounts": set(), "connections": set(), "unscoped": False}
    try:
        for window_start, window_end in windows:
            request_id = db.begin_request(conn)
            try:
                data = client.fetch_accounts(access_url, start_date=window_start, end_date=window_end)
            except BaseException as exc:
                db.finish_request(conn, request_id, False, type(exc).__name__)
                raise
            db.finish_request(conn, request_id, True)
            bad_accounts, bad_connections, unscoped = db.problem_scopes(data)
            problems["accounts"] |= bad_accounts
            problems["connections"] |= bad_connections
            problems["unscoped"] = problems["unscoped"] or unscoped
            complete = complete and not (bad_accounts or bad_connections or unscoped)
            counts = db.store_account_set(conn, data, (window_start, window_end))
            totals["new"] += counts["new"]
            totals["updated"] += counts["updated"]
            accounts.update(a["id"] for a in data.get("accounts") or [] if isinstance(a, dict) and a.get("id"))
            for message in db.collect_errors(data) + counts["skipped"]:
                if message not in errors:
                    errors.append(message)
    except Exception as exc:
        conn.rollback()  # drop a half-stored window rather than committing it with the error row
        conn.execute(
            "UPDATE sync_runs SET finished_at=?, ok=0, errors=? WHERE id=?",
            (int(time.time()), json.dumps(errors + [client.sanitize(exc)]), run_id),
        )
        conn.commit()
        raise

    finished = int(time.time())
    conn.execute(
        """UPDATE sync_runs SET finished_at=?, ok=1, complete=?, accounts=?, transactions_new=?,
             transactions_updated=?, errors=?, problems=? WHERE id=?""",
        (
            finished, int(complete), len(accounts), totals["new"], totals["updated"], json.dumps(errors),
            json.dumps({k: sorted(v) if isinstance(v, set) else v for k, v in problems.items()}), run_id,
        ),
    )
    conn.execute("DELETE FROM meta WHERE key='sync_paused_until'")  # access works again
    conn.commit()
    return {
        "requests": len(windows),
        "window_start": windows[-1][0],
        "window_end": windows[0][1],
        "accounts": len(accounts),
        "transactions_new": totals["new"],
        "transactions_updated": totals["updated"],
        "complete": complete,
        "errors": errors,
    }


def status(conn: sqlite3.Connection) -> dict:
    last = last_successful_sync(conn)
    last_attempt = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    counts = conn.execute(
        "SELECT (SELECT COUNT(*) FROM accounts), (SELECT COUNT(*) FROM transactions)"
    ).fetchone()
    try:
        access_configured, access_error = client.load_access_url() is not None, None
    except client.KeychainError as exc:
        access_configured, access_error = None, client.sanitize(exc)
    return {
        "access_configured": access_configured,
        **({"access_error": access_error} if access_error else {}),
        "database": str(db.default_db_path()),
        "accounts": counts[0],
        "transactions": counts[1],
        "last_successful_sync": last["finished_at"] if last else None,
        "last_attempt": dict(last_attempt) if last_attempt else None,
        "requests_last_24h": db.requests_last_24h(conn),
        "auto_sync_hours": auto_sync_interval() / 3600,
        "daily_budget": DAILY_BUDGET,
        "bridge_errors": json.loads(last["errors"]) if last and last["errors"] else [],
    }
