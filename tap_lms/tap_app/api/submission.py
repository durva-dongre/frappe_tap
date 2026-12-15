"""
tap_lms/tap_app/api/submission.py

Worker-facing wrappers for the submission-read routes (submission.list,
submission.get) and submit_artwork.

submit_artwork identifier policy:
submit_artwork's own response carries NO identifier for the newly created
row -- no submission_id, no name. The Worker-minted id embedded in
object_key could only be recovered, at submit time, by parsing the
in-memory object_key already on hand -- imgana's own async job
(process_submission_async), which is what actually populates the row's
submission_url (the only place that Worker-minted id is later recoverable
from, via shared.submission.object_naming.resolve_wire_submission_id),
runs AFTER this call returns (enqueue_after_commit=True). Handing a client
that id immediately means it could not reliably use it yet: get_submission
below looks a submission up by Frappe's own document name, with no reverse
lookup from the Worker-minted id back to that name, so a client calling
/submission/get with an id it had just been given would 404 until the
async job runs. Rather than build and maintain that reverse lookup, the
contract is kept simple: submit_artwork returns no identifier at all. A
client that needs a submission's id or graded state reads it from
/progress/sync or /progress/last_submission instead -- both resolve the
row themselves (never from a client-supplied id); see
shared/profile/sync.py's _build_submission_block, which calls
resolve_wire_submission_id on an already-resolved row, always well after
submission_url has been populated by the time a sync call surfaces it.

submission.list and submission.get are unaffected by the above -- both
continue to carry `submission_id` on every row via
shared.submission.object_naming.resolve_wire_submission_id. That direction
(doc -> wire id, for a row already resolved server-side) was never the
problem; only submit_artwork's own immediate, synchronous response --
built before the async job has had a chance to run -- was.

submission_id is recovered via
shared.submission.object_naming.resolve_wire_submission_id -- there is no
`worker_submission_id` column on the Submission doctype, and none is
planned. resolve_wire_submission_id parses the Worker-minted id straight
out of Submission.submission_url when it matches the expected tapapp
object-key shape (populated asynchronously by imgana's
process_submission_async for a tapapp-sourced row), falling back to the
Frappe autoname for a row still Pending/early-Processing (submission_url
not yet populated) or any row whose submission_url never matches that
shape. `name` (Frappe's own document name) is therefore NOT always equal
to `submission_id` the instant a row is created, but converges to the
Worker-shaped id once the async upload job has run -- see that module's
docstring for the full reasoning. A submission's numeric mark is returned
as `points`, not `score` -- Submission.grade is the underlying stored
field, but the wire key name matches points_total/points_awarded/
points_tier elsewhere in this API, so a client never has to remember a
different vocabulary for a submission's mark versus its other
point-shaped fields. `points` can be JSON null for an ungraded submission
(Submission.grade is nullable); the Worker's util/errors.ts::ok()
preserves null values deliberately (only `undefined` keys are stripped),
so this reaches the app as a real null, not an absent key or a 0 -- treat
it like the other documented nullable fields in API_Reference.md §0.1.

DISPLAY CORRECTIONS (status / result_status) -- THIS REVISION:
list_submissions and get_submission now apply the exact same read-time-only
display corrections shared/profile/sync.py's _build_submission_block
already applies to the last_submission block:

  - status: shared.submission.status.display_submission_status corrects a
    raw Submission.status of "Failed" to "Completed" whenever
    result_status actually shows the submission completed (Success -
    Original or Success - Flagged, per is_submission_complete). This
    covers a known doctype-review inconsistency where status gets stuck
    at "Failed" despite a successful grade.
  - result_status: shared.submission.status.display_result_status
    downgrades a "Success - Original" result_status to "Success -
    Flagged" for display whenever submission_validity is explicitly,
    case-insensitively "invalid" (is_invalid_validity). A result_status
    of "Failed", "Success - Flagged" already, or a submission_validity
    that isn't invalid, is left unchanged.

Both corrections are applied ONLY to the values placed in the wire shape
here -- they never mutate the Submission document itself, and they have
no effect on reward eligibility (handle_review_result's own
is_reward_eligible_and_valid gate is independent and uses the raw,
uncorrected fields) or on unit-completion logic (which is driven by the
raw result_status via is_submission_complete, in
shared/progress/unit_progress.py). This simply brings list/get into
agreement with what /progress/sync and /progress/last_submission already
show for the exact same submission -- previously a client could see
"Success - Flagged" from sync's last_submission block for a submission
that list/get still reported as a plain "Success - Original", which is
exactly the inconsistency this closes.

Deliberately NO points_awarded/gems_awarded on list/get: submission.list
and submission.get are plain, ungated historical reads -- there is no
"have you already seen this" concept here the way there is on
/progress/sync and /progress/last_submission (which are gated by an
updated_at/last_updated epoch comparison, so a given award is reported at
most once per epoch advance). A one-time-award field on an ungated read
would be reported again on every page view of submission history,
forever. The only places points_awarded/gems_awarded belong are
/progress/sync's and /progress/last_submission's last_submission payload
(see shared/profile/sync.py, which documents the epoch gating in full).

submit_artwork takes `object_key` -- the exact value request_upload issued
and the Worker already confirmed exists, has the right size, and has the
right content-type on GCS before ever calling here (see
worker/src/handlers/submissionHandlers.ts::submitArtwork). This thin
wrapper's only transformation is:

    object_key  ->  plain public GCS URL  ->  submission_url

passed straight into shared.submission.lifecycle.submit_artwork, whose own
signature (student_id, assignment_id, submission_url, context) and
downstream call into tap_lms.imgana.submission.submit_artwork are both
unaffected by this file. Neither imgana nor feedback_handler/
feedback_consumer.py needs any awareness of object_key at all.

GCS bucket used to build the URL: Shared Settings.gcs_bucket, via
get_gcs_credentials()["bucket"] (shared/config/secrets_cache.py). This
must be configured to the same bucket as the Worker's own
GCS_AUTHENTICATED_BUCKET -- if the two ever disagree, the URL built here
points at a different bucket than the one the Worker's signed PUT
actually wrote to, and the object will 404 on Frappe's own submission
record. This is also the exact URL shape
shared.submission.object_naming.extract_object_key_from_submission_url
parses back apart on every later read, so this is a double-duty
precondition: get it wrong and both the object's own existence AND every
later submission_id recovery break together.

idempotency_key is accepted here and ignored: the Worker already wraps the
whole call in its own Cache-API-backed idempotency layer
(cache/idempotency.ts::withIdempotency), keyed by (route, student_id,
idempotency_key) -- Frappe never needs to dedupe this call itself.

_resolve_submission_context can return None when no Unit Progress row can
be found for a submission (a data-integrity gap, not the common case).
get_submission logs a warning whenever a context filter is requested
against a submission whose context could not be resolved at all, so that
gap stays visible in Frappe's own logs; the wire response in that case is
still NotFound either way, per API_Reference.md §4.4's documented "exists
but not under the context filter given" case -- an unresolvable context is
a subset of that case, not a new one the client needs to distinguish, so
the logging is purely for operability and changes nothing on the wire.

Out of scope for this file: context resolution via Unit Progress rows,
assignment_id_link's fallback to assign_id for legacy WhatsApp-sourced
submissions, and updated_at's derivation from Submission.modified.
"""

from __future__ import annotations

import frappe

from tap_lms.tap_app.api import tap_app_method
from tap_lms.shared.submission.lifecycle import check_attempt_cap as _check_attempt_cap
from tap_lms.shared.submission.lifecycle import submit_artwork as _submit_artwork
from tap_lms.shared.config.secrets_cache import get_gcs_credentials
from tap_lms.shared.progress.unit_progress import (
    attempt_info_for_submission,
    find_unit_progress_row_for_submission,
)
from tap_lms.shared.submission.object_naming import resolve_wire_submission_id
from tap_lms.shared.submission.status import display_result_status, display_submission_status
from tap_lms.shared.errors import InvalidInput, NotFound


@tap_app_method
def check_attempt_cap(student_id: str, assignment_id: str, context: str = "program"):
    return _check_attempt_cap(student_id, assignment_id, context)


def _build_submission_url_from_object_key(object_key: str) -> str:
    """The one place `object_key -> plain public GCS URL` conversion
    happens for the submit_artwork path. Mirrors exactly what the Worker's
    own publicHttpsUrl()/signV4Url() build the URL shape from
    (worker/src/storage/gcs.ts): https://storage.googleapis.com/{bucket}/{key}.

    This exact shape is also what
    shared.submission.object_naming.extract_object_key_from_submission_url
    parses back apart on every later read -- the two functions are
    deliberate inverses of each other, so changing this URL shape here
    without updating that one (or vice versa) breaks every later
    submission_id recovery silently (it would fall back to the Frappe
    autoname instead of erroring, since that function never raises -- see
    its own docstring).

    Does not URL-encode path segments here the way the Worker's
    publicHttpsUrl does (encodeURIComponent per segment) -- object_key is
    already validated upstream by the Worker against a fixed, URL-safe
    character set (storage/keys.ts::FIELD_PATTERNS / parseObjectKey:
    [A-Za-z0-9_-] plus a literal "/", "-", "."), so no character in a
    legitimately-issued object_key ever needs escaping. If object_key is
    missing/blank, this is an INVALID_INPUT from this wrapper, not a 500
    from a malformed URL reaching imgana.
    """
    if not object_key or not isinstance(object_key, str):
        raise InvalidInput("object_key missing")

    bucket = get_gcs_credentials().get("bucket")
    if not bucket:
        frappe.throw(
            "Shared Settings.gcs_bucket is not configured; cannot build a "
            "submission URL from object_key",
        )

    return f"https://storage.googleapis.com/{bucket}/{object_key}"


@tap_app_method
def submit_artwork(
    student_id: str,
    assignment_id: str,
    object_key: str,
    context: str = "program",
    idempotency_key: str | None = None,
):
    """Worker route: POST /submission/submit_artwork -> FRAPPE_METHODS.submitArtwork.

    object_key is the exact value the Worker's /submission/request_upload
    issued and the app PUT its file to (API_Reference.md §4.1-4.2). The
    Worker has already confirmed the object's existence, size, and
    content-type on GCS before calling us.

    We build the plain public GCS URL from object_key here, in this thin
    wrapper only, so that shared.submission.lifecycle.submit_artwork --
    and, underneath it, imgana's submit_artwork pipeline -- keep taking a
    plain submission_url exactly as before. idempotency_key is accepted
    and ignored, since the Worker already dedupes this call itself
    (cache/idempotency.ts::withIdempotency).

    This function's return value comes straight from
    shared.submission.lifecycle.submit_artwork, which carries no
    submission_id (or any other identifier) for the newly created row --
    see that module's and this file's own module docstring. A client that
    needs this submission's id or graded state reads it from
    /progress/sync or /progress/last_submission instead, once it's
    resolvable there.
    """
    submission_url = _build_submission_url_from_object_key(object_key)

    return _submit_artwork(
        student_id=student_id,
        assignment_id=assignment_id,
        submission_url=submission_url,
        context=context,
        object_key=object_key,
    )


def _resolve_submission_context(submission_name: str) -> str | None:
    """Resolves which track ("program" | "event") a submission belongs to,
    via the Unit Progress row it's linked from. Returns None if no such row
    can be found (e.g. data integrity gap) -- callers treat that as "unknown
    context", not as an error, except get_submission's explicit filter case
    where an unresolvable context simply can't match a requested filter."""
    row = find_unit_progress_row_for_submission(submission_name)
    return row["unit_type"] if row else None


def _resolve_updated_at_epoch(sub) -> int:
    """The one place `updated_at` is computed for a submission wire shape.
    Prefers Frappe's own `modified` timestamp (maintained automatically on
    every save -- including every grading-pipeline update), which is the
    correct "last updated" signal. Falls back to `created_at` only if
    `modified` is somehow unavailable."""
    modified = getattr(sub, "modified", None)
    if modified:
        return int(modified.timestamp())
    created_at = getattr(sub, "created_at", None)
    if created_at:
        return int(created_at.timestamp())
    return 0


def _resolve_assignment_id_link(sub) -> str | None:
    """Falls back to `assign_id` when `assignment_id_link` is empty --
    covers older/legacy WhatsApp-sourced submissions where only `assign_id`
    was ever populated."""
    link = getattr(sub, "assignment_id_link", None)
    if link:
        return link
    return getattr(sub, "assign_id", None)


def _submission_wire_shape(sub, attempt_number: int, attempts_remaining: int, context: str | None = None) -> dict:
    """Aligned with the Worker's RawSubmission shape (worker/src/storage/
    resign.ts) and API_Reference.md §3.3/§3.4/§4.3/§4.4. view_url and
    overall_feedback_audio_url are sent as the submission's own stored,
    already-resolved URLs (Submission.submission_url /
    Submission.audio_feedback_url) -- whichever GCS bucket they actually
    live in. This is deliberate: the Worker's storage/resign.ts::
    resolveMediaUrl parses ANY "https://storage.googleapis.com/{bucket}/{key}"
    URL generically, with no bucket allowlist, and signs a fresh GET URL
    against whichever bucket the URL actually names. Never object_key/
    media_location here -- only the signed-ready view_url /
    overall_feedback_audio_url, per the contract's "no raw storage key on
    any read" rule.

    `context` is resolved by the caller (list_submissions/get_submission)
    via _resolve_submission_context, since that resolution is already paid
    for once per row alongside attempt_info_for_submission and shouldn't be
    duplicated inside this shaping function.

    Identifier: `submission_id` is recovered via
    shared.submission.object_naming.resolve_wire_submission_id -- never
    `sub.name` directly. No bare `name` key anywhere in this shape. This
    function is used only by submission.list and submission.get, both of
    which read an already-resolved row (long after imgana's async job has
    had a chance to run), unlike submit_artwork's own response -- see
    module docstring for why submit_artwork does not use this function at
    all for its identifier (it returns none).

    Score/mark: returned as `points` (not `score`). See module docstring
    for why. `points` can be JSON null for an ungraded submission -- this
    is a real, intentional value, not a bug.

    DISPLAY CORRECTIONS (status / result_status) -- THIS REVISION: `status`
    and `result_status` are both corrected for display here, via
    shared.submission.status.display_submission_status and
    display_result_status respectively -- the exact same two corrections
    shared/profile/sync.py's _build_submission_block already applies to
    the last_submission block, so list/get now agree with sync/
    last_submission for the same submission instead of showing the raw,
    uncorrected values. Both corrections are read-time-only: they never
    write back to the Submission doctype, and they have no effect on
    reward eligibility or on unit-completion logic (both of which
    continue to read the RAW result_status/submission_validity directly,
    never these corrected display values). `submission_validity` itself
    is passed through unchanged (raw) -- see sync.py's own docstring for
    why it is kept raw while the other two are corrected.

    Deliberately no points_awarded/gems_awarded here -- see module
    docstring. This is a plain historical read; one-time grading-bonus
    notification fields belong only on /progress/sync and
    /progress/last_submission's last_submission payload.
    """
    raw_status = sub.status
    raw_result_status = sub.result_status
    submission_validity = sub.get("submission_validity") if isinstance(sub, dict) else getattr(sub, "submission_validity", None)

    corrected_status = display_submission_status(raw_status, raw_result_status)
    corrected_result_status = display_result_status(raw_result_status, submission_validity)

    return {
        "submission_id": resolve_wire_submission_id(sub),
        "assignment_id_link": _resolve_assignment_id_link(sub),
        "status": corrected_status,
        "result_status": corrected_result_status,
        "view_url": sub.submission_url,
        "points": sub.grade,
        "overall_feedback_translated": sub.overall_feedback_translated,
        "overall_feedback_audio_url": sub.audio_feedback_url,
        "attempt_number": attempt_number,
        "attempts_remaining": attempts_remaining,
        "context": context,
        "created_at": sub.created_at.isoformat() if getattr(sub, "created_at", None) else None,
        "updated_at": _resolve_updated_at_epoch(sub),
    }


@tap_app_method
def list_submissions(student_id: str):
    rows = frappe.get_all(
        "Submission",
        filters={"student_id": student_id},
        fields=["name", "assign_id", "assignment_id_link", "status", "result_status",
                "submission_url", "grade", "overall_feedback_translated",
                "audio_feedback_url", "created_at", "modified", "submission_validity"],
        order_by="created_at desc",
    )
    out = []
    for r in rows:
        attempt_number, attempts_remaining = attempt_info_for_submission(r.name)
        context = _resolve_submission_context(r.name)
        out.append(_submission_wire_shape(r, attempt_number, attempts_remaining, context))
    return {"submissions": out, "count": len(out), "total_count": len(out), "has_more": False}


@tap_app_method
def get_submission(student_id: str, submission_id: str, context: str | None = None):
    try:
        sub = frappe.get_doc("Submission", submission_id)
    except frappe.DoesNotExistError:
        raise NotFound()
    if sub.student_id != student_id:
        raise NotFound()

    actual_context = _resolve_submission_context(submission_id)

    if context:
        if actual_context is None:
            # A context filter was requested but this submission's own
            # context could not be resolved at all (no matching Unit
            # Progress row -- a data-integrity gap, not a genuine context
            # mismatch). The wire response is unchanged (still NotFound,
            # per API_Reference.md §4.4's documented "exists but not under
            # the context filter given" case) -- logged distinctly from an
            # ordinary mismatch so the underlying data gap is visible in
            # Frappe's own logs instead of looking indistinguishable from
            # the student simply asking for the wrong track.
            frappe.logger().warning(
                f"get_submission: context filter {context!r} requested for "
                f"submission {submission_id}, but its own context could not "
                f"be resolved (no matching Unit Progress row found) -- "
                f"returning NotFound per contract, but this indicates a "
                f"possible data-integrity gap, not necessarily a genuine "
                f"context mismatch."
            )
            raise NotFound()
        if actual_context != context:
            raise NotFound()

    attempt_number, attempts_remaining = attempt_info_for_submission(submission_id)
    return _submission_wire_shape(sub, attempt_number, attempts_remaining, actual_context)