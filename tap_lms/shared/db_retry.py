"""
shared/db_retry.py

Generic retry wrapper for transient Postgres errors on raw SQL, plus thin
helpers used throughout shared/.

TWO DISTINCT FAILURE MODES, now both handled here:

1. SERIALIZATION / DEADLOCK (sqlstate 40001 / 40P01) -- the connection
   itself is fine; the TRANSACTION was rolled back by Postgres because it
   conflicted with another one. Fix: back off briefly and retry the whole
   call. This was the only case this module handled before.

2. DEAD CONNECTION (psycopg2.InterfaceError and friends -- "cursor
   already closed", "connection already closed", "SSL connection has
   been closed unexpectedly", etc.) -- the underlying DB connection/
   socket itself is gone (idle-in-transaction timeout, a network blip, a
   DB failover, pgbouncer recycling the backend). No amount of sleeping
   fixes this: the connection has to be torn down and re-established
   before anything can run again. Previously ONLY
   feedback_handler/feedback_consumer.py had any recovery logic for this
   (its own private _is_dead_connection_error / _ensure_db_connection /
   _reconnect_db / _begin_with_retry), because that process is
   long-running and its connection visibly goes stale between messages.
   But the exact same symptom reaches ordinary web requests too (a
   gunicorn worker's connection can die mid-request the same way), and
   those paths had NO recovery at all -- they just raised, as seen in
   Error Log entries like:

       File "apps/tap_lms/tap_lms/shared/profile/sync.py", line 559, ...
       psycopg2.InterfaceError: cursor already closed

   This module is now the ONE place both failure modes are detected and
   handled, for every caller in shared/ and for any entrypoint that opts
   in via with_connection_guard (see below) -- not just the RabbitMQ
   consumer.

Retry tuning (attempts, backoff_ms) is configurable via Shared Settings
(db_retry_attempts, db_retry_backoff_ms -- see
shared/config/secrets_cache.py::get_db_retry_settings) rather than
hardcoded constants here. `with_retry`'s own `attempts`/`backoff_ms`
parameters default to `None`, meaning "use whatever Shared Settings is
currently configured with" -- resolved fresh on every call, not baked in
at import time. A caller can still pass an explicit `attempts=`/
`backoff_ms=` to override the configured value for that one call site.
"""

from __future__ import annotations

import time
import functools
from typing import Callable, Optional, TypeVar

import frappe

from tap_lms.shared.config.secrets_cache import get_db_retry_settings

T = TypeVar("T")

_RETRYABLE_SQLSTATES = {"40001", "40P01"}  # serialization_failure, deadlock_detected

# Substrings that reliably identify "the DB connection/cursor itself is
# dead" as opposed to an ordinary application-level error. This is the
# same list feedback_consumer.py used to keep privately -- centralized
# here now so every caller (web requests included) can detect and recover
# from this failure mode the same way, instead of only the consumer.
_DEAD_CONNECTION_MARKERS = (
    "cursor already closed",
    "connection already closed",
    "server closed the connection",
    "could not receive data from server",
    "could not send data to server",
    "ssl connection has been closed unexpectedly",
    "terminating connection",
    "connection not open",
    "interfaceerror",
)


def is_dead_connection_error(exc: Exception) -> bool:
    """True iff `exc` indicates the underlying DB connection/cursor itself
    is unusable (as opposed to a retryable-but-connection-healthy
    serialization failure, or an unrelated application error). Public
    (no leading underscore) so other modules -- e.g.
    feedback_handler/feedback_consumer.py -- can share this single
    definition instead of maintaining their own copy."""
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in text for marker in _DEAD_CONNECTION_MARKERS)


def _is_serialization_error(exc: Exception) -> bool:
    sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None) or getattr(exc, "pgcode", None)
    if sqlstate and str(sqlstate) in _RETRYABLE_SQLSTATES:
        return True
    text = str(exc).lower()
    return "deadlock" in text or "could not serialize access" in text


def _is_retryable(exc: Exception) -> bool:
    return _is_serialization_error(exc) or is_dead_connection_error(exc)


def reconnect_db() -> None:
    """Forces a fresh frappe.db connection. Tries frappe.connect() first
    (cheaper, keeps the rest of frappe.local intact -- e.g. site config
    already loaded); falls back to a full frappe.destroy() + frappe.init()
    + frappe.connect() cycle if that itself fails, since a connection bad
    enough to need this at all may not recover from a simple connect()
    retry.

    Raises on total failure (both paths exhausted) -- callers decide what
    to do when even this can't recover (with_retry lets the original
    exception propagate in that case; a request-level caller should treat
    that as a hard failure, not swallow it).
    """
    site = getattr(frappe.local, "site", None)

    try:
        if getattr(frappe.local, "db", None):
            try:
                frappe.local.db.close()
            except Exception:
                pass
        if site:
            frappe.connect(site=site)
        else:
            frappe.db.connect()
        frappe.db.sql("SELECT 1")
        frappe.logger().info("db_retry: DB connection re-established (connect()).")
        return
    except Exception:
        frappe.logger().warning(
            "db_retry: simple reconnect failed, falling back to full frappe re-init.",
            exc_info=True,
        )

    try:
        frappe.destroy()
    except Exception:
        pass

    if site:
        frappe.init(site=site)
    frappe.connect()
    frappe.db.sql("SELECT 1")
    frappe.logger().info("db_retry: DB connection re-established (full re-init).")


def ensure_db_connection() -> bool:
    """Cheap liveness probe (SELECT 1) against the current connection; if
    that raises anything, forces a reconnect via reconnect_db(). Intended
    to be called at the very top of a request/task, BEFORE anything else
    touches the database for it, so a connection left bad by whatever
    happened on the previous request/message can never surface as a
    confusing "cursor already closed" on this, unrelated one.

    Returns True if the connection was already fine (no action taken),
    False if a reconnect was performed. Never raises for the "probe
    failed" case itself -- only reconnect_db()'s own total-failure case
    propagates, since there is nothing a caller can usefully do with a
    connection that can't be restored."""
    try:
        frappe.db.sql("SELECT 1")
        return True
    except Exception:
        frappe.logger().warning(
            "db_retry: DB connection appears unusable (liveness probe failed) "
            "-- reconnecting before proceeding.",
            exc_info=True,
        )
        reconnect_db()
        return False


def with_retry(fn: Callable[[], T], attempts: Optional[int] = None, backoff_ms: Optional[int] = None) -> T:
    """Runs fn(), retrying up to `attempts` times total on either a
    retryable Postgres error (serialization failure / deadlock) or a dead
    connection.

    - Serialization/deadlock: the connection is fine, so this just backs
      off `backoff_ms` and retries -- unchanged from before.
    - Dead connection: backing off does nothing (the connection stays
      dead until something reconnects it), so this calls reconnect_db()
      BEFORE retrying. If the reconnect itself fails, that exception
      propagates immediately rather than retrying against a connection
      that's still broken.

    attempts/backoff_ms default to None, meaning "read the current value
    from Shared Settings (db_retry_attempts / db_retry_backoff_ms) on this
    call". Pass explicit values to override the configured default for a
    specific call site.
    """
    if attempts is None or backoff_ms is None:
        configured = get_db_retry_settings()
        if attempts is None:
            attempts = configured["attempts"]
        if backoff_ms is None:
            backoff_ms = configured["backoff_ms"]

    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - re-raised below
            last_exc = exc
            if not _is_retryable(exc) or attempt == attempts:
                raise

            if is_dead_connection_error(exc):
                frappe.logger().warning(
                    f"with_retry: attempt {attempt}/{attempts} hit a dead "
                    f"connection ({exc}); reconnecting before retrying."
                )
                reconnect_db()
            else:
                frappe.logger().warning(
                    f"with_retry: attempt {attempt}/{attempts} hit a retryable "
                    f"error ({exc}); backing off {backoff_ms}ms"
                )
                time.sleep(backoff_ms / 1000.0)
    raise last_exc  # type: ignore[misc]


def with_serialization_retry(fn: Callable[..., T]) -> Callable[..., T]:
    """Decorator form of with_retry, for functions that do a locked
    read-modify-write (enrollment.py, unit_rotation.py, lifecycle.py's
    submit_artwork). Uses the currently configured Shared Settings retry
    policy on every call -- not a fixed policy baked in at decorator
    application time. Now also recovers transparently from a dead
    connection, not just a serialization failure -- see with_retry's own
    docstring."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return with_retry(lambda: fn(*args, **kwargs))
    return wrapper


def with_connection_guard(fn: Callable[..., T]) -> Callable[..., T]:
    """Decorator for READ-MOSTLY entrypoints that are not already wrapped
    in with_serialization_retry (e.g. shared/profile/sync.py's
    get_sync_payload, get_last_submission_payload,
    get_profile_select_payload) -- these do real writes too
    (activation flips, deferred-completion promotion), but are called far
    more often as reads, and were the ones actually seen failing with
    "cursor already closed" with no recovery at all.

    Unlike with_serialization_retry, this does NOT blindly retry on a
    serialization failure (re-running a promotion/activation write twice
    is not obviously safe without auditing every call site first) -- it
    ONLY recovers from a dead connection:
      1. ensure_db_connection() runs first, so a connection already left
         bad by a previous request/message is caught before this call
         does any work at all (closing the main gap -- previously nothing
         on the web-request path ever did this proactive check).
      2. If fn() itself still raises a dead-connection error (the
         connection died in the gap between the probe and this call, or
         mid-call), this reconnects once and retries fn() exactly once
         more. A second dead-connection failure is allowed to propagate
         rather than looping forever.
      3. Any other exception (including a serialization failure) is
         re-raised immediately, unchanged -- this decorator only ever
         touches the dead-connection failure mode.
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        ensure_db_connection()
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            if not is_dead_connection_error(exc):
                raise
            frappe.logger().warning(
                f"with_connection_guard: {fn.__module__}.{fn.__qualname__} hit a "
                f"dead connection mid-call ({exc}); reconnecting and retrying once.",
                exc_info=True,
            )
            reconnect_db()
            return fn(*args, **kwargs)
    return wrapper


def run_sql_all(query: str, params: dict | tuple | None = None) -> list[dict]:
    return with_retry(lambda: frappe.db.sql(query, params or {}, as_dict=True))


def run_sql_one(query: str, params: dict | tuple | None = None) -> dict | None:
    rows = run_sql_all(query, params)
    return rows[0] if rows else None