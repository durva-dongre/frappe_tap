"""
tap_lms/shared/internal/magic_link.py

(... module docstring unchanged from prior revision; see git history for
the full original text describing mint_magic_link and
mint_magic_link_for_last_submission's access scope, secret rotation,
st_id semantics, and the enrollment-side-effect-free guarantee.)

THIS REVISION -- FLAT, NUMBERED LINK FIELDS FOR GLIFIC TEMPLATING
(mint_magic_link_for_last_submission only)
-----------------------------------------------------------------------
Glific's HSM templating syntax (@results.<webhook>.message.<path>) cannot
index into a JSON array at all -- a variable like
"@results.feedback_check_api.message.links.0.status" is NOT valid Glific
templating syntax (Glific has no array-index operator in this position),
so every such variable in the flow's templates rendered as a literal,
unresolved placeholder instead of the intended value. This is a Glific
templating limitation, not a bug in how `links` was being built -- the
array itself (student_id, student_name, first_name, status,
submission_name, magic_link, magic_link_url, dest_type, dest_id per
entry) is completely unchanged by this revision; see the module docstring
revision above this one for everything about its contents.

FIX: mint_magic_link_for_last_submission's response now ALSO includes
flat, numbered top-level keys -- link_1_*, link_2_*, link_3_* -- one set
per sibling actually present in `links`, up to the first 3 (the flow's
own templates, e.g. tapapp_test_feedback_3_siblings_v1_en, never
reference a 4th). These are PURELY ADDITIVE: `links` (the array),
`mode`, `sibling_count`, and `first_names_joined` are all still returned
exactly as before, unchanged, for any caller that doesn't need the flat
keys. Nothing about token minting, enrollment state, or any other
function in this module is touched.

Each link_<n>_ group carries exactly the fields the flow's existing
templates reference: first_name, status, submission_name, magic_link_url,
dest_id -- via _flatten_links_for_glific, using 1-based numbering (link_1
is the FIRST entry in `links`, matching the flow's own "_3_siblings" /
"multi_siblings" naming, which is itself 1-based in spirit even though
the underlying Glific variable paths index the array at 0).

If `links` has fewer than 3 entries, the higher-numbered keys
(link_2_*/link_3_*) are simply ABSENT from the response -- never present
with blank/empty-string values -- since a missing key is what lets the
flow's own sibling_count-based routing (None/Single/Siblings/Other) reach
the correct single- or two-sibling template before any reference to a
nonexistent link_3_* key is even evaluated.
"""

from __future__ import annotations

import os
import sys
import urllib.parse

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

_IN_PROGRESS_STATUSES = ("Pending", "Processing")

# Shown in place of a blank/unresolved submission display name -- see
# module docstring, "SUBMISSION_NAME FALLBACK".
_FALLBACK_SUBMISSION_NAME = "your assignment"

# Shown in place of a greeting name for mint_magic_link's invite_name
# field, when the phone resolves to no Student at all, or every
# resolved Student's name1 is blank -- see mint_magic_link's own
# docstring, "INVITE_NAME (this revision)".
_FALLBACK_INVITE_NAME = "champ"

# STATUS -> EMOJI: mint_magic_link_for_last_submission's "status" field
# is rendered as one of these emoji directly, instead of the plain word
# "valid"/"invalid"/"pending" -- see that function's own docstring,
# "STATUS AS EMOJI". HSM templates have no conditional logic of their
# own, so this mapping has to happen here, on the backend, rather than in
# the WhatsApp/Glific flow.
_STATUS_EMOJI = {
    "valid": "✅",
    "invalid": "⚠️",
    "pending": "⏳",
}

# How many siblings' worth of flat link_<n>_* keys to emit -- see this
# revision's own module-docstring section above. The flow's own
# templates (tapapp_test_feedback_valid/invalid, _multi_siblings,
# _3_siblings) never reference past the 3rd.
_MAX_FLAT_LINKS = 3

# Exactly the fields the flow's existing Glific templates reference off
# each links[] entry, in this order -- see _flatten_links_for_glific.
_FLAT_LINK_FIELDS = ("first_name", "status", "submission_name", "magic_link_url", "dest_id")


def _status_with_emoji(status: str) -> str:
    """Appends the display emoji (see _STATUS_EMOJI) AFTER the plain
    status word itself, e.g. "invalid" -> "invalid ⚠️", rather than
    replacing it -- the plain word stays first and unchanged so any
    existing matcher keyed off it (e.g. a WhatsApp/Glific flow's "has
    any word: valid / invalid / pending" switch) keeps matching exactly
    as before. Falls back to the plain status string alone, with no
    emoji appended, for any value not in _STATUS_EMOJI (there is
    currently no such value reachable from _classify_submission_status
    for an entry that makes it into `links` -- "not_submitted" never
    reaches this point -- but this still never raises for a future/
    unexpected value, rather than crashing an otherwise-successful
    mint)."""
    emoji = _STATUS_EMOJI.get(status)
    return f"{status} {emoji}" if emoji else status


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
    """
    names = [n for n in first_names if n]
    if not names:
        return ""
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " & " + names[-1]


def _flatten_links_for_glific(links: list[dict]) -> dict:
    """Flattens the first _MAX_FLAT_LINKS (3) entries of `links` into
    flat, numbered, 1-based top-level keys -- link_1_first_name,
    link_1_status, link_1_submission_name, link_1_magic_link_url,
    link_1_dest_id, then link_2_*, link_3_* -- because Glific's
    @results.<webhook>.message.<path> templating syntax cannot index
    into a JSON array at all (see this revision's own module-docstring
    section, "FLAT, NUMBERED LINK FIELDS FOR GLIFIC TEMPLATING", for the
    full why).

    Only emits keys for siblings actually present: if `links` has only 1
    or 2 entries, link_2_*/link_3_* (or just link_3_*) are entirely
    ABSENT from the returned dict -- never present with blank/empty-
    string placeholder values -- since the flow's own sibling_count-
    based routing (None/Single/Siblings/Other) always reaches the
    correct single- or two-sibling template before any reference to a
    higher-numbered, nonexistent key would be evaluated.

    Only pulls _FLAT_LINK_FIELDS (first_name, status, submission_name,
    magic_link_url, dest_id) per sibling -- exactly the fields the
    flow's existing templates (tapapp_test_feedback_valid_v1_en,
    _invalid_v4_en, _multi_siblings_v5_en, _3_siblings_v1_en) actually
    reference off each links[] entry. Any other per-entry field (e.g.
    student_id, student_name, magic_link, dest_type, expires_in) is left
    out of the flat form -- still fully present in `links` itself for
    any caller that wants it there.

    Never raises: a missing field on an entry (shouldn't happen, given
    how `links` is built, but this stays defensive) is read via .get and
    simply becomes None/absent rather than a KeyError.
    """
    flat: dict = {}
    for i, entry in enumerate(links[:_MAX_FLAT_LINKS], start=1):
        for field in _FLAT_LINK_FIELDS:
            flat[f"link_{i}_{field}"] = entry.get(field)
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
    only ADDS the flat link_<n>_* fields described below -- see also this
    module's own top-of-file docstring, "FLAT, NUMBERED LINK FIELDS FOR
    GLIFIC TEMPLATING".)

    FIELDS:

      - "links" (unchanged array; still the full, per-sibling detail --
        student_id, student_name, first_name, status, submission_name,
        magic_link, magic_link_url, dest_type, dest_id, expires_in --
        exactly as before this revision).

      - "mode" / "sibling_count" / "first_names_joined" (unchanged,
        top-level, as before).

      - link_1_first_name, link_1_status, link_1_submission_name,
        link_1_magic_link_url, link_1_dest_id -- and link_2_*, link_3_*
        the same way -- are NEW in this revision: a flat, numbered,
        1-based mirror of the first 3 entries of `links`, added because
        Glific's templating syntax cannot index into a JSON array at
        all, so a variable like
        "@results.feedback_check_api.message.links.0.status" never
        resolves in an HSM template -- only a flat path like
        "@results.feedback_check_api.message.link_1_status" does. Built
        by _flatten_links_for_glific; see that function's own docstring
        for exactly which fields are included and what happens when
        there are fewer than 3 siblings (the higher-numbered keys are
        simply absent, never blank).

    Returns on success:
        {
            "ok": True,
            "mode": "single" | "siblings" | "none",
            "sibling_count": <int>,
            "first_names_joined": "<e.g. 'Aarav, Priya & Rohan'>",
            "links": [ ... unchanged, full per-sibling objects ... ],
            "link_1_first_name": "...",      # present iff sibling_count >= 1
            "link_1_status": "valid ✅" | "invalid ⚠️" | "pending ⏳",
            "link_1_submission_name": "...",
            "link_1_magic_link_url": "...",
            "link_1_dest_id": "...",
            "link_2_first_name": "...",      # present iff sibling_count >= 2
            "link_2_status": "...",
            "link_2_submission_name": "...",
            "link_2_magic_link_url": "...",
            "link_2_dest_id": "...",
            "link_3_first_name": "...",      # present iff sibling_count >= 3
            "link_3_status": "...",
            "link_3_submission_name": "...",
            "link_3_magic_link_url": "...",
            "link_3_dest_id": "...",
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
                # STATUS WITH EMOJI: "status" carries the plain word PLUS
                # a trailing display emoji, e.g. "invalid ⚠️", rather than
                # the bare word alone -- see _status_with_emoji's own
                # docstring. The plain word stays first and unchanged, so
                # an existing "has any word: valid / invalid / pending"
                # flow switch keeps matching exactly as before.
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
        # Additive flat keys for Glific templating -- see this
        # function's own docstring and the module-docstring section
        # above. `links` itself is left completely untouched.
        result.update(_flatten_links_for_glific(links))
        return result
    except SharedError as e:
        frappe.log_error(
            title="mint_magic_link_for_last_submission failed",
            message=f"phone={phone} dest_type={dest_type} error={e}",
        )
        return {"ok": False, "error_code": e.code, "error": e.message}