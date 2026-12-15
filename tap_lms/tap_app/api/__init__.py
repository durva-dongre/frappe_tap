
"""
tap_lms/tap_app/api/__init__.py
Decorator applied to every TapApp-facing Worker route: requires an
authenticated Frappe session/API key, maps any SharedError onto the
{http_status, error_code, message} shape the Worker's frappe/client.ts
expects, and clears frappe.local.response on every branch so no prior
call's fields can leak into this call's result within the same process.

FIX (error_code collision): _error_code_for used to slugify the message
and truncate to 60 chars for any error with no explicit error_code — two
distinct messages identical only in their first 60 chars collapsed onto
the same code again, reintroducing the exact collision problem this
function exists to solve. Long messages now get a short hash of the FULL
message appended, so distinct long messages can never collide.

FIX (cursor already closed): every call through this wrapper now opens
with shared.db_retry.ensure_db_connection() -- a cheap SELECT 1 liveness
probe that forces a reconnect if the connection left over from a prior
request (or from gunicorn worker reuse) is dead. This is what closes the
same class of failure feedback_handler/feedback_consumer.py already
guards against for its own long-running process, but which previously had
NO equivalent on any web-request-facing route -- see Error Log entries
such as psycopg2.InterfaceError: cursor already closed raised from
shared/profile/sync.py::get_sync_payload with no recovery at all. Since
EVERY tap_app/api/*.py method goes through this one wrapper, this single
addition covers all of them, not just sync.py.

school_token_method (below tap_app_method, same module): the companion
decorator for the school-login flow's pre-session auth, where the caller
presents a school_token (shared.auth.school.tokens, default 30-day TTL)
as `Authorization: Bearer <token>` instead of an authenticated Frappe
session/API key. Kept in this same file rather than a separate module so
every tap_app-facing auth style lives in one place, with the same
error-mapping and DB-preflight behavior as tap_app_method. The wrapped
function receives `school` (the verified claim) as its first positional
argument, ahead of whatever args the Worker sent.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

import functools

import frappe

from tap_lms.shared.errors import SharedError
from tap_lms.shared.db_retry import ensure_db_connection

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_SLUG_MAX_LEN = 60

_GENERIC_DEFAULT_CODES = {"invalid_input", "not_found", "conflict", "forbidden", "unauthorized", "server_error"}


def _error_code_for(e: SharedError) -> str:
    """Returns e.code if a real, specific error_code was supplied by the
    raise site. Otherwise derives a stable slug from e.message. Messages
    that fit within _SLUG_MAX_LEN after slugifying are returned as-is;
    longer messages get a short hash of the FULL message appended, so two
    long messages identical only in their first 60 characters can never
    collapse onto the same code (the original bug this truncation caused)."""
    if e.code not in _GENERIC_DEFAULT_CODES:
        return e.code

    slug = _SLUG_RE.sub("_", e.message.strip().lower()).strip("_")
    if not slug:
        return e.code
    if len(slug) <= _SLUG_MAX_LEN:
        return slug

    digest = hashlib.sha1(e.message.encode("utf-8")).hexdigest()[:8]
    return f"{slug[:50]}_{digest}"


def _respond_shared_error(e: SharedError) -> None:
    frappe.local.response.pop("error_code", None)
    frappe.local.response.pop("message", None)
    frappe.local.response.http_status_code = e.http_status
    frappe.local.response["error_code"] = _error_code_for(e)
    frappe.local.response["message"] = e.message


def _respond_server_error(log_title: str) -> None:
    frappe.log_error(title=log_title, message=frappe.get_traceback())
    frappe.local.response.pop("error_code", None)
    frappe.local.response.pop("message", None)
    frappe.local.response.http_status_code = 500
    frappe.local.response["error_code"] = "server_error"
    frappe.local.response["message"] = "Internal server error"


def tap_app_method(fn):
    @frappe.whitelist(allow_guest=False)
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        # FIX: proactive liveness check before this request does ANY DB
        # work. If a prior request on this same worker process left the
        # connection dead (idle-in-transaction timeout, a network blip, a
        # DB failover), this reconnects BEFORE fn() runs, instead of
        # letting fn() discover the dead connection mid-call and raise a
        # confusing, unrecovered "cursor already closed".
        ensure_db_connection()

        try:
            result = fn(*args, **kwargs)
        except SharedError as e:
            _respond_shared_error(e)
            return None
        except Exception as exc:
            from tap_lms.shared.db_retry import is_dead_connection_error, reconnect_db

            # FIX: a dead connection that slipped past the pre-flight
            # probe (died in the gap between the probe and fn(), or
            # mid-call) gets exactly one reconnect-and-retry here, rather
            # than being reported as an opaque 500 with no recovery
            # attempted at all.
            if is_dead_connection_error(exc):
                frappe.logger().warning(
                    f"tap_app_method: {fn.__module__}.{fn.__qualname__} hit a "
                    f"dead connection ({exc}); reconnecting and retrying once.",
                    exc_info=True,
                )
                try:
                    reconnect_db()
                    result = fn(*args, **kwargs)
                except SharedError as e:
                    _respond_shared_error(e)
                    return None
                except Exception:
                    _respond_server_error("TapApp API unhandled error")
                    return None
            else:
                _respond_server_error("TapApp API unhandled error")
                return None

        frappe.local.response.pop("error_code", None)
        frappe.local.response.pop("message", None)
        frappe.local.response.http_status_code = 200
        return result

    return wrapper


def school_token_method(fn):
    """Companion to tap_app_method, for the school-login flow only (see
    module docstring). Auth is a school_token sent as
    `Authorization: Bearer <token>`, verified via
    shared.auth.school.tokens.verify_school_token, instead of an
    authenticated Frappe session/API key. Same DB-preflight,
    error-mapping, and dead-connection recovery behavior as
    tap_app_method above."""
    from tap_lms.shared.auth.school.tokens import verify_school_token

    @frappe.whitelist(allow_guest=True)
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        ensure_db_connection()

        auth_header = frappe.get_request_header("Authorization") or ""
        if not auth_header.startswith("Bearer "):
            frappe.local.response.pop("error_code", None)
            frappe.local.response.pop("message", None)
            frappe.local.response.http_status_code = 401
            frappe.local.response["error_code"] = "token_invalid"
            frappe.local.response["message"] = "school token missing"
            return None
        token = auth_header[len("Bearer "):].strip()

        try:
            claims = verify_school_token(token)
        except SharedError as e:
            _respond_shared_error(e)
            return None

        try:
            result = fn(claims["school"], *args, **kwargs)
        except SharedError as e:
            _respond_shared_error(e)
            return None
        except Exception as exc:
            from tap_lms.shared.db_retry import is_dead_connection_error, reconnect_db

            if is_dead_connection_error(exc):
                frappe.logger().warning(
                    f"school_token_method: {fn.__module__}.{fn.__qualname__} hit a "
                    f"dead connection ({exc}); reconnecting and retrying once.",
                    exc_info=True,
                )
                try:
                    reconnect_db()
                    result = fn(claims["school"], *args, **kwargs)
                except SharedError as e:
                    _respond_shared_error(e)
                    return None
                except Exception:
                    _respond_server_error("school_token_method unhandled error")
                    return None
            else:
                _respond_server_error("school_token_method unhandled error")
                return None

        frappe.local.response.pop("error_code", None)
        frappe.local.response.pop("message", None)
        frappe.local.response.http_status_code = 200
        return result

    return wrapper