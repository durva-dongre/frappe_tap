from __future__ import annotations

from datetime import datetime, timedelta

import frappe

from tap_lms.shared.enrollment.active_batch import get_active_program_enrollment
from tap_lms.shared.enrollment.enrollment import activate_if_inactive, mark_course_completed
from tap_lms.shared.progress.unit_progress import (
    resolve_current_unit_for_track,
    resolve_last_activity_type_for_track,
    attempt_info_for_submission,
    find_unit_progress_row_for_submission,
    completed_activities_for_row,
    all_completion_signals_met,
    recompute_unit_status,
)
from tap_lms.shared.enrollment.unit_rotation import next_unit_for, is_course_complete
from tap_lms.shared.progress.rewards import points_for_submission_review_valid, gems_for_submission_review_valid
from tap_lms.shared.submission.status import (
    is_reward_eligible,
    is_submission_complete,
    display_result_status,
    display_submission_status,
)
from tap_lms.shared.submission.object_naming import resolve_wire_submission_id
from tap_lms.shared.profile.student import get_profile_fields
from tap_lms.shared.db_retry import with_connection_guard

try:
    from zoneinfo import ZoneInfo
    _IST = ZoneInfo("Asia/Kolkata")
except Exception:
    import pytz
    _IST = pytz.timezone("Asia/Kolkata")


def _mark_feedback_viewed_if_pending(pe_doc) -> None:
    if pe_doc.stage == "feedback_tobe_viewed":
        pe_doc.stage = "feedback_viewed"
        pe_doc.save(ignore_permissions=True)


def _activate_if_inactive_and_persist(pe_doc) -> bool:
    """Wraps shared.enrollment.enrollment.activate_if_inactive for the two
    read-path callers in this file (get_sync_payload,
    get_profile_select_payload), neither of which otherwise calls
    pe_doc.save() as part of its normal flow (unlike
    shared/progress/activities.py's callers, which always save pe via
    tap_app/api/progress.py::_save_affected_docs). activate_if_inactive
    itself only mutates pe_doc.status in memory and explicitly documents
    that persistence is the caller's responsibility -- this helper is
    that persistence step, using frappe.db.set_value directly (not a full
    pe_doc.save()) so a read-only call site doesn't pick up an unrelated,
    accidental full-document save as a side effect of this one status
    flip.

    Note: activate_if_inactive only ever flips "default"/"no_activity" ->
    "active" -- it never touches "completed", so calling this on an
    already-completed pe_doc (now resolvable for reads, per
    shared.enrollment.active_batch's fallback -- see that module) is a
    safe no-op, correctly returning False.

    Returns the same bool activate_if_inactive returned (True iff the
    status actually changed), so both callers can use it to decide
    whether to add the "status" field to their response -- only when this
    call just flipped it, never otherwise, per the "absent means
    unchanged" convention this project uses for last_submission and
    extends to this status-change notification."""
    changed = activate_if_inactive(pe_doc)
    if changed:
        frappe.db.set_value(
            "ProgramEnrollment", pe_doc.name, "status", pe_doc.status, update_modified=False,
        )
    return changed


# ---------------------------------------------------------------------------
# DEFERRED-COMPLETION PROMOTION
# ---------------------------------------------------------------------------
#
# Background: shared.submission.review_result.handle_review_result calls
# recompute_unit_status_by_name(row["name"], allow_complete=False) at
# grade time, which deliberately never writes "Completed" even when every
# completion signal (video_watched, quiz graded, submission valid) is
# satisfied -- the row is left reporting "In Progress" in its stored
# unit_status, with the real "all signals met" state readable only by
# re-checking the row's raw fields (see
# shared.progress.unit_progress.all_completion_signals_met).
#
# WHEN PROMOTION RUNS (REVISED -- this is the behavior change in this
# revision): promotion to "Completed" + course-advance used to run
# unconditionally at the top of every get_sync_payload /
# get_last_submission_payload / get_profile_select_payload call, whether
# or not that specific call was actually about to hand the student their
# submission's feedback. That meant a plain login, or a sync call that
# happened to find nothing new to report, could still silently complete a
# unit and advance the course -- and, combined with
# shared.internal.magic_link.mint_magic_link_for_last_submission's own
# (now-removed) stage-flipping side effect, a unit could complete purely
# because a reminder job minted a notification link, with the student
# never having opened the app.
#
# Promotion is now folded into _deliver_feedback_and_promote (below),
# which is the ONLY call site for _promote_deferred_units_to_completed in
# this file, and which itself is only ever invoked from the one branch of
# get_sync_payload / get_last_submission_payload where a last_submission
# block is actually being resolved and attached to the response. In other
# words: "the student's feedback for this submission is being delivered
# to them right now" and "this unit may complete and the course may
# advance" are now the SAME event, driven exclusively by a real sync
# read, never by a bystander poll, a login, or a link being minted.
# get_profile_select_payload no longer calls promotion at all -- logging
# in never completes a unit.
#
# No doctype change was made for any of this: there is no new "Reviewed"
# status value anywhere. A row sitting in this deferred state is stored,
# indistinguishable by its own unit_status column, as plain "In Progress"
# -- the promotion step below is what notices (by directly re-checking
# the three raw signals) that such a row actually deserves to complete,
# and performs that completion for the first time, right here.
def _promote_deferred_units_to_completed(pe) -> dict:
    """Scans pe's own program-track Unit Progress rows for any row whose
    three raw completion signals (video_watched, quiz graded, submission
    valid) are ALL satisfied, but whose stored unit_status is not yet
    "Completed" (i.e. a row review_result.py deliberately held back via
    allow_complete=False, or any other row that happens to qualify).
    Promotes each such row to "Completed" for real (writes unit_status
    and completed_at, in memory on the row -- caller is responsible for
    saving pe, exactly as the rest of this file's own convention already
    requires), bumps pe.last_activity_at, and -- for the SINGLE
    most-recently-touched such row (so course-completion/advance is only
    evaluated once per call, matching the original one-unit-at-a-time
    semantics review_result.py always had) -- checks is_course_complete
    and calls mark_course_completed when warranted.

    Only ever touches unit_type == "program" rows. Event-track rows are
    deliberately left alone here: event rows have no "course" to
    prematurely finish into the way a program-track row does, and
    review_result.py's own deferred-completion call (allow_complete=False)
    only ever applies to a program-track row's grading in the first place
    (an event submission's Unit Progress row still completes immediately,
    same as before this revision -- see review_result.py and
    shared.progress.unit_progress's module docstrings for the explicit
    program-track-only scoping of this feature).

    Returns a dict describing what happened:
        {
            "promoted_any": bool,
            "course_completed": bool | None,   # None if nothing promoted
            "next_learning_unit_id": str | None,
        }

    If nothing needed promoting, returns
    {"promoted_any": False, "course_completed": None, "next_learning_unit_id": None}
    and makes no writes at all (not even pe.last_activity_at) -- this
    function is now called ONLY from _deliver_feedback_and_promote, which
    is itself only reached when a submission block is actually being
    delivered, but it remains a true no-op in the common case where that
    submission's own unit isn't actually all-signals-met yet (e.g. the
    submission just graded is itself the only thing missing, and hasn't
    yet been counted, or the unit's video/quiz aren't both done).
    """
    promoted_rows = []
    for row in pe.unit_progress:
        if row.unit_type != "program":
            continue
        if row.unit_status == "Completed":
            continue
        if not all_completion_signals_met(row):
            continue
        # Promote for real: allow_complete defaults to True, so this
        # legitimately writes "Completed" + completed_at on the in-memory
        # row. The row's own all_completion_signals_met() was already
        # true, so recompute_unit_status will necessarily flip it.
        recompute_unit_status(row)
        promoted_rows.append(row)

    if not promoted_rows:
        return {"promoted_any": False, "course_completed": None, "next_learning_unit_id": None}

    # Bump last_activity_at so this promotion is itself a genuine,
    # sync-visible activity event (and so a subsequent sync call's own
    # "changed" gate correctly sees this moment as the new high-water
    # mark).
    pe.last_activity_at = frappe.utils.now_datetime()

    # Course-completion / advance is evaluated once, against the
    # enrollment as a whole (is_course_complete / next_unit_for already
    # look at ALL of pe's program-track rows, not a single one), so it
    # only needs to run once per call regardless of how many rows were
    # promoted in this same pass (a student could in principle have more
    # than one unit cross the finish line between two sync calls, e.g. if
    # they'd queued up several graded submissions since they were last
    # active).
    if is_course_complete(pe):
        mark_course_completed(pe.name)
        return {"promoted_any": True, "course_completed": True, "next_learning_unit_id": None}

    return {
        "promoted_any": True,
        "course_completed": False,
        "next_learning_unit_id": next_unit_for(pe),
    }


def _deliver_feedback_and_promote(pe, submission_row) -> dict:
    """The ONE place "feedback_tobe_viewed" -> "feedback_viewed" gets set
    AND deferred unit-completion gets promoted -- folded into a single
    call so the two can never happen independently of one another. This
    is called exactly once per sync-family call, and only from the one
    branch where submission_row is a real, resolved last_submission that
    is actually about to be attached to the response -- i.e. the student
    is genuinely receiving their feedback in this call.

    Never called from tap_lms.shared.internal.magic_link
    (mint_magic_link_for_last_submission is a pure read -- see that
    module's docstring) and never called from a sync branch that isn't
    delivering a submission block at all (the plain "changed: false, no
    fallback submission" path, or get_profile_select_payload, which
    attaches no submission block ever).

    submission_row is accepted but currently only used to make the call
    site read naturally ("deliver THIS submission's feedback, and
    promote"); the actual promotion step
    (_promote_deferred_units_to_completed) still scans all of pe's
    program-track rows, since more than one unit's signals could have
    become fully met since the student was last active (e.g. several
    submissions graded while they were away).

    Steps:
      1. Flips stage feedback_tobe_viewed -> feedback_viewed (was
         _mark_feedback_viewed_if_pending, called standalone before this
         revision; now always paired with step 2 so the two can never
         drift apart).
      2. Runs _promote_deferred_units_to_completed(pe), saving pe if
         anything was actually promoted.

    Returns _promote_deferred_units_to_completed's own result dict, so
    the caller can refresh any response fields (current_learning_unit,
    course_completed, etc.) that the promotion may have changed, within
    this same response.
    """
    _mark_feedback_viewed_if_pending(pe)
    promotion = _promote_deferred_units_to_completed(pe)
    if promotion["promoted_any"]:
        pe.save(ignore_permissions=True)
    return promotion


def _is_same_ist_calendar_day(dt) -> bool:
    """True iff `dt` (a naive datetime, Frappe's own storage convention --
    see module-level note in _find_last_submission_row) falls on the same
    IST calendar day as right now. Returns False for a None/falsy dt
    rather than raising, since a submission with no modified/created_at
    timestamp should never be treated as "today" by default."""
    if not dt:
        return False
    now_ist = datetime.now(_IST)
    # Frappe's own stored datetimes are naive (no tzinfo) but represent
    # server-local time; this deployment's server-local time is treated
    # as IST throughout this codebase (see shared/jobs/analytics_daily.py,
    # which hardcodes the same assumption for its own day-boundary logic).
    # So dt is compared as a naive IST wall-clock value directly, with no
    # further tz conversion needed.
    return dt.date() == now_ist.date()


def _query_last_submission(program_enrollment_name: str, since_epoch: int):
    """Raw query for "the most recently modified Submission belonging to
    this ProgramEnrollment, optionally only those modified after
    since_epoch." since_epoch=0 means "no cutoff at all -- just the
    single most recent submission regardless of age." Shared by both the
    strict (cutoff-respecting) lookup and the same-day fallback lookup in
    _find_last_submission_row below, so the two never drift apart on
    field selection or ordering."""
    filters = {"program_enrollment": program_enrollment_name}
    if since_epoch:
        cutoff = datetime.fromtimestamp(since_epoch)
        filters["modified"] = [">", cutoff]

    rows = frappe.get_all(
        "Submission",
        filters=filters,
        fields=["name", "assignment_id_link", "status", "result_status", "submission_url", "grade",
                "overall_feedback_translated", "audio_feedback_url",
                "program_enrollment", "created_at", "modified", "feedback_ready_processed_at",
                "submission_validity"],
        order_by="modified desc, created_at desc",
        limit_page_length=1,
    )
    return rows[0] if rows else None


def _find_last_submission_row(student_id: str, program_enrollment_name: str, last_updated_epoch: int):
    """Returns (row, is_fallback) for the submission sync should report
    as `last_submission`, or (None, False) if there is nothing to report
    at all.

    Performs the original two-step lookup:

      1. Strict, epoch-gated lookup (_query_last_submission with
         since_epoch=last_updated_epoch or 0): only a submission whose own
         `modified` is strictly after last_updated_epoch. If found, this
         is a genuinely new event the client hasn't seen yet --
         is_fallback is False.
      2. If step 1 finds nothing, fall back to the single most recent
         submission for this enrollment regardless of its own modified
         time, surfaced (is_fallback=True, tagged "stale_resurface" by
         callers) ONLY if it both:
           - falls on today's IST calendar day
             (_is_same_ist_calendar_day), AND
           - is in a terminal status (Completed or Failed).
         This is "something finished today that the client might not
         have been told about yet" -- not an unconditional resurface of
         whatever the latest submission happens to be. If this fallback
         doesn't qualify either, returns (None, False): nothing to
         report.

    Lookups remain scoped to program_enrollment_name (the CURRENTLY
    ACTIVE enrollment): this excludes submissions left over from a prior/
    inactive enrollment, and event-track submissions anchored to a past
    enrollment are still never surfaced here (event resume state is
    reported exclusively via shared.events.enrollment.is_enrolled, per
    API_Reference.md §8.2).

    "submission_validity" is included in fields so _build_submission_block
    can pass it through to the wire shape, and use it to apply the
    display-status corrections (see that function's own docstring).
    """
    row = _query_last_submission(program_enrollment_name, since_epoch=last_updated_epoch or 0)
    if row:
        return row, False

    fallback_row = _query_last_submission(program_enrollment_name, since_epoch=0)
    if (
        fallback_row
        and _is_same_ist_calendar_day(fallback_row.get("modified"))
        and fallback_row.get("status") in ("Completed", "Failed")
    ):
        return fallback_row, True

    return None, False


def _grading_award_for_submission(sub: dict) -> tuple[int, int]:
    """Derives (points_awarded, gems_awarded) for THIS submission's
    grading bonus. There is no dedicated storage column for this on
    Submission, by design (no doctype change needed) -- the amount is
    recovered from what already exists:

      - shared.submission.status.is_reward_eligible(sub.result_status)
        tells us whether this particular submission's result ever
        qualifies for the grading-time bonus at all ("Success - Original"
        only -- a "Success - Flagged" result is complete but never earns
        this, per shared/submission/status.py's own completion-vs-reward
        distinction);
      - sub.feedback_ready_processed_at being set tells us the one-time
        award for this submission has actually been granted -- this is
        the exact same guard shared.submission.review_result.
        handle_review_result uses itself, via _already_rewarded, to avoid
        a double award;
      - the amount itself is always the CURRENT Shared Settings
        configured value (points_submission_review_valid /
        gems_submission_review_valid).

    Returns (0, 0) for a submission that is not reward-eligible, or is
    reward-eligible but not yet actually rewarded.

    This intentionally reads the RAW sub.result_status (not the
    display-corrected value) -- reward eligibility is a separate concern
    from display, and is governed by handle_review_result's own gate
    (is_reward_eligible_and_valid), which already independently checks
    submission_validity. This function must not be changed to use the
    display-corrected result_status, or it would silently diverge from
    what was actually rewarded.

    Read ONLY by get_sync_payload / get_last_submission_payload /
    get_profile_select_payload below -- all of which are gated (sync/
    last_submission by an updated_at/last_updated epoch comparison, now
    with the same-day fallback above also counting as "shown"; login is a
    one-shot call) -- so a given award is only ever surfaced to the app a
    bounded number of times, never on every page view of submission
    history. submission.list / submission.get do NOT call this.
    """
    result_status = sub.get("result_status")
    if not is_reward_eligible(result_status):
        return 0, 0
    if not sub.get("feedback_ready_processed_at"):
        return 0, 0
    return points_for_submission_review_valid(), gems_for_submission_review_valid()


def _completion_fields_for_submission(last_submission: dict, pe) -> dict:
    """Derives unit_completed / course_completed / next_learning_unit_id
    for THIS submission block, computed LIVE on read -- no stored flag,
    same "compute on read" style this file already uses for
    points_awarded/gems_awarded above (_grading_award_for_submission).

    DEFERRED COMPLETION: because shared.submission.review_result.
    handle_review_result now grades with allow_complete=False, a
    submission's owning Unit Progress row may still be sitting at
    unit_status == "In Progress" even though every completion signal is
    actually met, right up until THIS SAME CALL's own
    _deliver_feedback_and_promote invocation (run earlier in the SAME
    get_sync_payload/get_last_submission_payload invocation, before this
    helper is reached) has had a chance to promote it. Because that
    promotion always runs first whenever a last_submission block is being
    built at all, by the time THIS function reads row["unit_status"] for
    a submission belonging to THIS same pe, the row will already reflect
    "Completed" if it was eligible -- so this function's own logic
    (checking row["unit_status"] == "Completed") requires no change at
    all to correctly report unit_completed/course_completed for a
    just-promoted row.

    COURSE-COMPLETION SCOPING: course_completed / next_learning_unit_id
    are only meaningful for a PROGRAM-track row, and only when that row's
    owning enrollment is the SAME enrollment as `pe` (the currently
    active one passed in by the caller) -- see the two guarded cases
    below.

    Returns {} (no keys at all) when the owning Unit Progress row can't
    be resolved, or its unit_status is not "Completed".
    """
    row = find_unit_progress_row_for_submission(last_submission.name)
    if not row or row.get("unit_status") != "Completed":
        return {}

    if row.get("unit_type") != "program" or row.get("parent") != pe.name:
        return {"unit_completed": True}

    fields = {"unit_completed": True}
    if is_course_complete(pe):
        fields["course_completed"] = True
        # No next_learning_unit_id key at all when the course is complete.
    else:
        fields["course_completed"] = False
        fields["next_learning_unit_id"] = next_unit_for(pe)
    return fields


def _resolve_last_completed_unit_for_track(pe, table_fieldname: str = "unit_progress") -> str | None:
    """Returns the learning_unit of the most recently completed
    PROGRAM-track Unit Progress row on `pe`, or None if no program-track
    unit has ever been completed on it.

    This exists so a client can still show "the last thing you finished"
    once a course is fully complete: resolve_current_unit_for_track's own
    fallback (next_unit_for) returns None once every unit is Completed,
    since there genuinely is no "current" (in-progress) unit left --
    correct for its own purpose, but it means current_learning_unit goes
    to None forever once a course finishes, with nothing in the payload
    identifying which unit was last worked on. This function is called
    ONLY when the course is actually complete (see its call sites in
    get_sync_payload and get_profile_select_payload below), so it never
    shadows or conflicts with the normal in-progress current_learning_unit
    value.

    Ties (more than one row completed at the exact same recorded moment)
    are broken by child-table idx, taking the highest -- the same
    tiebreak resolve_current_unit_for_track already uses elsewhere in
    this codebase, kept consistent rather than introducing a second,
    different ordering rule.
    """
    rows = [
        r for r in getattr(pe, table_fieldname)
        if r.unit_type == "program" and r.unit_status == "Completed"
    ]
    if not rows:
        return None
    rows.sort(key=lambda r: (r.completed_at or r.modified, r.idx), reverse=True)
    return rows[0].learning_unit


def _completed_activities_for_unit(pe, learning_unit: str | None, table_fieldname: str = "unit_progress") -> list[str]:
    """Returns completed_activities_for_row's list (see
    shared.progress.unit_progress) for the PROGRAM-track Unit Progress row
    on `pe` matching learning_unit -- i.e. "what's done for the unit the
    student is currently on," for a frontend to render done/pending state
    per activity without re-deriving it from raw fields itself.

    Read-only: scans pe's own already-loaded unit_progress child table
    (no new query). Returns [] -- never None, never raises -- when
    learning_unit is None (e.g. course fully complete, so there is no
    "current" unit) or when no row exists yet for that unit (student
    hasn't started it, so nothing is legitimately complete yet).

    Quiz-done reporting is unaffected by the deferred-completion change:
    "quiz" appears in this list the instant is_quiz_graded(row) is true,
    the same raw signal check as always -- it never waits on the row's
    overall unit_status reaching "Completed". So a student who has
    finished the quiz for their current unit will see "quiz" in
    completed_activities on every sync call from the moment it's graded,
    even while the unit as a whole is still held at "In Progress" pending
    promotion.

    This is purely a frontend-facing convenience field and has no effect
    on unit_status, course_completed, or any other existing field in
    either payload this is used from.
    """
    if not learning_unit:
        return []
    for row in getattr(pe, table_fieldname):
        if row.unit_type == "program" and row.learning_unit == learning_unit:
            return completed_activities_for_row(row)
    return []


@with_connection_guard
def get_sync_payload(student_id: str, last_updated_epoch: int) -> dict:
    """
    Status auto-activation: every call to this function (i.e. every
    /progress/sync call) checks whether pe.status is currently "default"
    or "no_activity" and, if so, flips it to "active"
    (shared.enrollment.enrollment.activate_if_inactive, persisted via
    _activate_if_inactive_and_persist). This happens BEFORE the
    changed/unchanged short-circuit below, so a sync call that would
    otherwise report changed: false still performs the activation check
    and persists it if it fires. For a "completed" pe, this check is a
    no-op, which is correct: sync must keep working for a completed
    enrollment without ever resurrecting its status.

    DEFERRED-COMPLETION PROMOTION -- NOW GATED ON FEEDBACK DELIVERY (this
    revision): unlike a previous revision, promotion to "Completed" +
    course-advance no longer runs unconditionally at the top of this
    function. It now runs ONLY inside the one branch (in either the
    changed:false/fallback-resurface case, or the changed:true case) where
    a last_submission block is actually being resolved and attached to
    the response -- via _deliver_feedback_and_promote(pe, submission),
    which also performs the "feedback_tobe_viewed" -> "feedback_viewed"
    stage flip in that same call. See this module's "DEFERRED-COMPLETION
    PROMOTION" block comment above _promote_deferred_units_to_completed
    for the full reasoning: "the student's feedback is being delivered"
    and "the unit may complete and the course may advance" are now one
    and the same event, and that event can only be driven by a real sync
    read -- never by a login, a plain sync call with nothing new to
    report, or a magic-link mint.

    Because a promotion bumps pe.last_activity_at, a client whose current
    call reports changed: false (nothing new as of its own
    last_updated_epoch) but happens to also pick up the same-day fallback
    resurface will have promotion applied on THIS call, but current_epoch
    was already computed (and the "changed: false" decision already made)
    before that happened -- the response still correctly reports
    changed: false for this call (the client already knew
    last_updated_epoch, and nothing OTHER than the resurfaced submission
    and the promotion it triggers is new), and the client picks up the
    promotion's full downstream effects (new current_learning_unit, etc.)
    on its very next sync call once last_activity_at's new value exceeds
    the last_updated_epoch it now holds.

    On the changed: true path, where a last_submission is resolved and
    delivered, this function re-resolves current_learning_unit /
    completed_activities / last_activity_type / course_completed /
    last_completed_unit AFTER promotion runs, so THIS SAME response
    already reflects a promotion that just happened, instead of requiring
    one more round-trip to see it.

    The "status" field is added to the returned payload ONLY when this
    call's activation check just flipped the status (never otherwise) --
    the "absent means unchanged" convention this file already uses for
    last_submission is extended to this field. A sync call that finds the
    enrollment already active/paused/manual/completed/dropped reports no
    "status" key at all.

    COMPLETED-ENROLLMENT BEHAVIOR: get_active_program_enrollment (via
    shared.enrollment.active_batch's read fallback) successfully resolves
    a student's enrollment even when it is the only one and it is
    "completed". points/gems/current_learning_unit/last_activity_type/
    last_submission all continue to work unchanged for a completed
    enrollment; current_learning_unit goes to None once every unit is
    Completed, so this function additionally populates last_completed_unit
    (via _resolve_last_completed_unit_for_track) whenever the course is
    fully complete.

    completed_activities: a purely additive, read-only derivation off the
    same Unit Progress row current_learning_unit already resolves to --
    see _completed_activities_for_unit's own docstring. Quiz-done state in
    particular is reported from the raw is_quiz_graded signal directly,
    independent of whether the owning unit's overall unit_status has been
    promoted to "Completed" yet.

    LAST_SUBMISSION: _find_last_submission_row performs its epoch-gated
    lookup (see that function's own docstring): on the changed:false
    early-return path below, a submission is only attached if it either
    is new since last_updated_epoch, or qualifies for the same-day/
    terminal-status fallback resurface (tagged "stale_resurface": True in
    that case). On the changed:true path further down, the same function
    is used, with the same semantics -- a client is never handed the
    latest submission unconditionally on every call.

    DISPLAY CORRECTIONS: whenever a submission block is attached here (via
    _build_submission_block), its `status` and `result_status` fields are
    corrected for display -- see _build_submission_block's own docstring,
    and shared.submission.status.display_submission_status /
    display_result_status for the exact rules. submission_validity itself
    is passed through unchanged (raw).

    CONNECTION RESILIENCE: this function is wrapped in
    shared.db_retry.with_connection_guard, which proactively checks the
    DB connection is alive before this function does any work, and
    recovers transparently (one reconnect-and-retry) if a dead-connection
    error (e.g. "cursor already closed") surfaces mid-call. This closes
    the gap that previously let this exact function fail with an
    unrecovered psycopg2.InterfaceError -- see that decorator's own
    docstring for the full reasoning.
    """
    pe = get_active_program_enrollment(student_id)

    status_just_changed = _activate_if_inactive_and_persist(pe)

    # NOTE: deferred-unit promotion no longer runs here unconditionally.
    # It runs only inside _deliver_feedback_and_promote, called below,
    # only in the branch where a last_submission block is actually
    # resolved and attached to the response.

    current_epoch = int(pe.last_activity_at.timestamp()) if pe.last_activity_at else 0

    if current_epoch <= (last_updated_epoch or 0):
        payload = {"changed": False, "updated_at": last_updated_epoch or current_epoch}
        if status_just_changed:
            payload["status"] = pe.status

        # Only attaches a submission here if it's genuinely new since
        # last_updated_epoch, or qualifies for the same-day/terminal-
        # status fallback resurface.
        fallback_submission, is_fallback = _find_last_submission_row(student_id, pe.name, last_updated_epoch or 0)
        if fallback_submission and is_fallback:
            own_epoch = int(fallback_submission.modified.timestamp()) if fallback_submission.modified else current_epoch
            # Feedback is genuinely being delivered on this call (the
            # fallback resurface case) -- this is exactly the point where
            # stage flips and promotion (if warranted) happens.
            _deliver_feedback_and_promote(pe, fallback_submission)
            payload["last_submission"] = {
                **_build_submission_block(fallback_submission, pe),
                "updated_at": own_epoch,
                "stale_resurface": True,
            }
        return payload

    course_complete = is_course_complete(pe)
    current_learning_unit = resolve_current_unit_for_track(pe, "program", fallback_resolver=next_unit_for)

    payload = {
        "changed": True,
        "updated_at": current_epoch,
        "points": pe.points or 0,
        "gems": pe.gems or 0,
        "current_learning_unit": current_learning_unit,
        "completed_activities": _completed_activities_for_unit(pe, current_learning_unit),
        "last_activity_type": resolve_last_activity_type_for_track(pe, "program"),
    }
    if course_complete:
        # current_learning_unit is None here (every program-track unit is
        # Completed) -- surface the last completed unit instead, so the
        # client still has a unit identifier to show even though the
        # course is finished. See _resolve_last_completed_unit_for_track's
        # own docstring.
        payload["course_completed"] = True
        payload["last_completed_unit"] = _resolve_last_completed_unit_for_track(pe)
    if status_just_changed:
        payload["status"] = pe.status

    last_submission, is_fallback = _find_last_submission_row(student_id, pe.name, last_updated_epoch or 0)
    if last_submission:
        # attempt_info_for_submission (shared/progress/unit_progress.py)
        # resolves the owning Unit Progress row globally, by submission
        # name, with no dependency on "active enrollment" being the right
        # scope -- harmless here since _find_last_submission_row is now
        # itself scoped to the active enrollment's own name, so the
        # submission it returns always belongs to pe.
        #
        # updated_at here is the submission's OWN modified epoch (set
        # below), not pe's current_epoch -- current_epoch can advance for
        # reasons unrelated to this submission (a video watch, a quiz),
        # and stamping an unrelated epoch onto this block would make an
        # already-seen submission look freshly changed on every such
        # call.
        own_epoch = int(last_submission.modified.timestamp()) if last_submission.modified else current_epoch

        # THIS is the one and only place promotion happens on this path:
        # exactly when a last_submission block is actually being
        # delivered to the client. Also flips feedback_tobe_viewed ->
        # feedback_viewed, atomically with the promotion check.
        promotion = _deliver_feedback_and_promote(pe, last_submission)

        # Re-resolve fields that promotion may have changed, so THIS same
        # response already reflects it instead of waiting one more
        # round-trip.
        if promotion["promoted_any"]:
            course_complete = is_course_complete(pe)
            current_learning_unit = resolve_current_unit_for_track(pe, "program", fallback_resolver=next_unit_for)
            payload["current_learning_unit"] = current_learning_unit
            payload["completed_activities"] = _completed_activities_for_unit(pe, current_learning_unit)
            payload["last_activity_type"] = resolve_last_activity_type_for_track(pe, "program")
            payload["updated_at"] = int(pe.last_activity_at.timestamp()) if pe.last_activity_at else current_epoch
            if course_complete:
                payload["course_completed"] = True
                payload["last_completed_unit"] = _resolve_last_completed_unit_for_track(pe)
            elif "course_completed" in payload:
                payload["course_completed"] = False
                payload.pop("last_completed_unit", None)

        payload["last_submission"] = {
            **_build_submission_block(last_submission, pe),
            "updated_at": own_epoch,
        }
        if is_fallback:
            payload["last_submission"]["stale_resurface"] = True
    return payload


def _build_submission_block(last_submission: dict, pe) -> dict:
    """Builds the last_submission wire shape. submission_id is recovered via
    resolve_wire_submission_id -- NOT last_submission.name directly. Also
    threads in unit_completed/course_completed/[next_learning_unit_id] via
    _completion_fields_for_submission, "context" (program|event|None),
    matching tap_app/api/submission.py's list/get shape exactly, and
    "submission_validity" -- the raw value of Submission.submission_validity
    (e.g. "valid"/"invalid"/"flagged"/whatever the grading pipeline writes
    there), passed through unchanged so the client can see exactly what the
    doctype stores.

    DISPLAY CORRECTIONS (applied here, at the single point submission data
    is sent out -- never written back to the doctype):

      - status: corrected via
        shared.submission.status.display_submission_status, so a raw
        Submission.status of "Failed" is reported as "Completed" whenever
        result_status actually shows the submission completed (Success -
        Original or Success - Flagged, per is_submission_complete). This
        covers a known doctype-review inconsistency where status gets
        stuck at "Failed" despite a successful grade. Any other status
        value passes through unchanged.

      - result_status: corrected via
        shared.submission.status.display_result_status, so a
        case-insensitively "invalid" submission_validity ("Invalid",
        "invalid", "INVALID", etc. -- see is_invalid_validity) downgrades
        a "Success - Original" result_status to "Success - Flagged" for
        display. A result_status of "Failed", or a submission_validity
        that isn't invalid, is left unchanged. This correction is applied
        here, at the point data is sent out, rather than upstream in the
        grading pipeline.

    Both corrections only affect the VALUES placed in this wire block;
    they never mutate the Submission document itself, and they do not
    affect reward eligibility (handle_review_result's own
    is_reward_eligible_and_valid gate is independent and uses the raw,
    uncorrected fields) or _grading_award_for_submission above (which
    also reads the raw result_status, by design -- see that function's own
    docstring).

    last_submission may be either a Frappe-style row (attribute access,
    via frappe.get_all(as_dict=True), which is what _find_last_submission_row
    actually returns) or a plain dict -- .get("submission_validity") works
    for both since frappe's _dict supports .get() the same as a plain dict.
    """
    attempt_number, attempts_remaining = attempt_info_for_submission(last_submission.name)
    points_awarded, gems_awarded = _grading_award_for_submission(last_submission)
    row = find_unit_progress_row_for_submission(last_submission.name)

    raw_status = last_submission.status
    raw_result_status = last_submission.result_status
    submission_validity = last_submission.get("submission_validity")

    # Read-time-only corrections -- never written back to the doctype.
    corrected_status = display_submission_status(raw_status, raw_result_status)
    corrected_result_status = display_result_status(raw_result_status, submission_validity)

    block = {
        "submission_id": resolve_wire_submission_id(last_submission),
        "assignment_id_link": last_submission.assignment_id_link,
        "status": corrected_status,
        "result_status": corrected_result_status,
        "submission_validity": submission_validity,
        "view_url": last_submission.submission_url,
        "points": last_submission.grade,
        "overall_feedback_translated": last_submission.overall_feedback_translated,
        "overall_feedback_audio_url": last_submission.audio_feedback_url,
        "attempt_number": attempt_number,
        "attempts_remaining": attempts_remaining,
        "points_awarded": points_awarded,
        "gems_awarded": gems_awarded,
        "context": row["unit_type"] if row else None,
    }
    block.update(_completion_fields_for_submission(last_submission, pe))
    return block


@with_connection_guard
def get_last_submission_payload(student_id: str, last_updated_epoch: int) -> dict:
    """
    DEFERRED-COMPLETION PROMOTION -- NOW GATED ON FEEDBACK DELIVERY (this
    revision): this entrypoint no longer runs
    _promote_deferred_units_to_completed unconditionally before resolving
    anything else. Promotion now happens only inside
    _deliver_feedback_and_promote, called below, exactly in the branch
    where last_submission is actually resolved -- i.e. only when this
    call is genuinely about to deliver a submission's feedback to the
    client. A client that polls /progress/last_submission and finds
    nothing new (has_update: False) triggers no promotion and no stage
    flip at all.

    When last_submission IS resolved, this entrypoint sees the same
    promoted state a /progress/sync call delivering the same submission
    would, including unit_completed/course_completed on the submission
    block itself (via _build_submission_block ->
    _completion_fields_for_submission, which reads the Unit Progress
    row's unit_status -- so this row must already be promoted by the time
    that read happens, which it is: _deliver_feedback_and_promote runs
    before _build_submission_block is called).

    RESPECTS last_updated_epoch: _find_last_submission_row's epoch-gated
    behavior (see that function's own docstring) determines has_update --
    whether a genuinely new submission exists past last_updated_epoch, or
    whether the same-day/terminal-status fallback resurface applies
    (tagged "stale_resurface": True in that case) -- not an unconditional
    "whatever the latest submission is" on every call.

    DISPLAY CORRECTIONS: the attached submission block's `status` and
    `result_status` are corrected via _build_submission_block -- see that
    function's own docstring for the exact rules.

    CONNECTION RESILIENCE: wrapped in shared.db_retry.with_connection_guard
    -- see get_sync_payload's own docstring for the full reasoning.
    """
    pe = get_active_program_enrollment(student_id)

    base = {"points": pe.points or 0, "gems": pe.gems or 0}

    last_submission, is_fallback = _find_last_submission_row(student_id, pe.name, last_updated_epoch or 0)
    if not last_submission:
        return {"has_update": False, **base}

    sub_epoch = int(last_submission.modified.timestamp()) if last_submission.modified else (
        int(last_submission.created_at.timestamp()) if last_submission.created_at else 0
    )

    # Feedback is genuinely being delivered on this call -- this is
    # exactly the point where stage flips and promotion (if warranted)
    # happens, atomically.
    _deliver_feedback_and_promote(pe, last_submission)

    block = {
        **_build_submission_block(last_submission, pe),
        "updated_at": sub_epoch,
    }
    if is_fallback:
        block["stale_resurface"] = True
    return {
        "has_update": True,
        **base,
        "last_submission": block,
    }


@with_connection_guard
def get_profile_select_payload(student_id: str) -> dict:
    """Built for shared.auth.login.select_profile -- the one
    ownership-checked follow-up call after redeem_magic_link, per that
    module's docstring. Reuses the exact same resume-payload shape
    tap_app/api/auth.py::_build_resume_payload already returns from
    /auth/redeem and /auth/select_profile, so a client sees an identical
    shape regardless of which login entrypoint it came through.

    NO DEFERRED-COMPLETION PROMOTION HERE AT ALL (this revision): a
    previous revision ran _promote_deferred_units_to_completed
    unconditionally on every login/profile-select call, on the reasoning
    that "actively back in the app" was a good enough proxy for "about to
    see their feedback." That proxy was too broad: this entrypoint never
    attaches a last_submission block and never flips feedback_viewed (see
    below), so a student logging in could silently have a unit promoted
    and their course advanced without ever being shown which submission
    triggered it. Promotion is now driven exclusively by a real
    /progress/sync or /progress/last_submission call that actually
    resolves and delivers a last_submission block -- see
    shared.profile.sync._deliver_feedback_and_promote. Logging in never
    promotes anything.

    Status auto-activation: same activation check as get_sync_payload
    above -- every call here flips pe.status from "default"/"no_activity"
    to "active" if applicable, persists it, and adds a "status" key to
    the returned payload ONLY when this call just flipped it. For a
    completed enrollment, this is a no-op, same as in get_sync_payload.

    COMPLETED-ENROLLMENT BEHAVIOR: like get_sync_payload, this function
    works for a student whose only ProgramEnrollment is "completed"
    rather than raising StudentNotFound. current_learning_unit will be
    None in that case (every unit done); last_completed_unit is populated
    instead so the resume screen can still show what the student last
    finished.

    completed_activities: added alongside current_learning_unit. See
    _completed_activities_for_unit's own docstring -- it is a purely
    additive, read-only derivation off the same Unit Progress row
    current_unit already resolves to, for the frontend to render
    per-activity done/pending state for that unit, the moment a student
    logs in (redeem_magic_link / select_profile) as well as on every
    subsequent sync call.

    This entrypoint does not attach last_submission at all (it never has
    -- see tap_app/api/auth.py's own resume-payload shape), so it has no
    display-correction concerns of its own, and never calls
    _mark_feedback_viewed_if_pending / _deliver_feedback_and_promote.

    CONNECTION RESILIENCE: wrapped in shared.db_retry.with_connection_guard
    -- see get_sync_payload's own docstring for the full reasoning. This
    entrypoint is reached on every magic-link redemption and profile
    select, i.e. every login, so it is just as exposed to a connection
    gone stale between requests as /progress/sync is.
    """
    pe = get_active_program_enrollment(student_id)

    status_just_changed = _activate_if_inactive_and_persist(pe)

    # NOTE: deferred-unit promotion is deliberately NOT run here. Logging
    # in / selecting a profile never completes a unit or advances the
    # course -- see this function's own docstring above.

    profile = get_profile_fields(student_id)
    course_complete = is_course_complete(pe)
    current_unit = resolve_current_unit_for_track(pe, "program", fallback_resolver=next_unit_for)
    last_activity = resolve_last_activity_type_for_track(pe, "program")
    payload = {
        "student_id": student_id,
        "name": profile["name1"],
        "grade": profile["grade"],
        "points": pe.points or 0,
        "gems": pe.gems or 0,
        "current_learning_unit": current_unit,
        "completed_activities": _completed_activities_for_unit(pe, current_unit),
        "last_activity_type": last_activity,
        "state_id": profile["state_id"],
        "district_id": profile["district_id"],
        "school_id": profile["school_id"],
        "state_name": profile["state_name"],
        "district_name": profile["district_name"],
        "school_name": profile["school_name"],
        "course_id": pe.course_level,
        "language": profile["language_code"],
        "updated_at": int(pe.last_activity_at.timestamp()) if pe.last_activity_at else 0,
    }
    if course_complete:
        payload["course_completed"] = True
        payload["last_completed_unit"] = _resolve_last_completed_unit_for_track(pe)
    if status_just_changed:
        payload["status"] = pe.status
    return payload