# ============================================================
# File: tap_lms/shared/enrollment/unit_rotation.py
# (full file, with fixes applied — changes marked below)
# ============================================================

from __future__ import annotations

import frappe


def get_ordered_units_for_course_level(course_level: str) -> list[str]:
    """Course Level.learning_units is a Table -> LearningUnitList, each row
    {learning_unit, week_no}. This is the single source of truth for
    program-track unit sequencing - never LearningUnit.order/course_vertical
    guessing."""
    if not course_level:
        return []
    doc = frappe.get_doc("Course Level", course_level)
    rows = list(doc.learning_units or [])
    rows.sort(key=lambda r: (r.week_no if r.week_no is not None else 0, r.idx))
    return [r.learning_unit for r in rows if r.learning_unit]


def next_unit_for(program_enrollment_doc) -> str | None:
    """First/next unit for this student: walks the ordered sequence and
    returns the first unit that has no program-context Unit Progress row yet,
    or whose row isn't Completed. None if every unit is done or the course
    has no units configured.

    BUGFIX (this revision) -- self-healing stale unit_status on read:

    Previously, the first unit found with `row.unit_status != "Completed"`
    was reported as "next" purely off whatever unit_status happened to be
    stored on that row -- even if every one of the row's three underlying
    completion signals (video_watched, quiz graded, submission valid) had
    already independently become true. If something wrote directly to
    Submission.status / result_status / submission_validity without going
    through shared.submission.review_result.handle_review_result
    afterward (the one path that calls
    shared.progress.unit_progress.recompute_unit_status_by_name), the
    row's stored unit_status would simply never update -- and every
    subsequent call to this function would keep reporting that same
    already-finished unit as "next", forever, with no way to self-correct
    short of some unrelated write happening to touch the row again (which
    is exactly the incident this fixes -- see
    shared/progress/unit_progress.py's module docstring for the full
    history).

    FIX: for the ONE row this function is about to report as "next" (not
    every row -- see force_recompute_if_all_signals_met's own docstring
    for why this is deliberately narrow), it now calls
    shared.progress.unit_progress.force_recompute_if_all_signals_met,
    which does one cheap, lightweight re-check of that row's three raw
    signals and only performs a real recompute (one extra locked
    read-write) if they are now all satisfied but the stored status
    hasn't caught up yet. In the common case (a row that is genuinely not
    yet complete) this costs one extra lightweight SQL read per call to
    next_unit_for and nothing else. If the self-heal actually flips the
    row to "Completed", this function continues its walk to the NEXT
    unit in sequence instead of returning the now-stale-no-longer-next
    unit, so a single next_unit_for() call fully resolves a self-heal in
    one round trip rather than requiring the caller to call it twice.
    """
    ordered = get_ordered_units_for_course_level(program_enrollment_doc.course_level)
    if not ordered:
        return None

    progress_by_unit = {
        row.learning_unit: row
        for row in (program_enrollment_doc.unit_progress or [])
        if row.unit_type == "program"
    }

    from tap_lms.shared.progress.unit_progress import force_recompute_if_all_signals_met

    for unit in ordered:
        row = progress_by_unit.get(unit)
        if row is None:
            return unit

        effective_status = row.unit_status
        if effective_status != "Completed":
            effective_status = force_recompute_if_all_signals_met(row.name, effective_status)
            if effective_status == "Completed":
                # Self-healed: keep this row's in-memory copy consistent
                # with what was just persisted, in case the caller reads
                # row.unit_status again later in the same request (e.g.
                # shared/profile/sync.py builds completed_activities off
                # the same in-memory row right after calling this).
                row.unit_status = "Completed"

        if effective_status != "Completed":
            return unit

    return None


def is_course_complete(program_enrollment_doc) -> bool:
    """True iff every program-track unit in this enrollment's course level
    is Completed -- i.e. next_unit_for returns None AND the course level
    actually has at least one unit configured. Built directly on top of
    next_unit_for (no separate traversal logic): next_unit_for already
    returns None both when every unit is done and when the course level
    has no units configured at all (get_ordered_units_for_course_level
    returning an empty list) -- those two cases are NOT the same thing for
    completion purposes, so this function distinguishes them explicitly
    rather than treating "no next unit" as synonymous with "course
    complete".

    A course_level with zero configured units is not "complete" -- it is
    unconfigured/empty, and reporting course_completed: true for a student
    who was never actually assigned any content would be incorrect and
    misleading (e.g. activities.py / review_result.py's completion
    payload, which only ever sets course_completed: true based on this
    function's return value).

    Used by shared/progress/activities.py (submit_video_watched,
    submit_quiz) and shared/submission/review_result.py
    (handle_review_result) immediately after a Unit Progress row's own
    just_completed check comes back true, to decide whether the whole
    course -- not just this one unit -- is now finished, and therefore
    whether to report course_completed: true (with no
    next_learning_unit_id) or course_completed: false (with
    next_learning_unit_id set to this function's sibling, next_unit_for's,
    result) in that unit's completion response.
    """
    ordered = get_ordered_units_for_course_level(program_enrollment_doc.course_level)
    if not ordered:
        return False
    return next_unit_for(program_enrollment_doc) is None


def advance_to_next_unit(program_enrollment_doc, completed_unit_id: str) -> None:
    """No current_learning_unit field exists on ProgramEnrollment to mutate.
    "Advancing" to the next unit is a live read (next_unit_for), computed
    fresh on every call, not a write anywhere on this doc. This function is
    kept only so existing call sites (shared/progress/activities.py) don't
    need to be deleted; it does bookkeeping-only sanity logging and performs
    no mutation of its own.

    (An earlier design here used a two-phase CLEAR/ASSIGN write pattern
    against a current_learning_unit field that no longer exists on this
    doctype. That field was removed in favor of always resolving "what's
    next" lazily via resolve_current_unit_for_track / next_unit_for on every
    read, which is simpler and race-free by construction -- there's no
    window where a stale write could be read, because nothing is ever
    written here. This docstring previously still described the old
    CLEAR/ASSIGN behavior; it no longer applies and has been removed to
    avoid confusing future readers into thinking this function mutates
    anything.)"""
    ordered = get_ordered_units_for_course_level(program_enrollment_doc.course_level)
    if completed_unit_id not in ordered:
        frappe.logger().warning(
            f"advance_to_next_unit: unit {completed_unit_id} is not in the "
            f"ordered sequence for course_level={program_enrollment_doc.course_level}"
        )
        return
    # No further action needed - resolve_current_unit_for_track /
    # next_unit_for recompute the next unit lazily on every read.