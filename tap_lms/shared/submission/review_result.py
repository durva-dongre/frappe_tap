from __future__ import annotations

import frappe

from tap_lms.shared.progress.rewards import (
    award_points_by_name,
    award_gems_by_name,
    points_for_submission_review_valid,
    gems_for_submission_review_valid,
)
from tap_lms.shared.progress.unit_progress import (
    find_unit_progress_row_for_submission,
    recompute_unit_status_by_name,
)
from tap_lms.shared.enrollment.unit_rotation import is_course_complete, next_unit_for
from tap_lms.shared.enrollment.enrollment import mark_course_completed
from tap_lms.shared.submission.status import is_reward_eligible, is_submission_complete, is_reward_eligible_and_valid

_PROGRAM_ENROLLMENT_TABLE = "tabProgramEnrollment"
_PROGRAM_ENROLLMENT_DOCTYPE = "ProgramEnrollment"


def _doctype_submission_id(submission_doc) -> str:
    """Returns the Submission doctype's own primary key (`name`) directly
    -- never derived from submission_url/object_key, never going through
    resolve_wire_submission_id. This is intentionally a DIFFERENT
    identifier than the one returned by submission.list/get, progress.sync,
    and submit_artwork, which all still return the Worker-shaped id via
    resolve_wire_submission_id -- unchanged, out of scope. Scoped to this
    file's own outcome dict only.

    submission_doc is always a live, loaded frappe.get_doc("Submission", ...)
    document by the time this is called (see review_webhook.py's
    review_result_webhook, which loads it before calling
    handle_review_result) -- .name is therefore guaranteed non-empty for
    any real call. The guard below only protects against a theoretical
    malformed/unsaved doc reaching this function, converting a silent
    None on the wire into a clear, loud failure instead.
    """
    sub_id = getattr(submission_doc, "name", None)
    if not sub_id:
        frappe.throw("handle_review_result: submission_doc has no name")
    return sub_id


def _activate_enrollment_if_inactive(program_enrollment_name: str) -> None:
    """Loads the enrollment doc, applies the same 'default'/'no_activity'
    -> 'active' flip shared.enrollment.enrollment.activate_if_inactive
    already defines, and persists it via a targeted set_value (not a full
    doc.save()) so this never touches any other in-flight field on the
    doc. No-op for active/paused/manual/completed/dropped -- matches
    activate_if_inactive's own contract exactly (it never touches those
    statuses)."""
    from tap_lms.shared.enrollment.enrollment import activate_if_inactive
    pe_doc = frappe.get_doc(_PROGRAM_ENROLLMENT_DOCTYPE, program_enrollment_name)
    if activate_if_inactive(pe_doc):
        frappe.db.set_value(
            _PROGRAM_ENROLLMENT_DOCTYPE, program_enrollment_name,
            "status", pe_doc.status, update_modified=False,
        )


def handle_review_result(submission_doc) -> dict:
    """The one audited path that grants points/gems for a graded submission,
    bumps the weekly submission_this_week counter, and detects and reports
    unit/course completion driven by a submission's own grading outcome.

    Gallery promotion is NOT handled here -- it runs as a separate nightly
    batch job (shared/jobs/gallery_promotion_sweep.py).

    The ProgramEnrollment this function awards points/gems/last_activity_at
    against is resolved from the Unit Progress row's own, live `parent`
    field (row["parent"]) whenever a row resolves at all, rather than from
    submission_doc.program_enrollment, since a Unit Progress row is
    immutably tied to whichever ProgramEnrollment it was created under.
    submission_doc.program_enrollment is used only as a last-resort
    fallback for the case where no Unit Progress row can be resolved at
    all.

    Completion and reward eligibility are two different gates, defined in
    shared.submission.status: "Success - Flagged" counts as a completed,
    scored submission for unit/track completion purposes
    (is_submission_complete), even though it never earns the points/gems
    bonus (is_reward_eligible).

    REWARD GATE: is_rewardable requires submission_doc.submission_validity
    to independently say "valid" (case-insensitive) on top of
    result_status being reward-eligible, via
    shared.submission.status.is_reward_eligible_and_valid. A submission
    whose result_status is "Success - Original" but whose
    submission_validity is "invalid" (or blank/None) is never rewarded.
    This does not change is_submission_complete's own gate for unit/course
    completion, which is unaffected -- a flagged-but-complete, or an
    otherwise-complete-but-not-"valid" submission can still finish the
    unit even when it is never rewarded.

    DEFERRED UNIT COMPLETION (THIS REVISION)
    --------------------------------------------
    Product requirement: a submission being graded valid must NOT
    immediately flip its owning Unit Progress row's unit_status to
    "Completed" in this same call, and must NOT advance the course /
    report course_completed in this same call. The student should see
    their feedback first; only once they are actively back in the app
    (the next /progress/sync call) should the unit actually complete and
    the course advance to the next unit. See
    shared.progress.unit_progress's module docstring ("DEFERRED
    COMPLETION") for the full mechanism -- no doctype change was made;
    this is achieved purely via recompute_unit_status_by_name's new
    allow_complete=False parameter.

    Concretely, this function now calls
    recompute_unit_status_by_name(row["name"], allow_complete=False)
    instead of the old unconditional (allow_complete=True) call. That
    means:
      - status_result["status"] will never come back "Completed" from
        THIS call, even if every signal is met -- it will be
        "In Progress" in that case.
      - status_result["just_completed"] is therefore always False from
        this call -- the unit/course-completion block below
        (is_course_complete / mark_course_completed /
        next_learning_unit_id) never fires from grading itself anymore.
      - status_result["all_signals_met"] (new, additive key) reports the
        TRUE state: whether every signal (video, quiz, submission valid)
        is actually satisfied, regardless of the deliberate hold-back.
        This function does not act on all_signals_met itself -- it is
        read later by shared.profile.sync's new promotion step, which is
        the only place that now performs the real "Reviewed" ->
        "Completed" promotion, course-completion check, and
        next_learning_unit advance, on the next sync call.

    STAGE/STATUS UPDATE: the stage flip to "feedback_tobe_viewed" now
    happens whenever the submission is COMPLETE (is_submission_complete),
    independent of whether it is reward-eligible -- not only inside the
    is_rewardable branch as in an earlier revision. This is deliberate:
    a flagged-but-complete submission should still let the student see
    their feedback and have the unit eventually promoted, even though it
    never earns points/gems. The enrollment auto-activation
    (_activate_enrollment_if_inactive) runs alongside this same,
    completion-gated flip.

    SUBMISSION_THIS_WEEK: this function is the SOLE increment site for
    ProgramEnrollment.submission_this_week, firing on every call to this
    function for a program-track row, for EVERY result_status --
    "Success - Original", "Success - Flagged", AND "Failed" all count.
    This is unconditional on status/result_status, happening before the
    reward/completion branches below, and only when a Unit Progress row
    (and therefore an owning ProgramEnrollment) actually resolves. The
    increment is scoped to program context only, matching the field's own
    doctype description; an event-context submission does NOT bump this
    counter.

    There is no per-submission dedupe guard on this increment: a duplicate
    delivery of the same grading event (a RabbitMQ redelivery, or both the
    consumer and review_webhook.py firing for the same event) can
    increment this counter more than once for the same submission. This
    is accepted, at-least-once behavior, consistent with
    shared.progress.rewards.max_submissions_per_week's own documented
    position that the weekly cap is a practical deterrent, not a hard
    guarantee.

    The reward branch (points/gems) is unaffected by the above and keeps
    its own real idempotency guard, via Submission.feedback_ready_processed_at
    (_already_rewarded), since double-awarding points/gems is a materially
    worse failure mode than an occasionally-early weekly cap.

    LAST_ACTIVITY_AT -- ALWAYS BUMPED (this revision):
    -----------------------------------------------------
    Previously, last_activity_at was only bumped (a) inside the
    is_rewardable branch, via an explicit frappe.db.set_value, or (b) in
    the "unit completed but not rewarded" elif branch. Any OTHER grading
    outcome (e.g. a submission that is terminal/Failed and never
    completes any unit, or a submission graded while the unit was already
    fully signaled elsewhere) could leave last_activity_at untouched,
    which starves shared.profile.sync.get_sync_payload's own "changed"
    gate (current_epoch <= last_updated_epoch) of the one signal it
    relies on to know something happened -- a structural cause of the
    "sync doesn't show my graded submission" class of bug reported
    against this pipeline. This function now unconditionally bumps
    last_activity_at to now() on EVERY call, for ANY program-track row
    that resolves an owning ProgramEnrollment, regardless of reward or
    completion outcome -- grading happened, so activity happened, full
    stop. This single unconditional bump replaces the two separate,
    branch-specific bumps that existed before.
    """
    submission_id = _doctype_submission_id(submission_doc)
    result_status = submission_doc.result_status
    status = submission_doc.status
    submission_validity = submission_doc.submission_validity

    row = find_unit_progress_row_for_submission(submission_id)
    outcome = {
        "submission_id": submission_id,
        "unit_progress_row": row["name"] if row else None,
        "rewarded": False,
        "points_awarded": 0,
        "gems_awarded": 0,
    }

    program_enrollment_name = (row.get("parent") if row else None) or submission_doc.program_enrollment

    # submission_this_week increment -- program context only, every
    # call, no per-submission dedupe (see docstring).
    if row and row.get("unit_type") == "program" and program_enrollment_name:
        _increment_submission_this_week(program_enrollment_name)

    status_result = None
    if row:
        # DEFERRED COMPLETION: allow_complete=False. This never writes
        # "Completed" or completed_at from this call, and just_completed
        # is always False from here -- see this function's own docstring,
        # "DEFERRED UNIT COMPLETION", and
        # shared.progress.unit_progress's module docstring. The real
        # promotion happens later, in shared.profile.sync, on the next
        # sync call, which reads all_signals_met (below, via a later
        # re-resolution of this same row) to decide whether to promote.
        status_result = recompute_unit_status_by_name(row["name"], allow_complete=False)

    is_complete = is_submission_complete(result_status)
    is_rewardable = status == "Completed" and is_reward_eligible_and_valid(result_status, submission_validity)
    is_program_row = bool(row and row.get("unit_type") == "program")

    # ── last_activity_at -- ALWAYS bumped on every call that resolves an
    #    owning ProgramEnrollment, regardless of reward/completion outcome.
    #    See this function's own docstring, "LAST_ACTIVITY_AT -- ALWAYS
    #    BUMPED", for why this is now unconditional. ──
    if program_enrollment_name:
        frappe.db.set_value(
            _PROGRAM_ENROLLMENT_DOCTYPE, program_enrollment_name,
            "last_activity_at", frappe.utils.now_datetime(), update_modified=False,
        )

    # ── Unit/course completion is NO LONGER evaluated here at all. With
    #    allow_complete=False, status_result["just_completed"] is always
    #    False from this call, so the old
    #        if status_result and status_result["just_completed"] and ...:
    #            ... is_course_complete / mark_course_completed ...
    #    block can never fire from grading anymore -- it has been
    #    deliberately removed from this function. All of that now
    #    happens exclusively in shared.profile.sync's new promotion step,
    #    the next time the student calls /progress/sync. outcome
    #    therefore never carries unit_completed/course_completed/
    #    next_learning_unit_id from this function any more; a caller
    #    that needs those fields immediately (e.g. the review webhook's
    #    own response) will not see them here by design -- they arrive on
    #    the student's next sync call instead. ──
    if status_result:
        outcome["unit_status"] = status_result["status"]
        outcome["all_signals_met"] = status_result.get("all_signals_met", False)

    # ── Stage flip to feedback_tobe_viewed -- gated on completion
    #    (is_submission_complete), NOT on reward eligibility. A
    #    flagged-but-complete submission still moves the student into
    #    "feedback is ready" state even though it earns no points/gems. ──
    if is_complete and program_enrollment_name and is_program_row:
        _mark_feedback_tobe_viewed(program_enrollment_name)
        _activate_enrollment_if_inactive(program_enrollment_name)
        outcome["stage_updated"] = "feedback_tobe_viewed"

    # ── Reward branch -- ONLY fires when is_rewardable (result_status
    #    reward-eligible AND submission_validity == 'valid') ──
    if is_rewardable and program_enrollment_name:
        if not _already_rewarded(submission_id):
            points = points_for_submission_review_valid()
            gems = gems_for_submission_review_valid()

            new_points_total = award_points_by_name(program_enrollment_name, points, bump_activity=False)
            new_gems_total = award_gems_by_name(program_enrollment_name, gems)

            _mark_rewarded(submission_id)

            outcome["rewarded"] = True
            outcome["points_awarded"] = points
            outcome["gems_awarded"] = gems
            outcome["points_total"] = new_points_total
            outcome["gems_total"] = new_gems_total

    return outcome


def _already_rewarded(submission_id: str) -> bool:
    return bool(frappe.db.get_value("Submission", submission_id, "feedback_ready_processed_at"))


def _mark_rewarded(submission_id: str) -> None:
    frappe.db.sql(
        """
        UPDATE "tabSubmission"
        SET feedback_ready_processed_at = NOW()
        WHERE name = %s AND feedback_ready_processed_at IS NULL
        """,
        (submission_id,),
    )


def _increment_submission_this_week(program_enrollment_name: str) -> None:
    """Increment site for ProgramEnrollment.submission_this_week -- see
    handle_review_result's own docstring for the full reasoning (every
    call, any result_status, program context only, no per-submission
    dedupe guard)."""
    frappe.db.sql(
        f"""
        UPDATE "{_PROGRAM_ENROLLMENT_TABLE}"
        SET submission_this_week = COALESCE(submission_this_week, 0) + 1,
            modified = NOW()
        WHERE name = %s
        """,
        (program_enrollment_name,),
    )


def _mark_feedback_tobe_viewed(program_enrollment_name: str) -> None:
    frappe.db.sql(
        f"""
        UPDATE "{_PROGRAM_ENROLLMENT_TABLE}"
        SET stage = 'feedback_tobe_viewed', modified = NOW()
        WHERE name = %s
        """,
        (program_enrollment_name,),
    )