# Copyright (c) 2026, Techt4dev and contributors
# For license information, please see license.txt

"""
tap_lms/shared/internal/magic_link.py

Part of tap_lms.shared.internal -- the folder for internal, non-doctype
whitelisted endpoints (ops/automation hooks called from Apps Script, a
reminder/notification job, or similar external/internal scripts), as
opposed to doctype controller logic or the TapApp Worker's own API surface
(tap_lms/tap_app/api/*.py).

This file is the one place that MINTS a magic link from outside the
TapApp Worker request path. It exposes two whitelisted endpoints:

  - mint_magic_link
        General-purpose magic-link minting for a given phone + dest_type
        (home/feedback/submit/later/gallery), with an optional dest_id.
        This is the exact function that used to live at
        tap_lms.tap_app.api.auth.mint_magic_link -- moved here verbatim
        (same behavior, same return shape) because it is an internal/
        operational surface (e.g. a WhatsApp-reminder job), never a route
        the TapApp Worker calls on a student's behalf, and tap_app/api/*
        is reserved for Worker-facing routes only. See that function's
        own docstring below for the full access-scope and secret-rotation
        notes, carried over unchanged.

        Also accepts an optional student_id, appended to the returned
        magic_link_url as an unsigned ?st_id=<student_id> query param --
        see _append_student_id_param below.

  - mint_magic_link_for_last_submission
        Given a phone number alone, resolves EVERY student (sibling) on
        that phone (shared.auth.roster.get_students_for_phone), and --
        for each one that actually has a submission -- mints that
        student their OWN magic link pointing at their own most recent
        submission. Returns a `links` list (one entry per sibling with a
        real submission) plus a top-level `mode` field
        ("single"/"siblings"/"none") so the calling WhatsApp/Glific flow
        can branch HSM templates: a single-student phone gets one plain
        link, a multi-sibling phone gets one named link per sibling
        (e.g. "Tap for Aarav's feedback" / "Tap for Priya's feedback"),
        so the right student can self-select by name instead of the
        system guessing which sibling a single link was "really" for.

        VALID/INVALID CLASSIFICATION (this revision): status
        classification now reads Submission.submission_validity (a
        plain Data field -- tap_lms/tap_lms/doctype/submission/
        submission.json -- with NO fixed Select options, so existing
        rows are free text and inconsistently cased in practice:
        "Valid", "valid", "Invalid", "invalid" all occur in the data).
        _classify_submission_status compares it case-insensitively
        (.strip().lower()) against "valid" / "invalid". This endpoint no
        longer looks at Submission.result_status or
        shared.submission.status.is_submission_complete AT ALL for this
        decision -- result_status is a separate, independent "overall
        feedback analysis result" signal (per its own field
        label/description) that used to double as the valid/invalid
        source here; submission_validity is now the sole signal for
        that distinction. See _classify_submission_status's own
        docstring for the full classification table, including what
        happens when submission_validity is blank or some other
        unexpected free-text value (falls through to "pending" rather
        than guessing).

        WHY st_id IS A QUERY PARAM, NOT PART OF THE SIGNED TOKEN: see
        _append_student_id_param's own docstring. In short, it is purely
        an unsigned routing/display hint layered on top of an otherwise
        completely unchanged, Worker-verified magic link token -- it
        carries no authority and the Worker's own verifyMagicLinkV2 (and
        this module's own create_magic_link_v2) are completely unaware
        of it and unaffected by it. A link minted with or without
        st_id -- and a link with or without a trailing query string at
        all -- is handled identically once it reaches
        shared.auth.magic_link.create_magic_link_v2 / the Worker's own
        verification: st_id, when present, is only ever read by
        whatever the student's own frontend does with the URL *before*
        it POSTs the bare token onward (and by a human glancing at the
        link, or a message-composition step that wants to show the
        right name next to the right button). This module's endpoints
        are therefore "robust to accept both" shapes of link by
        construction: a bare link and an st_id-bearing link differ only
        in an unsigned, purely additive query string that nothing on
        the verification path even looks at.

        MINTING HAS NO SIDE EFFECTS ON ENROLLMENT STATE: this function
        never flips any ProgramEnrollment.stage. It used to also flip
        the owning enrollment's stage from "feedback_tobe_viewed" to
        "feedback_viewed" as part of resolving the submission to link
        to (the same side effect
        shared.profile.sync._mark_feedback_viewed_if_pending performs
        on a real sync/last_submission read) -- that write has been
        REMOVED and must never be reintroduced here.

        Minting a notification link is a pure read-plus-token-mint: it
        tells an external system (a reminder job, WhatsApp) where to
        point the student, but the student has not actually seen their
        feedback yet just because a link was minted -- they may not even
        open it. Flipping "feedback_viewed" from here meant a reminder
        job calling this function could silently mark feedback as viewed,
        and -- via the deferred-completion mechanism in
        shared.profile.sync (_promote_deferred_units_to_completed) --
        contribute to completing a unit and advancing the student's
        course, purely as a side effect of a notification being
        dispatched, with the student never having opened the app.

        "Feedback viewed" (and the unit-completion/course-advance that is
        now gated on it, as of the corresponding change in
        shared.profile.sync) must be driven exclusively by the student
        actually syncing with the app after their feedback is ready --
        i.e. a real /progress/sync or /progress/last_submission call that
        resolves and delivers a last_submission block. This function
        mints links and reports status only; it never mutates
        ProgramEnrollment.stage, and therefore can never itself trigger
        unit completion or course advancement.

Auth: like student_handling.py, both endpoints here are plain
@frappe.whitelist() methods relying on standard Frappe API key/secret auth
(Authorization: token <key>:<secret>) -- NOT the tap_app_method decorator
(tap_lms.tap_app.api), which is reserved for TapApp Worker-facing routes
and requires a full authenticated Frappe session. Create a dedicated
Frappe User for whatever internal caller needs this (a reminder job, Apps
Script, etc.) and grant it read permission on Student/ProgramEnrollment/
Submission. Neither endpoint in this file performs any write to
ProgramEnrollment or Submission at all -- only plain Student/
ProgramEnrollment/Submission read permission is needed by either
endpoint.

Both endpoints accept and return plain JSON-serializable data only, and
never leak Shared Settings secrets or raw exceptions back to the caller --
a SharedError (NotFound/InvalidInput/etc, from shared/errors.py) is
caught and reported as a plain {"ok": False, "error": ...} dict rather
than an uncaught 500, consistent with student_handling.py's own
per-row error reporting style (though these two endpoints operate on a
single phone/call, not a batch of rows).
"""

from __future__ import annotations

import os
import sys
import urllib.parse

# Bootstrap identical to tap_lms/tap_app/api/__init__.py's own: this file
# lives at tap_lms/shared/internal/magic_link.py, so three dirname() calls
# from this file's own path reach tap_lms/ (the bench app root that
# directly contains the top-level "shared" package) -- the same directory
# tap_app/api/__init__.py inserts into sys.path for exactly the same
# reason.
#
# WHY THIS IS NEEDED HERE BUT NOT IN student_handling.py: Frappe's
# frappe.get_attr() dispatch for a whitelisted method imports the target
# module DIRECTLY (importlib.import_module("tap_lms.shared.internal.
# magic_link")) -- it never goes through tap_app/__init__.py or
# tap_app/api/__init__.py first, so neither of those modules' own
# sys.path insertions have necessarily already run by the time this
# file's own top-level imports execute. tap_lms/shared/internal/
# student_handling.py never hit this because it imports nothing from the
# "shared" package at all (only frappe + stdlib) -- this file does
# (shared.auth, shared.config, shared.enrollment, shared.errors,
# shared.submission), so it needs this same bootstrap tap_app/api/
# __init__.py already carries, applied here too, independently of
# whether anything under tap_app/ has been imported yet in this process.
_APP_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

import frappe

from shared.auth.magic_link import create_magic_link_v2
from shared.auth.roster import get_students_for_phone
from shared.config.secrets_cache import (
    get_magic_link_shared_secret,
    get_magic_link_ttl,
    get_magic_link_base_url,
)
from shared.enrollment.active_batch import get_active_program_enrollment_name
from shared.errors import InvalidInput, SharedError

_VALID_DEST_TYPES = ("home", "feedback", "submit", "later", "gallery")

# Submission.status values that mean "still being worked on" -- see
# tap_lms/tap_lms/doctype/submission/submission.json's own Select options.
_IN_PROGRESS_STATUSES = ("Pending", "Processing")


def _append_student_id_param(url: str, student_id: str | None) -> str:
    """Appends `st_id=<student_id>` to a minted magic_link_url, when a
    student_id is given. This is a PURE URL-string convenience, entirely
    separate from the signed V2 token itself
    (shared.auth.magic_link.create_magic_link_v2): the token's own wire
    format -- and therefore everything the Worker's verifyMagicLinkV2
    checks and trusts -- is completely unaffected. st_id never enters the
    HMAC-signed body, so it can never be used by the Worker (or anything
    else) as an authenticated claim about which student the link is
    for -- it is exactly as trustworthy as any other un-signed query
    string parameter a client could tack on by hand, i.e. a hint, not a
    credential. Whatever consumes the link (a frontend reading its own
    URL, a human reading a WhatsApp message) MUST independently verify
    student ownership the normal way (e.g. the existing
    roster.student_belongs_to_phone check) before trusting st_id for
    anything beyond "which sibling to visually pre-select or greet by
    name" -- never as an auth decision by itself.

    WHY THIS EXISTS: shared.auth.roster.get_students_for_phone means one
    phone can resolve to more than one Student (siblings). A bare
    phone-scoped link (https://.../<token>) says "log this phone in" but
    says nothing about which sibling a *specific* notification (e.g.
    "your feedback is ready") was actually about until the token is
    redeemed and a profile is picked. Appending ?st_id=<student_id> makes
    that link self-describing for any outside consumer that wants to
    show or route on it immediately -- e.g. a frontend deep-link handler
    that pre-selects the right sibling's profile instead of always
    showing the picker, or a WhatsApp HSM template offering one
    distinctly-named link per sibling (see
    mint_magic_link_for_last_submission's own docstring) -- without
    changing what redeeming the token itself does or verifies.

    Uses urllib.parse so this is correct regardless of whether base_url
    already ends in a path, a trailing slash, or (in the future) its own
    query string -- never hand-rolled string concatenation that could
    silently produce `...token?foo=bar?st_id=...` or similar.

    Returns url UNCHANGED if student_id is falsy (None or empty string)
    -- a caller that doesn't know/have a specific student_id gets exactly
    the same bare-link URL shape as before st_id existed at all, byte for
    byte. This is also exactly what "robust to accept both" means on the
    minting side: this one function is the single place that decides
    whether a link carries st_id or not, and either shape it produces is
    a completely ordinary, fully valid magic link URL to every downstream
    consumer.
    """
    if not student_id:
        return url
    parts = urllib.parse.urlsplit(url)
    query_pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query_pairs.append(("st_id", student_id))
    new_query = urllib.parse.urlencode(query_pairs)
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, new_query, parts.fragment)
    )


def _mint_link(phone: str, dest_type: str, dest_id: str | None, ttl_seconds: int | None,
                student_id: str | None = None) -> dict:
    """Shared minting core used by both endpoints below -- builds the
    V2 token (shared.auth.magic_link.create_magic_link_v2) and the full,
    shareable URL (Shared Settings.magic_link_base_url +
    token, with no separator inserted -- see
    get_magic_link_base_url's own docstring for why the stored base URL
    must already end in whatever the receiving endpoint expects).

    Accepts an optional student_id, used ONLY to append an unsigned
    ?st_id=<student_id> query parameter onto the returned magic_link_url
    via _append_student_id_param (see that function's own docstring for
    the full why/how). The bare `magic_link` token field returned below
    is completely unaffected -- it is still exactly the token
    create_magic_link_v2 produced, nothing appended, so anything that
    only ever consumed the bare token (rather than the convenience URL)
    keeps working identically. student_id plays no role whatsoever in
    token construction itself; create_magic_link_v2 is called exactly as
    before.

    Raises InvalidInput (mapped by each endpoint's own try/except, see
    below) if dest_type is invalid, if a required dest_id is missing, or
    if either Shared Settings.magic_link_shared_secret or
    Shared Settings.magic_link_base_url has never been configured --
    both of those raise loudly from their own accessors, with no silent
    default, exactly as before this move.
    """
    if dest_type not in _VALID_DEST_TYPES:
        raise InvalidInput("dest_type must be one of: " + ", ".join(_VALID_DEST_TYPES))
    if dest_type in ("feedback", "submit") and not dest_id:
        raise InvalidInput(f"dest_id is required for dest_type={dest_type}")

    ttl = ttl_seconds or get_magic_link_ttl(dest_type)

    # get_magic_link_shared_secret raises InvalidInput itself if Shared
    # Settings.magic_link_shared_secret has never been configured -- no
    # separate guard needed here.
    secret = get_magic_link_shared_secret()

    link = create_magic_link_v2(secret, phone, dest_type, dest_id, ttl)
    base_url = get_magic_link_base_url()
    magic_link_url = _append_student_id_param(f"{base_url}{link}", student_id)

    return {
        "magic_link": link,
        "magic_link_url": magic_link_url,
        "dest_type": dest_type,
        "dest_id": dest_id,
        "expires_in": ttl,
    }


@frappe.whitelist()
def mint_magic_link(phone: str, dest_type: str = "home", dest_id: str | None = None,
                     ttl_seconds: int | None = None, student_id: str | None = None):
    """Mints a V2 magic link (shared.auth.magic_link.create_magic_link_v2)
    for a given phone and dest_type, and returns it both as the bare token
    (`magic_link`, for any caller that only needs the token itself) and as
    a full, shareable URL (`magic_link_url`).

    Accepts an optional student_id. When given (e.g. this is known to be
    a link for one particular sibling on a shared phone), it is appended
    to magic_link_url as ?st_id=<student_id> -- see
    _append_student_id_param for exactly how/why. This is purely additive
    and optional: every existing caller that doesn't pass student_id gets
    the exact same magic_link_url shape as before. It changes nothing
    about the token itself or about verification -- the Worker's
    verifyMagicLinkV2 continues to see and check only the original V2
    wire format, with no awareness that st_id even exists.

    MOVED from tap_lms.tap_app.api.auth.mint_magic_link verbatim (same
    signature, same behavior, same return shape) -- this is an internal/
    operational surface (e.g. a WhatsApp-reminder job), not a route the
    TapApp Worker itself calls on a student's behalf, so it has no
    business under tap_app/api/*.py, which is reserved for Worker-facing
    routes guarded by tap_app_method's full-session auth. It now relies on
    plain Frappe API key/secret auth instead (see module docstring).

    This endpoint performs no writes to any doctype at all -- it only
    reads Shared Settings (via the accessors it calls) and mints a token.

    Standing considerations, carried over unchanged from the original:

    1. Access scope: this endpoint requires only an authenticated Frappe
       API key, with no additional role check of its own, so any key
       holder permitted to call it can mint a login link for any phone
       number. Whether that is acceptable depends entirely on who holds
       credentials for the dedicated internal User this is meant to run
       as (see module docstring) -- if broader restriction is needed, add
       a role check here or move this behind a narrower-scoped user.

    2. Secret agreement: the secret read here
       (get_magic_link_shared_secret(), from Shared Settings.
       magic_link_shared_secret) must be byte-identical to the Worker's
       own MAGIC_LINK_SECRET (set via `wrangler secret put`). Rotating one
       without the other makes every link minted here fail verification
       on the Worker side with UNAUTHORIZED, with nothing in Frappe's own
       logs to explain why -- an operational/runbook concern for secret
       rotation, external to this file.

    Per-dest_type default TTLs are Shared Settings fields
    (magic_link_ttl_home/feedback/gallery/submit/later), read via
    shared.config.secrets_cache.get_magic_link_ttl, so an operator can
    change e.g. the "feedback" link's lifetime from the Shared Settings
    doctype UI with no deploy. An explicit ttl_seconds argument from the
    caller always wins over the configured default.

    Returns: {"magic_link": ..., "magic_link_url": ..., "dest_type": ...,
    "dest_id": ..., "expires_in": ...} on success, or
    {"ok": False, "error_code": ..., "error": ...} if dest_type is
    invalid, dest_id is missing where required, or either secret/base-url
    Shared Settings field has never been configured.
    """
    try:
        return {"ok": True, **_mint_link(phone, dest_type, dest_id, ttl_seconds, student_id)}
    except SharedError as e:
        frappe.log_error(title="mint_magic_link failed", message=f"phone={phone} dest_type={dest_type} error={e}")
        return {"ok": False, "error_code": e.code, "error": e.message}


def _classify_submission_status(sub: dict | None) -> str:
    """Classifies a submission row dict (as returned by
    _find_last_submission_for_student's own query shape -- needs at least
    `status` and `submission_validity`) into one of:

      - "not_submitted": sub is None -- no submission exists at all for
        this student's active enrollment.
      - "pending": sub.status is "Pending" or "Processing" -- still being
        worked on (upload, grading, or review in flight) -- OR
        sub.status is "Completed" but submission_validity doesn't
        case-insensitively match either "valid" or "invalid" (blank,
        unset, or some other unexpected free-text value -- see below).
      - "valid": sub.status == "Completed" and sub.submission_validity,
        normalized via .strip().lower(), equals "valid".
      - "invalid": sub.status == "Completed" and sub.submission_validity
        normalized the same way equals "invalid" -- OR sub.status ==
        "Failed" outright, regardless of submission_validity's value.

    submission_validity (tap_lms/tap_lms/doctype/submission/
    submission.json) is a plain Data field with NO fixed Select
    options, so existing rows are free text and inconsistently cased in
    practice ("Valid", "valid", "Invalid", "invalid" all occur) -- this
    function normalizes with .strip().lower() before comparing, rather
    than an exact string match, specifically to tolerate that.

    This DELIBERATELY does not look at Submission.result_status or
    shared.submission.status.is_submission_complete at all for the
    valid/invalid decision -- submission_validity is the sole signal for
    that distinction here. result_status remains a real, independently
    populated field on Submission (an "overall feedback analysis result"
    signal, per its own label/description); it's just not what this
    function keys off of.

    Any other combination not covered above -- most notably
    submission_validity being blank/None or any string other than
    "valid"/"invalid" on a Completed row, which the field's lack of
    enforced Select options makes entirely possible -- falls through to
    "pending" rather than raising or guessing: a transient or unexpected
    state is safer reported as "still in progress" than misreported as
    either a false "valid" or a false "invalid".
    """
    if not sub:
        return "not_submitted"

    status = sub.get("status")

    if status in _IN_PROGRESS_STATUSES:
        return "pending"

    if status == "Failed":
        return "invalid"

    if status == "Completed":
        validity = str(sub.get("submission_validity") or "").strip().lower()
        if validity == "valid":
            return "valid"
        if validity == "invalid":
            return "invalid"
        return "pending"

    return "pending"


def _find_last_submission_for_student(student_id: str) -> tuple[str, dict | None]:
    """Resolves (student's active ProgramEnrollment, that enrollment's own
    most recently modified Submission row), reusing the exact same
    scoping shared.profile.sync._find_last_submission_row already uses
    for /progress/sync and /progress/last_submission: scoped to the
    student's currently ACTIVE enrollment only (never a stale submission
    left over from a dropped/superseded enrollment), ordered by
    `modified desc, created_at desc` so the most recently changed
    submission wins.

    Unlike sync.py's own version, this has no `last_updated_epoch` cutoff
    -- this endpoint always wants the single latest submission regardless
    of whether the caller has already seen it, since its whole purpose is
    to report "what is your last submission's status right now," not
    "has anything changed since you last checked."

    Selects submission_validity (not result_status) alongside status,
    since _classify_submission_status now keys the valid/invalid
    distinction off submission_validity -- see that function's own
    docstring for why.

    Returns (program_enrollment_name, submission_row_dict_or_None). A
    student with an active enrollment but no submissions at all returns
    (pe_name, None) -- NOT an error; that is exactly the "not_submitted"
    case _classify_submission_status handles.

    Raises SharedError (StudentNotFound, via get_active_program_enrollment_name)
    if this student has no active enrollment at all -- the caller
    (mint_magic_link_for_last_submission) treats that as "skip this
    sibling" rather than aborting the whole phone's resolution.

    PURELY A READ -- performs no write of any kind, and is never paired
    with one in this file (see module docstring: minting a link is read
    only).
    """
    pe_name = get_active_program_enrollment_name(student_id)

    rows = frappe.get_all(
        "Submission",
        filters={"program_enrollment": pe_name},
        fields=["name", "status", "submission_validity", "modified", "created_at",
                "assign_id", "assignment_id_link"],
        order_by="modified desc, created_at desc",
        limit_page_length=1,
    )
    return pe_name, (rows[0] if rows else None)


def _resolve_assignment_name(sub: dict) -> str | None:
    """Resolves the clean, human-readable assignment name for a submission
    -- e.g. "Introduction to animation world" -- with NO trailing "-62633"
    style numeric suffix and no string-trimming of any kind.

    This works because Assignment.autoname is
    "format:{assignment_name}-{###}" (tap_lms/tap_lms/doctype/assignment/
    assignment.json): the numeric suffix is ONLY ever part of the
    Assignment DOCUMENT NAME (the autogenerated primary key), never part
    of Assignment.assignment_name itself, which is a separate, plain Data
    field holding just the clean display name as entered. So this
    function never needs to strip or parse anything out of a string -- it
    reads assignment_name directly off the Assignment doc.

    Resolution order, matching
    tap_app/api/submission.py::_resolve_assignment_id_link's own
    fallback: prefer sub["assignment_id_link"] (a real Link to Assignment)
    and fall back to sub["assign_id"] (older/legacy WhatsApp-sourced rows
    where only assign_id was ever populated) only if the link is empty.
    Either way, the resolved value is treated as an Assignment document
    name and looked up via frappe.db.get_value.

    Returns None if sub has neither field populated, or if the resolved
    document name doesn't actually exist as an Assignment (a stale/
    deleted reference) -- never raises, since a missing assignment name is
    not fatal to reporting a submission's status.
    """
    assignment_name_field = sub.get("assignment_id_link") or sub.get("assign_id")
    if not assignment_name_field:
        return None
    return frappe.db.get_value("Assignment", assignment_name_field, "assignment_name")


@frappe.whitelist()
def mint_magic_link_for_last_submission(phone: str, dest_type: str = "feedback",
                                         ttl_seconds: int | None = None):
    """Given a phone number alone, resolves EVERY student (sibling) on
    that phone, and -- for each one that actually has a submission --
    mints that student their OWN magic link pointing at their own most
    recent submission.

    THIS FUNCTION NEVER MUTATES ProgramEnrollment OR Submission: it
    performs no write of any kind (see module docstring,
    "MINTING HAS NO SIDE EFFECTS ON ENROLLMENT STATE"). Minting a
    notification link must be indistinguishable, from every enrollment's
    point of view, from simply reading its current state -- a student may
    never open any of these links, so nothing about anyone's progress can
    be allowed to change just because a reminder was dispatched. The
    exclusive trigger for "feedback_viewed" (and the unit-completion/
    course-advance gated on it) remains a real /progress/sync or
    /progress/last_submission call -- see
    shared.profile.sync._deliver_feedback_and_promote.

    PER-SIBLING RESOLUTION: shared.auth.roster.get_students_for_phone can
    return more than one Student for a shared household phone -- each row
    already carries both `name` (the ST######## id) and `name1` (the
    student's display name), with no extra query needed for either. For
    EVERY student on the phone, this function independently:
      - Resolves that student's own (ProgramEnrollment, Submission) pair
        (_find_last_submission_for_student), skipping a student with no
        active enrollment at all entirely (same StudentNotFound-tolerant
        behavior tap_app/api/auth.py::redeem_magic_link already uses for
        its own per-sibling roster build) -- that sibling contributes
        nothing to `links` and is not counted as "not_submitted" either,
        since they are not meaningfully part of this program run at all.
      - Classifies that submission's status
        (_classify_submission_status): "valid" / "invalid" / "pending" /
        "not_submitted" -- see that function's own docstring for the
        submission_validity-based rule this now uses.
      - If and only if a real submission exists (status is NOT
        "not_submitted"), mints THAT sibling their own magic link, with
        dest_id set to their submission's own name and the URL carrying
        ?st_id=<their student_id> (_append_student_id_param via
        _mint_link). A sibling with status "not_submitted" (no
        submission yet at all) gets NO link minted and NO entry in
        `links` -- there is nothing submission-specific to point them at,
        and this endpoint does not substitute a generic "home" link on a
        sibling's behalf; the caller decides what to do with a sibling
        who isn't in `links` at all (e.g. simply omit that name from the
        HSM template's set of buttons).

    STATUS VALUES: see _classify_submission_status's own docstring --
    one of "valid", "invalid", "pending", "not_submitted". Each entry in
    `links` always has a status other than "not_submitted", by
    construction (see above).

    MODE: a single top-level `mode` field, computed from how many
    students exist on the phone AT ALL (regardless of submission status):
      - "single"   -- exactly one Student row for this phone.
      - "siblings" -- more than one Student row for this phone.
      - "none"     -- special case: this was a single-student phone, but
                      that student has no submission yet, so `links` is
                      empty. This lets the caller distinguish "nobody has
                      anything to show yet" (send no reminder at all, or
                      a different, non-feedback template) from
                      "single"/"siblings" (there is at least one real
                      link to send). A multi-sibling phone where nobody
                      has submitted yet keeps mode="siblings" with
                      links=[] -- see worked examples below.

    MAGIC LINKS: each minted with dest_type as given (default "feedback")
    and dest_id set to that sibling's own resolved submission name, so
    each link, once redeemed by the Worker, resolves directly to that
    specific submission's feedback view. There is no phone-wide "home"
    fallback link minted by this function -- a phone with no links to
    send gets `links: []` and nothing else.

    Returns on success:
        {
            "ok": True,
            "mode": "single" | "siblings" | "none",
            "links": [
                {
                    "student_id": "ST00000123",
                    "student_name": "<Student.name1, e.g. 'Aarav Shah'>",
                    "status": "valid" | "invalid" | "pending",
                    "submission_name": "<Assignment.assignment_name>" or
                        null (null only if the submission has no
                        resolvable assignment reference -- see
                        _resolve_assignment_name). This is the clean,
                        human-readable assignment display name -- it
                        never carries a trailing "-<number>" suffix,
                        since that suffix only ever lives in the
                        Assignment document's own autoname, never in its
                        assignment_name field.
                    "magic_link": "...",
                    "magic_link_url": "...?st_id=ST00000123" -- always
                        carries this sibling's own st_id, since
                        student_id is always known for every entry in
                        this list (see _append_student_id_param).
                    "dest_type": "feedback" (or whatever dest_type was
                        passed in),
                    "dest_id": "<tabSubmission.name for THIS sibling's
                        own submission -- NOT the same as
                        submission_name above>",
                    "expires_in": <seconds>,
                },
                ... one entry per sibling with a real submission ...
            ],
        }
    or {"ok": False, "error_code": ..., "error": ...} if no student at
    all exists for this phone, or if minting fails for any sibling (e.g.
    unconfigured magic_link_shared_secret / magic_link_base_url -- this
    is a Shared Settings-level misconfiguration affecting every sibling
    identically, so the first failure aborts the whole call rather than
    returning a partial `links` list).

    WORKED EXAMPLES:
      - One student, submission graded:        mode="single",   links has 1 entry.
      - One student, nothing submitted yet:     mode="none",     links=[].
      - Two siblings, both have submissions:    mode="siblings", links has 2 entries.
      - Two siblings, only one has submitted:   mode="siblings", links has 1 entry
                                                 (the other sibling is simply absent
                                                 from `links`, not represented by any
                                                 placeholder).
      - Two siblings, neither has submitted:    mode="siblings", links=[].
    """
    try:
        students = get_students_for_phone(phone)
        if not students:
            raise InvalidInput("no student found for this phone", error_code="no_student_for_phone")

        mode = "single" if len(students) == 1 else "siblings"
        links: list[dict] = []

        for s in students:
            student_id = s["name"]
            student_name = s.get("name1")

            try:
                _pe_name, submission = _find_last_submission_for_student(student_id)
            except SharedError:
                # No active enrollment at all for this sibling -- same
                # tolerance tap_app/api/auth.py::redeem_magic_link already
                # applies per-sibling; one sibling's missing enrollment
                # must never abort resolution for the others, and this
                # sibling simply contributes no entry to `links`.
                continue

            status = _classify_submission_status(submission)
            if status == "not_submitted":
                # Nothing submission-specific to point this sibling at --
                # no link minted, no entry added. This endpoint does not
                # substitute a generic "home" link on a sibling's behalf.
                continue

            link_result = _mint_link(phone, dest_type, submission["name"], ttl_seconds, student_id)

            links.append({
                "student_id": student_id,
                "student_name": student_name,
                "status": status,
                "submission_name": _resolve_assignment_name(submission),
                **link_result,
            })

        if not links and mode == "single":
            # Only a true single-student phone with nothing submitted
            # downgrades to "none" -- a multi-sibling phone where nobody
            # has submitted yet keeps mode="siblings" with links=[], so
            # the caller can still tell this was ever a multi-sibling
            # phone (e.g. for its own logging/branching) even though
            # there is nothing to send today.
            mode = "none"

        return {"ok": True, "mode": mode, "links": links}
    except SharedError as e:
        frappe.log_error(
            title="mint_magic_link_for_last_submission failed",
            message=f"phone={phone} dest_type={dest_type} error={e}",
        )
        return {"ok": False, "error_code": e.code, "error": e.message}