"""
tap_lms/shared/internal/magic_link.py

(... module docstring unchanged from prior revision; see git history for
the full original text describing mint_magic_link and
mint_magic_link_for_last_submission's access scope, secret rotation,
st_id semantics, and the enrollment-side-effect-free guarantee.)

THIS REVISION -- FLAT, HARDCODED TOP-LEVEL FIELD NAMES, NO NESTING AT ALL
(mint_magic_link_for_last_submission only)
-----------------------------------------------------------------------
Two earlier attempts at making this function's per-sibling data
reachable from a Glific HSM template both failed against Glific's actual
templating engine:

  1. A plain JSON array (`"links": [ {...}, {...} ]`) -- Glific's
     @results.<webhook>.message.<path> syntax has no array-index
     operator, so "links.0.status" never resolved against this shape.
  2. A JSON object keyed by stringified index ("links": {"0": {...},
     "1": {...}})`` -- still didn't resolve; Glific's path walker
     apparently doesn't treat a numeric-string key ("0") as an ordinary
     object key the way "status" or "first_name" is.

FIX (this revision): no nesting of any kind for per-sibling data. Every
field a template needs is now its own flat, hardcoded, top-level key in
the response -- "link1_first_name", "link1_status",
"link1_submission_name", "link1_magic_link_url" for the first sibling,
"link2_*" for the second, "link3_*" for the third. A template variable
like "@results.feedback_check_api.message.link1_status" is an ordinary,
single-level object-key lookup -- exactly the same shape as the
already-working "@results.feedback_check_api.message.sibling_count" --
so this is the one shape guaranteed to resolve the same way.

`links` (the array), `mode`, `sibling_count`, and `first_names_joined`
are all still returned, completely UNCHANGED, for any other/future
caller -- this revision only ADDS the flat link1_*/link2_*/link3_* keys
alongside them via _flat_link_fields. If a sibling slot doesn't exist
(sibling_count < that slot), that slot's keys are simply ABSENT from the
response -- never present with blank/empty-string values -- so a
template that only ever gets used for the matching sibling_count branch
never sees a half-filled slot.

LATEST REVISION -- FLAT "magic_link" (BARE CODE) ADDED ALONGSIDE
"magic_link_url"
-----------------------------------------------------------------------
_flat_link_fields previously promoted "magic_link_url" (the full,
shareable URL -- base_url + token + ?st_id=...) to each sibling's flat
top-level keys, but never "magic_link" (the bare V2 token/code itself,
with no base_url or st_id baked in). Both fields have always existed on
every entry inside `links` (see _mint_link's return shape below); this
revision only changes which of those fields _flat_link_fields also
copies up to the top level.

Now BOTH are flattened per sibling:

    link<n>_magic_link       <- the bare code/token (NEW)
    link<n>_magic_link_url   <- the full URL (unchanged, still there)

Nothing is removed. Any existing Glific template already pointed at
"@results.feedback_check_api.message.link1_magic_link_url" (etc.) keeps
working exactly as before. A template that instead wants just the bare
code -- e.g. to build its own URL, or to pass as a short button payload
-- can now point at "@results.feedback_check_api.message.link1_magic_link"
(etc.) instead.

STATUS DISPLAY LABELS (this revision -- see "STATUS DISPLAY TEXT" below)
-----------------------------------------------------------------------
Earlier revisions rendered "status" as the plain classification word
plus a trailing emoji (e.g. "invalid ⚠️"), deliberately keeping the
plain word first and unchanged so an existing WhatsApp/Glific flow
switch keyed on "has any word: valid / invalid / pending" would keep
matching exactly as before.

THIS revision replaces that with wholly different, friendlier display
text instead of appending to the plain word:

    valid   -> "Pass 🎉"
    invalid -> "Reshare work 💪"
    pending -> unchanged, still "pending ⏳" (no replacement text was
               given for this one, so it keeps the previous
               word-plus-emoji form)

IMPORTANT / BREAKING CHANGE: "Pass 🎉" and "Reshare work 💪" do NOT
contain the literal words "valid" or "invalid" anywhere in them. Any
downstream Glific flow node that switches on the `status` field
containing the word "valid" or "invalid" will STOP matching once this
ships, for exactly those two classifications, and will need to be
repointed at the new literal strings ("Pass 🎉" / "Reshare work 💪") or,
better, at a separate unrendered classification field if one is ever
added. Nothing else in this module (routing, `mode`, `sibling_count`,
minting, `links` contents other than this one field) is affected.
"""

from __future__ import annotations

import os
import sys
import urllib.parse

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

import frappe

from tap_lms.shared.auth.magic_link import create_magic_link_v2
from tap_lms.shared.auth.roster import get_students_for_phone
from tap_lms.shared.config.secrets_cache import (
    get_magic_link_shared_secret,
    get_magic_link_ttl,
    get_magic_link_base_url,
)
from tap_lms.shared.enrollment.active_batch import get_active_program_enrollment_name
from tap_lms.shared.errors import InvalidInput, SharedError

_VALID_DEST_TYPES = ("home", "feedback", "submit", "later", "gallery")

_IN_PROGRESS_STATUSES = ("Pending", "Processing")

# Shown in place of a blank/unresolved submission display name -- see
# module docstring, "SUBMISSION_NAME FALLBACK".
_FALLBACK_SUBMISSION_NAME = "your assignment"

# Shown in place of a greeting name for mint_magic_link's invite_name
# field, when the phone resolves to no Student at all, or every
# resolved Student's name1 is blank -- see mint_magic_link's own
# docstring, "INVITE_NAME (this revision)".
_FALLBACK_INVITE_NAME = "champ"

# STATUS -> DISPLAY TEXT: mint_magic_link_for_last_submission's
# "status" field is rendered as this display text INSTEAD OF the plain
# classification word -- see module docstring, "STATUS DISPLAY LABELS
# (this revision)". HSM templates have no conditional logic of their
# own, so this mapping has to happen here, on the backend, rather than
# in the WhatsApp/Glific flow.
#
# NOTE: unlike the prior revision's _STATUS_EMOJI (word + trailing
# emoji, plain word preserved), "valid" and "invalid" here are fully
# REPLACED by new text that does not contain the original word at all.
# "pending" keeps its previous word-plus-emoji form since no replacement
# text was specified for it.
_STATUS_DISPLAY = {
    "valid": "Pass 🎉",
    "invalid": "Reshare work 💪",
    "pending": "pending ⏳",
}




def _status_with_emoji(status: str) -> str:
    """Returns the display text for `status` (see _STATUS_DISPLAY):
    "Pass 🎉" for "valid", "Reshare work 💪" for "invalid", and
    "pending ⏳" for "pending". Falls back to the plain status string
    alone, unchanged, for any value not in _STATUS_DISPLAY (there is
    currently no such value reachable from _classify_submission_status
    for an entry that makes it into `links` -- "not_submitted" never
    reaches this point -- but this still never raises for a future/
    unexpected value, rather than crashing an otherwise-successful
    mint).

    NOTE: for "valid"/"invalid" this is a full replacement, not an
    append -- the returned text no longer contains the original plain
    word. See module docstring, "STATUS DISPLAY LABELS (this
    revision)", for why this is a breaking change for any flow switch
    keyed on those words, and keep the function name (unchanged, for
    minimal diff against prior revisions) from being misread as still
    doing a word-plus-emoji append.
    """
    display = _STATUS_DISPLAY.get(status)
    return display if display else status


def _append_student_id_param(url: str, student_id: str | None) -> str:
    """Appends `st_id=<student_id>` to a minted magic_link_url, when a
    student_id is given. Purely a URL convenience, never part of the
    signed V2 token."""
    if not student_id:
        return url
    parts = urllib.parse.urlsplit(url)
    query_pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query_pairs.append(("st_id", student_id))
    new_query = urllib.parse.urlencode(query_pairs)
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, new_query, parts.fragment)
    )


def _first_name_from_full_name(full_name: str | None) -> str:
    """Extracts just the first whitespace-separated word of a Student's
    full display name (Student.name1 -- there is no separate first-name
    field on the doctype, so this is purely a string split, done at read
    time, never written back).

    "Aarav Shah" -> "Aarav". A single-word name ("Aarav") returns itself
    unchanged. Leading/trailing whitespace is stripped first. Returns ""
    for None, empty, or whitespace-only input -- never raises, and never
    returns None, so callers can always safely use the result directly
    in a joined string without a None-check.
    """
    if not full_name:
        return ""
    stripped = full_name.strip()
    if not stripped:
        return ""
    return stripped.split()[0]


def _join_first_names(first_names: list[str]) -> str:
    """Joins a list of first names into the natural "A, B & C" form used
    for an HSM message body listing every sibling who has a link to
    tap:

      []          -> ""
      ["Aarav"]   -> "Aarav"
      ["Aarav", "Priya"] -> "Aarav & Priya"
      ["Aarav", "Priya", "Rohan"] -> "Aarav, Priya & Rohan"

    Empty-string entries (from _first_name_from_full_name on a blank
    name) are dropped before joining, so a sibling with no resolvable
    name never leaves a stray ", ," or a lone "&" in the output.

    DEDUPLICATION (this revision): names are also de-duplicated,
    case-insensitively, before joining -- ["Om", "Om"] -> "Om", not
    "Om & Om". Order is preserved (first occurrence wins) and the
    first-seen casing is what's kept. This guards against exactly one
    real student ending up greeted as if they were two siblings merely
    because get_students_for_phone returned more than one Student row
    sharing the same phone and the same first name (e.g. a duplicate
    roster row, or two Student docs for the same child) -- a data-layer
    issue this function can't fix, but shouldn't surface as a
    doubled-up "A & A" greeting either.
    """
    names = [n for n in first_names if n]
    if not names:
        return ""
    deduped: list[str] = []
    seen: set[str] = set()
    for n in names:
        key = n.casefold()
        if key not in seen:
            seen.add(key)
            deduped.append(n)
    names = deduped
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " & " + names[-1]


# How many siblings' worth of flat link<n>_* keys to emit. The flow's
# own templates currently go up to 3 siblings
# (tapapp_test_feedback_3_siblings_v1_en); raise this (and add a
# matching template/node in the flow) if a 4th is ever needed.
_MAX_FLAT_LINKS = 3

# Exactly the per-sibling fields a Glific template actually references.
#
# "magic_link" (the bare code/token) sits alongside "magic_link_url"
# (the full shareable URL) -- see module docstring, "LATEST REVISION --
# FLAT 'magic_link' (BARE CODE) ADDED ALONGSIDE 'magic_link_url'". Both
# are already present on every entry inside `links` via _mint_link;
# this tuple just controls which of those fields also get promoted to
# flat, top-level link<n>_* keys.
_FLAT_LINK_FIELDS = (
    "first_name",
    "status",
    "submission_name",
    "magic_link",
    "magic_link_url",
    "dest_id",
)


def _flat_link_fields(links: list[dict]) -> dict:
    """Returns flat, hardcoded, 1-based top-level keys --
    link1_first_name, link1_status, link1_submission_name,
    link1_magic_link, link1_magic_link_url, link1_dest_id, then link2_*,
    link3_* -- for the first _MAX_FLAT_LINKS (3) entries of `links`. No
    nesting of any kind: every key sits directly at the top level of the
    returned dict, which this function's caller then merges straight
    into the overall response alongside "ok"/"mode"/"sibling_count"/etc.

    This exists because neither a plain JSON array nor a JSON object
    keyed by stringified index resolves through Glific's own
    @results.<webhook>.message.<path> templating syntax -- see this
    module's own top-of-file docstring, "FLAT, HARDCODED TOP-LEVEL FIELD
    NAMES, NO NESTING AT ALL", for the full history of what was tried
    and why only this flat shape is reliable.

    "magic_link" (bare code) and "magic_link_url" (full URL) are both
    flattened -- a template can reference whichever one it needs; see
    module docstring, "LATEST REVISION".

    If `links` has fewer than 3 entries, the higher-numbered keys
    (link2_*/link3_*, or just link3_*) are entirely ABSENT from the
    returned dict -- never present with blank/empty-string placeholder
    values. The flow's own sibling_count-based routing picks the
    matching single-/two-/three-sibling template before any reference to
    a nonexistent, higher-numbered key would be evaluated.

    Never raises: a missing field on an entry is read via .get and
    simply becomes None rather than a KeyError (shouldn't happen, given
    how `links` is built, but this stays defensive).
    """
    flat: dict = {}
    for i, entry in enumerate(links[:_MAX_FLAT_LINKS], start=1):
        for field in _FLAT_LINK_FIELDS:
            flat[f"link{i}_{field}"] = entry.get(field)
    return flat


def _mint_link(phone: str, dest_type: str, dest_id: str | None, ttl_seconds: int | None,
                student_id: str | None = None) -> dict:
    """Shared minting core used by both endpoints -- builds the V2 token
    and the full, shareable URL, with an optional ?st_id=<student_id>
    appended onto magic_link_url only."""
    if dest_type not in _VALID_DEST_TYPES:
        raise InvalidInput("dest_type must be one of: " + ", ".join(_VALID_DEST_TYPES))
    if dest_type in ("feedback", "submit") and not dest_id:
        raise InvalidInput(f"dest_id is required for dest_type={dest_type}")

    ttl = ttl_seconds or get_magic_link_ttl(dest_type)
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


def _resolve_invite_name(phone: str) -> str:
    """Computes a greeting name for an INVITE message (e.g. the "Hi
    {{1}}" HSM template), for mint_magic_link only -- NEVER mints a
    student-specific link, and plays no role in the single, phone-scoped
    magic_link/magic_link_url this function already returns, which stay
    completely unaffected by this.

    Resolves every Student on this phone (shared.auth.roster.
    get_students_for_phone -- same roster lookup
    mint_magic_link_for_last_submission already uses), extracts each
    one's first name (_first_name_from_full_name, off Student.name1 --
    there is no separate first-name field), and joins them the same
    "A, B & C" way an invite naturally reads for a shared household
    phone (_join_first_names) -- one student: just their first name;
    siblings: "Om & Omika", "Om, Omika & Rohan", etc.

    Falls back to _FALLBACK_INVITE_NAME ("champ") whenever this phone
    resolves to no Student at all, or every resolved Student's name1 is
    blank -- an invite should never greet someone with a blank "Hi ,".

    This is a pure, read-only lookup (get_students_for_phone only) --
    it mints nothing, creates nothing, and never raises; any lookup
    failure simply falls through to the champ fallback rather than
    aborting the invite link mint itself.
    """
    try:
        students = get_students_for_phone(phone)
    except SharedError:
        students = []

    first_names = [_first_name_from_full_name(s.get("name1")) for s in (students or [])]
    joined = _join_first_names(first_names)
    return joined or _FALLBACK_INVITE_NAME


@frappe.whitelist()
def mint_magic_link(phone: str, dest_type: str = "home", dest_id: str | None = None,
                     ttl_seconds: int | None = None, student_id: str | None = None):
    """(Core minting behavior -- token, magic_link, magic_link_url,
    dest_type/dest_id/expires_in -- UNCHANGED. See prior revisions for
    access-scope and secret-rotation notes.)

    INVITE_NAME: the response also carries "invite_name" -- a single,
    additive, read-only field meant for an invite-style HSM template's
    "Hi {{1}}" slot (e.g. "Hi Om 🥰 Guess what? You're invited..."). It is
    computed by _resolve_invite_name: the joined first name(s) of every
    Student on this phone ("Om" for a single student, "Om & Omika" for
    siblings), falling back to the literal "champ" whenever no name can
    be resolved at all.

    invite_name is deliberately NOT student-specific and mints NOTHING
    extra: this function still returns exactly ONE magic_link/
    magic_link_url for the phone as a whole (unchanged), never one per
    sibling -- invite_name only changes what greeting name a template
    puts next to that one shared link. A caller that doesn't care about
    this (any existing caller of mint_magic_link) can simply ignore the
    new key; every other returned field is unaffected.
    """
    try:
        result = {"ok": True, **_mint_link(phone, dest_type, dest_id, ttl_seconds, student_id)}
        result["invite_name"] = _resolve_invite_name(phone)
        return result
    except SharedError as e:
        frappe.log_error(title="mint_magic_link failed", message=f"phone={phone} dest_type={dest_type} error={e}")
        return {"ok": False, "error_code": e.code, "error": e.message}


@frappe.whitelist()
def mint_magic_link_with_names(phone: str, dest_type: str = "home", dest_id: str | None = None,
                                ttl_seconds: int | None = None):
    """Mints ONE bare magic link for `phone` (via _mint_link -- same
    single-link behavior as mint_magic_link, no per-sibling branching, no
    dest_id requirement beyond what _mint_link already enforces for
    dest_type), and additionally resolves every sibling Student on that
    phone (shared.auth.roster.get_students_for_phone) purely to build a
    greeting name for the message -- WITHOUT requiring any of them to
    have a submission.

    This is the right endpoint for an INVITE-style HSM template (e.g.
    "Hi {{1}}, you're invited to join the TAP App!") where there is only
    ONE shared link to send (not one per sibling, unlike
    mint_magic_link_for_last_submission), and the greeting name must
    still work even for a phone with zero submissions, zero enrollment,
    or even zero Student rows at all -- none of which should block
    sending an invite.

    NAME FIELDS (built the same way as
    mint_magic_link_for_last_submission's own first_name /
    first_names_joined, via the same _first_name_from_full_name /
    _join_first_names helpers, but over EVERY Student on the phone, not
    only those with a resolvable submission):

      - "first_names_joined": "Om & Omika" for two siblings, "Om" for
        one, "" if get_students_for_phone returns no rows at all for
        this phone (an invite to a phone with no Student record yet --
        the caller's own HSM/flow logic decides what greeting to fall
        back to in that case, e.g. a generic "there").
      - "sibling_count": count of Student rows actually found on this
        phone (0 if none) -- NOT gated on submissions at all, unlike the
        same-named field on mint_magic_link_for_last_submission.

    Returns on success:
        {
            "ok": True,
            "sibling_count": <int>,
            "first_names_joined": "<e.g. 'Om & Omika', or '' if no student found>",
            "magic_link": "...",
            "magic_link_url": "...",
            "dest_type": "...",
            "dest_id": ...,
            "expires_in": <seconds>,
        }
    or {"ok": False, "error_code": ..., "error": ...} if minting itself
    fails (bad dest_type, missing dest_id where required, or an
    unconfigured Shared Settings secret/base-url) -- a phone with no
    Student rows at all is NOT treated as an error here, unlike
    mint_magic_link_for_last_submission's own "no_student_for_phone"
    case, since an invite must still be sendable to a brand-new phone.
    """
    try:
        link_result = _mint_link(phone, dest_type, dest_id, ttl_seconds)

        students = get_students_for_phone(phone) or []
        first_names = [_first_name_from_full_name(s.get("name1")) for s in students]

        return {
            "ok": True,
            "sibling_count": len(students),
            "first_names_joined": _join_first_names(first_names),
            **link_result,
        }
    except SharedError as e:
        frappe.log_error(
            title="mint_magic_link_with_names failed",
            message=f"phone={phone} dest_type={dest_type} error={e}",
        )
        return {"ok": False, "error_code": e.code, "error": e.message}


def _classify_submission_status(sub: dict | None) -> str:
    """(unchanged -- see prior revision's own docstring for the full
    submission_validity-based classification table.)"""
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
    """(unchanged.) Resolves (student's active ProgramEnrollment, that
    enrollment's own most recently modified Submission row)."""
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
    """(unchanged -- same resolution order, same None-returning contract
    for any other caller.) Resolves the clean, human-readable assignment
    name for a submission, preferring assignment_id_link and falling
    back to assign_id. Returns None if neither field is populated, or if
    the resolved document name doesn't actually exist as an Assignment.

    NOTE: this function's own contract is deliberately left
    None-returning, unchanged -- the non-blank fallback (see
    "SUBMISSION_NAME FALLBACK" in a prior revision's module docstring) is
    applied one layer up, by _resolve_assignment_name_or_fallback, so
    this function stays a pure "resolve or tell me you couldn't"
    primitive for any other caller that wants to handle a missing name
    differently.
    """
    assignment_name_field = sub.get("assignment_id_link") or sub.get("assign_id")
    if not assignment_name_field:
        return None
    return frappe.db.get_value("Assignment", assignment_name_field, "assignment_name")


def _resolve_assignment_name_or_fallback(sub: dict) -> str:
    """Same resolution as _resolve_assignment_name, but NEVER returns a
    blank/None value -- falls back to _FALLBACK_SUBMISSION_NAME
    ("your assignment") whenever _resolve_assignment_name can't resolve a
    real name (missing assignment_id_link/assign_id, or a stale/deleted
    Assignment reference). This is what mint_magic_link_for_last_submission
    calls for its own "submission_name" field, so that field is never
    blank in an outgoing message.
    """
    resolved = _resolve_assignment_name(sub)
    return resolved or _FALLBACK_SUBMISSION_NAME


@frappe.whitelist()
def mint_magic_link_for_last_submission(phone: str, dest_type: str = "feedback",
                                         ttl_seconds: int | None = None):
    """Given a phone number alone, resolves EVERY student (sibling) on
    that phone, and -- for each one that actually has a submission --
    mints that student their OWN magic link pointing at their own most
    recent submission.

    (Core behavior -- sibling resolution, per-sibling status
    classification, no enrollment-state side effects, mode computation --
    is UNCHANGED from prior revisions; see those revisions' own
    docstrings for the full worked examples and reasoning. This revision
    only ADDS a flat "magic_link" (bare code) field per sibling, and
    changes the "status" display text -- see also this module's own
    top-of-file docstring, "FLAT, HARDCODED TOP-LEVEL FIELD NAMES, NO
    NESTING AT ALL", "LATEST REVISION", and "STATUS DISPLAY LABELS (this
    revision)".)

    FIELDS:

      - "links" (unchanged array of full per-sibling objects --
        student_id, student_name, first_name, status, submission_name,
        magic_link, magic_link_url, dest_type, dest_id, expires_in --
        exactly as before, EXCEPT that each entry's "status" string now
        carries the new display text described below instead of the
        previous word-plus-emoji form. Still present for any caller that
        wants the full detail or the whole collection at once; Glific's
        own templates no longer read from this field at all, per below.)

      - "mode" / "sibling_count" / "first_names_joined" (unchanged,
        top-level, as before).

      - link1_first_name, link1_status, link1_submission_name,
        link1_magic_link, link1_magic_link_url, link1_dest_id -- and
        link2_*, link3_* the same way -- are flat, top-level,
        hardcoded-name fields, ONE PER SIBLING, with NO array or nested
        object involved at all. Built by _flat_link_fields. This is what
        the Glific flow's templates should point at (e.g.
        "@results.feedback_check_api.message.link1_status" instead of
        the old "@results.feedback_check_api.message.links.0.status"),
        since neither a JSON array nor a dict keyed by stringified index
        resolved reliably through Glific's templating engine -- see the
        module docstring for that history. Absent (not blank) for any
        sibling slot beyond sibling_count.

        link<n>_magic_link is the bare code/token (no base_url, no
        st_id query param); link<n>_magic_link_url is the full,
        shareable URL built from it. Both are present side by side so a
        template can use whichever it needs -- see module docstring,
        "LATEST REVISION".

      - STATUS DISPLAY TEXT (this revision): both the per-sibling
        "status" field inside `links` and the corresponding flat
        "link<n>_status" field now read:

            valid   -> "Pass 🎉"
            invalid -> "Reshare work 💪"
            pending -> "pending ⏳"   (unchanged)

        This REPLACES the previous word-plus-emoji form ("valid ✅",
        "invalid ⚠️") rather than appending to it -- see module
        docstring, "STATUS DISPLAY LABELS (this revision)", for the
        breaking-change note about any Glific flow switch keyed on the
        literal words "valid"/"invalid".

    Returns on success:
        {
            "ok": True,
            "mode": "single" | "siblings" | "none",
            "sibling_count": <int>,
            "first_names_joined": "<e.g. 'Aarav, Priya & Rohan'>",
            "links": [ ... unchanged shape, new status text ... ],
            "link1_first_name": "...",        # present iff sibling_count >= 1
            "link1_status": "Pass 🎉" | "Reshare work 💪" | "pending ⏳",
            "link1_submission_name": "...",
            "link1_magic_link": "...",        # bare code/token
            "link1_magic_link_url": "...",    # full URL
            "link1_dest_id": "...",
            "link2_first_name": "...",        # present iff sibling_count >= 2
            "link2_status": "...",
            "link2_submission_name": "...",
            "link2_magic_link": "...",
            "link2_magic_link_url": "...",
            "link2_dest_id": "...",
            "link3_first_name": "...",        # present iff sibling_count >= 3
            "link3_status": "...",
            "link3_submission_name": "...",
            "link3_magic_link": "...",
            "link3_magic_link_url": "...",
            "link3_dest_id": "...",
        }
    or {"ok": False, "error_code": ..., "error": ...} -- same failure
    cases as before (no student at all for this phone, or a Shared
    Settings-level minting misconfiguration affecting every sibling).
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
            first_name = _first_name_from_full_name(student_name)

            try:
                _pe_name, submission = _find_last_submission_for_student(student_id)
            except SharedError:
                continue

            status = _classify_submission_status(submission)
            if status == "not_submitted":
                continue

            link_result = _mint_link(phone, dest_type, submission["name"], ttl_seconds, student_id)

            links.append({
                "student_id": student_id,
                "student_name": student_name,
                "first_name": first_name,
                # STATUS DISPLAY TEXT: "status" now carries the new
                # display text in place of the plain word -- "Pass 🎉"
                # for valid, "Reshare work 💪" for invalid, "pending ⏳"
                # unchanged -- see _status_with_emoji's own docstring
                # and the module docstring's "STATUS DISPLAY LABELS
                # (this revision)" section for the breaking-change note.
                "status": _status_with_emoji(status),
                "submission_name": _resolve_assignment_name_or_fallback(submission),
                **link_result,
            })

        if not links and mode == "single":
            mode = "none"

        sibling_count = len(links)
        first_names_joined = _join_first_names([entry["first_name"] for entry in links])

        result = {
            "ok": True,
            "mode": mode,
            "sibling_count": sibling_count,
            "first_names_joined": first_names_joined,
            "links": links,
        }
        # Flat, hardcoded top-level keys for Glific templating -- see
        # _flat_link_fields and this module's own top-of-file docstring.
        # `links` itself is left completely untouched above.
        result.update(_flat_link_fields(links))
        return result
    except SharedError as e:
        frappe.log_error(
            title="mint_magic_link_for_last_submission failed",
            message=f"phone={phone} dest_type={dest_type} error={e}",
        )
        return {"ok": False, "error_code": e.code, "error": e.message}