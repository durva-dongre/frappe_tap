"""
shared/progress/unit_progress.py

Generic helpers around a "Unit Progress" child table living on some parent
enrollment-shaped document (ProgramEnrollment.unit_progress). Any app with
a similar (student, unit, track) -> {video, quiz, submission} progress
shape can reuse this unchanged, as long as its child table has the same
field names (learning_unit, unit_type, video_watched, submission,
submission_attempts, quiz_json, unit_status, completed_at).

Every mutating path across every app goes through
get_or_create_unit_progress_row so "exactly one row per (learning_unit,
unit_type)" is enforced in exactly one place.

A Unit Progress row is immutably tied to whichever ProgramEnrollment it
was created under -- it is NOT guaranteed to live under whatever
enrollment is currently "active" for a student (an enrollment can be
renewed/replaced while an old submission's or old event's progress row
still points at the previous one). find_unit_progress_row_for_submission
and find_unit_progress_row_by_name_global below are the two sanctioned
ways to look up a Unit Progress row without depending on "the active
enrollment" being the right scope -- they query the child table directly,
by submission or by the row's own global `name`, the same way
shared/jobs/event_maintenance.py does it. New code should prefer these
two over "load active enrollment, then search its rows" whenever the row
being searched for might not belong to the student's *current* active
enrollment.

resolve_last_activity_type is the single entrypoint for "what did this
student last do" across both tracks. Program context is safe to read
straight off the active ProgramEnrollment's own unit_progress table
because shared.enrollment.enrollment.create_enrollment guarantees exactly
one ProgramEnrollment per (student, course_level) for life -- see that
module's docstring. Event context is NOT safe to read that way, for the
same reason find_unit_progress_row_by_name_global exists: an event's Unit
Progress row can live on a ProgramEnrollment that is no longer the
student's active one. resolve_last_activity_type's event branch mirrors
exactly what shared.events.enrollment.is_enrolled already does to resolve
that row correctly, so both reads agree.

COMPLETION SIGNAL
------------------
recompute_unit_status / recompute_unit_status_by_name return a dict, not
a bare string: {"status": <string>, "just_completed": <bool>}, where
just_completed is True iff THIS call is what flipped the row from some
other status to "Completed" (i.e. the row's status was NOT already
"Completed" before this call, and IS "Completed" after it).

Every existing caller that treats the return value reads result["status"].
There are exactly two such callers in this codebase:
  - shared/progress/activities.py (submit_video_watched, submit_quiz) --
    calls the doc-based recompute_unit_status(row).
  - shared/submission/review_result.py (handle_review_result) -- calls
    the by-name recompute_unit_status_by_name(name).

just_completed is the one signal shared/enrollment/unit_rotation.py's
is_course_complete, and shared/enrollment/enrollment.py's
mark_course_completed, are gated on: a caller only bothers checking
is_course_complete/calling mark_course_completed when just_completed is
True for this call -- there is no point re-checking course completion on
every single activity call when this particular call didn't even
complete its own unit.

BUGFIX (THIS REVISION) -- a FLAGGED submission must not, by itself,
complete a unit or advance the course
---------------------------------------------------------------------
Previously, is_submission_valid(row) -- the submission signal fed into
all_completion_signals_met / recompute_unit_status(_by_name) -- treated
ANY "complete" result_status (shared.submission.status.
is_submission_complete: both "Success - Original" AND "Success -
Flagged") as sufficient to satisfy the submission leg of unit
completion. is_submission_complete is correct for what IT is meant to
answer ("does this submission count as done, for e.g. attempt-cap /
weekly-counter bookkeeping purposes") -- the bug was reusing that same,
broader definition as the gate for "is this unit actually finished and
ready to advance the student to the next one."

Concretely, this let a submission graded "Success - Flagged" -- i.e.
plagiarism/AI-detection or some other review flag was raised -- combine
with video_watched=1 and a graded quiz to satisfy
all_completion_signals_met, which shared.profile.sync's
_promote_deferred_units_to_completed then promoted straight to
unit_status = "Completed", advancing next_unit_for / is_course_complete
and moving the student on to the next unit even though their submission
for the CURRENT unit was flagged, not cleanly valid.

FIX: is_submission_valid now additionally requires
shared.submission.status.is_validity_valid(sub.submission_validity) --
i.e. the submission's own submission_validity field must say "valid"
(case-insensitive), not merely have a "complete" result_status. A
"Success - Flagged" submission (or a "Success - Original" one whose
submission_validity nonetheless reads "invalid"/blank/None) no longer
satisfies the submission completion signal, so it can no longer, by
itself, flip a unit to "Completed" or advance the course.

This does NOT change:
  - completed_activities_for_row's own "submission" entry still uses
    is_submission_valid -- so a flagged submission will also stop
    showing "submission" as a completed activity for the unit, correctly
    reflecting that the unit isn't actually finished yet. This is the
    intended, consistent behavior: a frontend showing per-activity
    done/pending state should not show "submission" as done for a
    flagged result either.
  - handle_review_result's own reward gate
    (is_reward_eligible_and_valid) -- that was already independently
    correct (reward requires "Success - Original" AND submission_validity
    == "valid"); this fix brings the UNIT-COMPLETION gate into agreement
    with the REWARD gate's own stricter definition, rather than changing
    the reward gate itself.
  - the stage flip to "feedback_tobe_viewed" in
    shared.submission.review_result.handle_review_result, which is
    (correctly) gated on is_submission_complete (completion, the broader
    definition) rather than on strict validity -- a flagged submission
    still lets the student see feedback and the enrollment still shows
    "feedback_tobe_viewed" -> "feedback_viewed" on the next read; it just
    no longer silently completes/advances the unit on its own.
  - a submission's own `result_status`/`status` reporting on the wire
    (shared/profile/sync.py's display corrections) -- those are a
    separate, read-time-only display concern and are unaffected by this
    completion-signal fix.

A student whose submission comes back flagged therefore stays on the
same unit (unit_status remains "In Progress", next_unit_for keeps
reporting the SAME unit as next) until either a resubmission earns a
cleanly-valid result, or some other process explicitly overrides
submission_validity to "valid" for that row.

DEFERRED COMPLETION -- "Reviewed-but-not-yet-Completed" without a
doctype change
-------------------------------------------------------------------------
Product requirement: when a submission is graded and all three completion
signals (video_watched, quiz graded, submission GENUINELY VALID -- see
the bugfix above) become true, the unit must NOT immediately flip to
"Completed" in the same call that processed the grading webhook. The
student should see their feedback first; only once they are actively
back in the app (calling /progress/sync) should the unit actually
complete and the course advance.

This revision deliberately does NOT add a new unit_status Select option
(e.g. "Reviewed") -- no doctype changes were wanted. Instead, every
recompute function below takes a new `allow_complete: bool = True`
parameter:

  - allow_complete=True (the default, used by every existing caller
    that doesn't pass this explicitly, e.g.
    shared/progress/activities.py's submit_video_watched/submit_quiz):
    behaves EXACTLY as before this revision. All three signals met ->
    unit_status = "Completed", completed_at stamped, just_completed may
    be True.

  - allow_complete=False (passed ONLY by
    shared.submission.review_result.handle_review_result at grade time):
    even when all three signals are met, the stored unit_status is left
    at "In Progress" (never silently written as "Completed", and
    completed_at is never stamped) -- the row is left in a state that
    is deliberately indistinguishable, in the stored unit_status column,
    from "still working on it". The REAL signal that every signal is now
    satisfied and the unit is just waiting to be promoted lives entirely
    in the three underlying raw fields (video_watched, quiz_json,
    submission's own valid result) -- nothing new is stored. The return
    dict reports this case as {"status": "In Progress", "just_completed":
    False, "all_signals_met": True} -- the new `all_signals_met` key
    (added to the UnitStatusResult shape, additive, ignored by every
    existing caller that doesn't read it) is what
    shared.profile.sync's promotion step keys off instead of relying
    on unit_status itself.

  - Promotion later (by sync.py, once the student is actively calling
    /progress/sync again) re-invokes recompute with allow_complete=True
    (or simply calls it with the default), which -- since the signals are
    still met -- now legitimately writes "Completed" and completed_at,
    and reports just_completed=True exactly as it always would have.

force_recompute_if_all_signals_met (the next_unit_for self-heal helper)
is updated to match: it calls the by-name recompute with its default
allow_complete=True -- its job is purely to self-heal a row that SHOULD
already show Completed but doesn't (e.g. because of a direct, out-of-band
write to Submission fields), which is a different situation from the
deliberate hold-back review_result.py performs. It is therefore
unaffected by the allow_complete parameter and continues to promote a row
straight to Completed when warranted (and, after this revision's fix, is
subject to the SAME stricter validity requirement via
all_completion_signals_met -- a flagged submission will not self-heal
into "Completed" either).

CONCURRENCY
------------
recompute_unit_status_by_name performs its read, decide, and write all
under a `SELECT ... FOR UPDATE` row lock taken at the top of the
function, releasing it only when the function returns (the lock is held
for the remainder of the current transaction, same as every other locked
read-modify-write in this codebase, e.g. shared/submission/locks.py).
This is what makes just_completed's "exactly one caller sees True for a
given completion" guarantee actually hold under concurrency: two
concurrent callers touching the same Unit Progress row at nearly the same
time (e.g. a video-watch call and the async review_result.py grading
callback landing moments apart) cannot both observe "not yet Completed"
and both independently trigger mark_course_completed / reward logic for
what should be a single, one-time completion event.

recompute_unit_status (the doc-based, in-memory variant used by
activities.py, which is always called from inside a request that is
already about to save the owning ProgramEnrollment document) does not
take its own explicit row lock, because activities.py's call sites
already run under `with_serialization_retry` one level up (via
award_points's callers) for the *document* save, and -- more
importantly -- a brand-new/not-yet-persisted child row mutated purely in
memory has no DB row to lock yet in the general case. Call sites that
need the same just_completed exactly-once guarantee across genuinely
concurrent writers for the *doc-based* path should serialize at the
ProgramEnrollment row level (see shared/submission/locks.py), which
lifecycle.py's submit_artwork already does.

completed_at is cleared back to NULL whenever a row's status moves away
from "Completed" to something else. There is currently no code path that
deliberately regresses a unit out of Completed, but recompute always
re-derives status from the row's three component signals, so if a
submission is ever invalidated/replaced after completion (or, after this
revision's fix, if a previously-"valid" submission's validity is later
corrected to something else), the row could in principle fall back to
"In Progress" -- clearing completed_at in that case keeps the timestamp
from going stale, matching the "recompute fully from source signals on
every call" philosophy already used for unit_status itself.

BUGFIX -- infer_last_activity_type no longer always prefers "quiz":

Previously this function checked is_quiz_graded(row) FIRST,
unconditionally, before ever looking at the submission signal. Since a
quiz can only be graded once per unit (a second attempt raises
CapReached) but a submission can be reattempted and re-graded well after
the quiz was already recorded, "quiz was ever graded" being first in this
precedence chain meant last_activity_type permanently reported "quiz"
for any unit where the quiz happened to be graded before the (possibly
much later) submission grading landed -- masking the more recent
submission event indefinitely. See the function's own docstring below
for the fix and its limits. NOTE: infer_last_activity_type's own
is_submission_valid check (for recency comparison) now inherits this
revision's stricter validity requirement too -- a flagged submission no
longer counts as "valid" there either, so last_activity_type for a unit
whose most recent event is a flagged submission falls through to
reporting "submission" via the plain existence check further down
(`if submission: return "submission"`), not via the validity-gated
recency-preference branch. This is intentional: "last activity was a
submission" is still true and still reported; what changes is only
whether that submission counts as validly completing the unit.

COMPLETED ACTIVITIES (frontend convenience list)
---------------------------------------------------
completed_activities_for_row is a purely additive, read-only derivation
off the exact same three completion signals unit_status is already
computed from (video_watched / is_quiz_graded / is_submission_valid). It
returns which of {"video", "quiz", "submission"} are currently complete
for one Unit Progress row, as a list, so a frontend can show per-activity
done/pending state for "the unit the student is currently on" without
re-deriving that itself from raw fields. It has no effect on unit_status
or course-completion logic, which are untouched and continue to be
computed exactly as before by recompute_unit_status /
recompute_unit_status_by_name (now using the corrected,
validity-gated is_submission_valid throughout). It is unaffected by the
deferred-completion change above: quiz-done state is always reported
from is_quiz_graded directly, regardless of whether the owning unit's
overall unit_status has been allowed to reach "Completed" yet.

BUGFIX (earlier revision) -- stale unit_status / row-not-found handling:
-----------------------------------------------------------------------
Two related production issues motivated earlier changes kept intact here:

1. STALE unit_status NEVER SELF-HEALING: a Unit Progress row's three raw
   completion signals (video_watched, is_quiz_graded, is_submission_valid)
   could all independently become True -- most commonly because
   Submission.submission_validity (or status/result_status) was written
   directly by some caller OTHER than
   shared.submission.review_result.handle_review_result (e.g. a manual/
   ops correction, or a partial write that didn't finish) -- without
   anything ever calling recompute_unit_status_by_name afterward. The
   row's stored unit_status then stays "In Progress" forever, even though
   by recompute's own logic it should already be "Completed". Nothing
   previously re-checked this on a plain READ (e.g. next_unit_for), so
   the row would never self-correct until some unrelated write happened
   to touch it again.

   FIX: shared.enrollment.unit_rotation.next_unit_for calls
   force_recompute_if_all_signals_met for exactly the row it is about to
   report as "next" (not every row on every call, which would be
   wasteful): if that row's three raw signals are already all satisfied
   but its stored unit_status isn't "Completed" yet, it recomputes right
   there (with allow_complete defaulting to True, so it legitimately
   promotes straight to Completed), so the stored value becomes
   self-correcting on read instead of requiring a console intervention.

2. recompute_unit_status_by_name SILENTLY MASQUERADING "ROW NOT FOUND" AS
   "NOT STARTED": previously, if the SQL lookup inside
   recompute_unit_status_by_name found zero rows for the given name, the
   function returned {"status": "Not Started", "just_completed": False} --
   the EXACT SAME SHAPE a genuinely-existing, never-touched row would
   produce. A caller had no way to distinguish "this row legitimately has
   no activity yet" from "this row name does not resolve to anything at
   all".

   FIX: recompute_unit_status_by_name now raises
   shared.errors.NotFound (with error_code="unit_progress_row_not_found")
   when the row lookup finds nothing, instead of returning a
   look-alike "Not Started" result. Every real caller in this codebase
   (shared/submission/review_result.py::handle_review_result) only ever
   calls this with a `name` it just read from a Unit Progress row that
   demonstrably exists (row["name"]), so this can only ever raise for a
   genuinely stale/invalid name. Console/ad-hoc callers must now catch
   this explicitly rather than silently misreading a not-found as
   "Not Started".
"""

from __future__ import annotations

import json
from typing import Optional, TypedDict

import frappe

from tap_lms.shared.errors import InvalidInput, NotFound
from tap_lms.shared.submission.status import is_submission_complete, is_validity_valid

VALID_UNIT_TYPES = ("program", "event")
UNIT_PROGRESS_CHILD_TABLE = "tabUnit Progress"


class UnitStatusResult(TypedDict, total=False):
    status: str
    just_completed: bool
    # Additive, optional key (not present on every call site's return --
    # existing callers that only read result["status"] / result["just_completed"]
    # are unaffected). True iff this call found all three completion
    # signals (video_watched, quiz graded, submission GENUINELY VALID --
    # see this module's bugfix docstring) satisfied, REGARDLESS of
    # whether allow_complete permitted the write that would make
    # unit_status actually say "Completed". shared.profile.sync's
    # promotion step reads this key to find rows that are "done in
    # substance" but were deliberately held back by review_result.py's
    # allow_complete=False call.
    all_signals_met: bool


def get_or_create_unit_progress_row(parent_doc, learning_unit: str, unit_type: str, table_fieldname: str = "unit_progress"):
    if unit_type not in VALID_UNIT_TYPES:
        raise InvalidInput(f"unit_type must be one of {VALID_UNIT_TYPES}")

    rows = getattr(parent_doc, table_fieldname)
    matches = [r for r in rows if r.learning_unit == learning_unit and r.unit_type == unit_type]
    if len(matches) > 1:
        raise InvalidInput(
            f"data integrity error: multiple Unit Progress rows for "
            f"(learning_unit={learning_unit}, unit_type={unit_type})"
        )
    if matches:
        return matches[0]

    return parent_doc.append(table_fieldname, {
        "learning_unit": learning_unit,
        "unit_type": unit_type,
        "video_watched": 0,
        "submission": None,
        "submission_attempts": 0,
        "quiz_json": None,
        "unit_status": "Not Started",
    })


def find_unit_progress_row_by_name(parent_doc, row_name: str, table_fieldname: str = "unit_progress"):
    """Looks only inside parent_doc's own child table. Use this ONLY when
    parent_doc is known to be the doc that actually owns the row (e.g.
    right after get_or_create_unit_progress_row returned it on the same
    request). For a row that might belong to a different/older enrollment
    than the student's current active one, use
    find_unit_progress_row_by_name_global instead."""
    for row in getattr(parent_doc, table_fieldname):
        if row.name == row_name:
            return row
    return None


def find_unit_progress_row_by_name_global(row_name: str) -> Optional[dict]:
    """Direct, global lookup of a Unit Progress child row by its own
    `name`, independent of which parent (ProgramEnrollment) currently owns
    it or whether that parent is the student's currently-active
    enrollment. A Unit Progress row's `name` is unique across the whole
    child table, so this is always safe and correct, unlike loading "the
    active enrollment" and hoping the row is still there."""
    if not row_name:
        return None
    rows = frappe.db.sql(
        f"""
        SELECT name, parent, unit_type, learning_unit, video_watched,
               quiz_json, submission, submission_attempts, unit_status, modified
        FROM "{UNIT_PROGRESS_CHILD_TABLE}"
        WHERE name = %s
        LIMIT 1
        """,
        (row_name,),
        as_dict=True,
    )
    return rows[0] if rows else None


def find_unit_progress_row_for_submission(submission_name: str) -> Optional[dict]:
    rows = frappe.db.sql(
        f"""
        SELECT name, parent, unit_type, learning_unit, video_watched,
               quiz_json, submission, submission_attempts, unit_status, modified
        FROM "{UNIT_PROGRESS_CHILD_TABLE}"
        WHERE submission = %s
        LIMIT 1
        """,
        (submission_name,),
        as_dict=True,
    )
    return rows[0] if rows else None


def attempt_info_for_submission(submission_name: str) -> tuple[int, int]:
    """The one implementation of "how many attempts has this submission
    used, and how many remain." Resolves the owning Unit Progress row
    directly (via find_unit_progress_row_for_submission), so it works
    correctly even when the submission belongs to a past/inactive
    enrollment -- never search the student's currently active enrollment's
    unit_progress table for this, since a submission outside that scope
    would silently resolve to a wrong (1, cap) instead of its real attempt
    count.

    Callers: tap_app/api/submission.py (list_submissions, get_submission)
    and shared/profile/sync.py (get_sync_payload, get_last_submission_payload)
    should all call this instead of maintaining their own copy.
    """
    from tap_lms.shared.progress.rewards import max_submission_attempts

    cap = max_submission_attempts()
    row = find_unit_progress_row_for_submission(submission_name)
    if not row:
        return 1, 0
    attempts = row.get("submission_attempts") or 0
    return attempts, max(cap - attempts, 0)


def is_quiz_graded(row) -> bool:
    quiz = row.quiz_json if hasattr(row, "quiz_json") else row.get("quiz_json")
    if isinstance(quiz, str):
        try:
            quiz = json.loads(quiz)
        except (TypeError, ValueError):
            quiz = None
    return bool(quiz and isinstance(quiz, dict) and quiz.get("graded"))


def is_submission_valid(row) -> bool:
    """True iff this row's linked Submission counts toward unit completion.

    BUGFIX (this revision): previously this only checked
    `sub.status == "Completed" and is_submission_complete(sub.result_status)`
    -- which treats "Success - Flagged" as sufficient, same as a clean
    "Success - Original". That is the correct definition for
    is_submission_complete's OWN stated purpose (completion/attempt-cap
    bookkeeping), but it is the WRONG gate for "has this unit genuinely
    finished and earned advancement to the next one" -- a flagged result
    means a review concern was raised and should not, by itself, silently
    complete the unit or advance the course.

    This now ALSO requires shared.submission.status.is_validity_valid(
    sub.submission_validity) -- i.e. the submission's own
    submission_validity field must say "valid" (case-insensitive, via
    is_validity_valid), not merely have a "complete" result_status. A
    "Success - Flagged" submission, or a "Success - Original" submission
    whose submission_validity is nonetheless "invalid"/blank/None, no
    longer satisfies this check.

    This is the one function every completion-signal computation in this
    module (all_completion_signals_met, recompute_unit_status,
    recompute_unit_status_by_name) and completed_activities_for_row relies
    on for the submission leg -- fixing it here fixes all of them
    consistently in one place, exactly as this module's own design
    intends (recompute* and completed_activities_for_row never re-inline
    this condition themselves).
    """
    submission = row.submission if hasattr(row, "submission") else row.get("submission")
    if not submission:
        return False
    sub = frappe.db.get_value(
        "Submission", submission, ["status", "result_status", "submission_validity"], as_dict=True
    )
    if not sub:
        return False
    return (
        sub.status == "Completed"
        and is_submission_complete(sub.result_status)
        and is_validity_valid(sub.submission_validity)
    )


def completed_activities_for_row(row) -> list[str]:
    """Returns which of the three per-unit activity signals
    (video/quiz/submission) are currently COMPLETE for this Unit Progress
    row, as a list of strings drawn from {"video", "quiz", "submission"},
    in that fixed order. Purely additive, read-only derivation off the
    exact same three signals unit_status is already computed from
    (recompute_unit_status / recompute_unit_status_by_name) -- no new
    field, no new write path.

    - "video": row.video_watched is truthy.
    - "quiz": is_quiz_graded(row) is True (the quiz has been graded for
      this unit -- quiz is one-shot per unit, so "graded" and "complete"
      are the same thing here). This is reported independently of the
      deferred-completion hold-back above: a graded quiz shows as done
      here the instant it's graded, exactly as before -- only the
      row's overall unit_status's move to "Completed" is ever deferred,
      never this per-signal list.
    - "submission": is_submission_valid(row) is True (the linked
      Submission exists, is Completed, its result_status counts as
      complete, AND its submission_validity independently says "valid" --
      see is_submission_valid's own docstring for this revision's fix). A
      flagged submission will NOT show "submission" as done here anymore,
      consistent with it not completing the unit either.

    Accepts either a Frappe Document child row (attribute access) or a
    plain dict (e.g. a frappe.db.sql(as_dict=True) row) -- same dual-shape
    support as infer_last_activity_type below, since both shapes are fed
    into this function by its callers (shared/profile/sync.py's live doc
    rows for the "current unit" case).

    This is purely a frontend-facing convenience list ("what's done for
    this unit") and has no effect on unit_status / course completion
    logic, which continue to be computed exactly as before by
    recompute_unit_status / recompute_unit_status_by_name.
    """
    video_watched = row.video_watched if hasattr(row, "video_watched") else row.get("video_watched")

    completed: list[str] = []
    if video_watched:
        completed.append("video")
    if is_quiz_graded(row):
        completed.append("quiz")
    if is_submission_valid(row):
        completed.append("submission")
    return completed


def all_completion_signals_met(row) -> bool:
    """True iff video_watched AND is_quiz_graded AND is_submission_valid
    are all True for this row (accepts either a Frappe child-row object or
    a plain dict, same dual-shape support as completed_activities_for_row
    above). This is exactly recompute's own "should this unit be
    Completed" predicate, pulled out as its own named function so
    force_recompute_if_all_signals_met (below), the deferred-completion
    check in recompute_unit_status_by_name / recompute_unit_status, and
    shared.profile.sync's promotion step all share one definition instead
    of independently-maintained copies of the same `and` chain.

    Inherits this revision's is_submission_valid fix automatically (it is
    the single function this predicate delegates the submission leg to):
    a flagged submission no longer satisfies this, so a unit cannot be
    marked all-signals-met, cannot be promoted to "Completed", and cannot
    advance the course, purely on the strength of a flagged result.
    """
    video_watched = row.video_watched if hasattr(row, "video_watched") else row.get("video_watched")
    return bool(video_watched) and is_quiz_graded(row) and is_submission_valid(row)


def force_recompute_if_all_signals_met(row_name: str, current_unit_status: str) -> str:
    """Defensive, read-path self-heal: if `current_unit_status` (the
    caller's already-known, possibly-stale value for this row) is not
    already "Completed", but a fresh re-check of the row's three raw
    completion signals shows they are now ALL satisfied (per
    all_completion_signals_met, which after this revision requires
    genuine submission validity, not merely "complete"), this calls
    recompute_unit_status_by_name(row_name) (with its default
    allow_complete=True, so a genuinely-met row is legitimately promoted
    straight to "Completed" here) to bring the stored unit_status back in
    line with reality, and returns the resulting, corrected status
    string. Otherwise returns current_unit_status unchanged, with NO
    extra DB write or lock taken -- the common case (a row that is
    genuinely not yet complete, or is already correctly marked Completed)
    costs nothing beyond this function's own read.

    This exists because nothing previously re-validated a row's stored
    unit_status against its own underlying signals on a plain read path
    (e.g. shared.enrollment.unit_rotation.next_unit_for) -- a row left
    stale by, say, a direct write to Submission.submission_validity that
    bypassed shared.submission.review_result.handle_review_result would
    otherwise stay stuck at "In Progress" forever, with no code path ever
    noticing the signals had all become true, until some unrelated write
    happened to touch the row again.

    This is deliberately a DIFFERENT situation from the deferred-
    completion hold-back (allow_complete=False) that
    shared.submission.review_result.handle_review_result uses at grade
    time: that hold-back is a deliberate, one-call choice to not complete
    the unit in the exact same request that just graded it, so the
    student can see feedback first. By the time ANY separate, later call
    (this self-heal included) observes the signals are met, that purpose
    has already been served -- there is no reason for THIS function to
    also hold back, so it keeps its original, simpler behavior of
    promoting straight to Completed when warranted.

    Deliberately narrow in scope: this does ONE fresh signal check (via
    find_unit_progress_row_by_name_global, a lightweight direct SQL read,
    not a full doc load) and, only if warranted, ONE call to
    recompute_unit_status_by_name -- it is not a general "rescan every
    row" sweep, and callers should use it only for the one row they are
    about to report as authoritative (see
    shared.enrollment.unit_rotation.next_unit_for's own call site), not
    in a loop over every row on every read.

    Swallows (logs and ignores) any error raised by the fresh row lookup
    or by recompute_unit_status_by_name itself -- including the
    NotFound this module's recompute_unit_status_by_name raises for a
    row name that no longer resolves to anything -- because this helper
    is a best-effort self-heal running on an ordinary READ path
    (next_unit_for), and a reporting/consistency hiccup here must never
    turn a read into a 500. If the self-heal fails for any reason, this
    simply falls back to current_unit_status, i.e. exactly the behavior
    before this revision.
    """
    if current_unit_status == "Completed":
        return current_unit_status

    try:
        fresh = find_unit_progress_row_by_name_global(row_name)
        if not fresh:
            return current_unit_status
        if not all_completion_signals_met(fresh):
            return current_unit_status
        result = recompute_unit_status_by_name(row_name)
        return result["status"]
    except Exception:
        frappe.logger().warning(
            f"force_recompute_if_all_signals_met: self-heal recompute failed "
            f"for unit_progress_row_name={row_name!r}; falling back to the "
            f"previously-stored unit_status={current_unit_status!r}",
            exc_info=True,
        )
        return current_unit_status


def recompute_unit_status_by_name(unit_progress_row_name: str, allow_complete: bool = True) -> UnitStatusResult:
    """Returns {"status": <resulting unit_status string>, "just_completed":
    <bool>, "all_signals_met": <bool>} -- just_completed is True iff THIS
    call is what flipped the row from a non-"Completed" status to
    "Completed" (see module docstring). The resulting status string is
    preserved under the "status" key; callers that only need the string
    read result["status"].

    all_signals_met (and therefore any eventual "Completed" write this
    function performs) now requires the submission leg to be GENUINELY
    VALID, not merely "complete" -- see this module's bugfix docstring
    and is_submission_valid's own docstring. A submission graded
    "Success - Flagged" no longer satisfies this, so a unit linked only
    to a flagged submission stays at "In Progress" regardless of
    allow_complete.

    allow_complete (default True, matching every behavior before the
    deferred-completion feature was introduced): when False, this
    function still fully evaluates all three completion signals and
    reports all_signals_met accurately, but will NEVER itself write
    "Completed" to unit_status or stamp completed_at, even if every
    signal says it should. In that case the stored status is left (or
    set) to "In Progress" instead, and just_completed is always False.
    Pass allow_complete=False ONLY from a call site that deliberately
    wants to defer the real completion to a later call -- currently, only
    shared.submission.review_result.handle_review_result at grade time
    (see module docstring, "DEFERRED COMPLETION"). Every other caller
    should omit this parameter (or pass True explicitly) to get the
    original, immediate-completion behavior.

    The whole read-decide-write sequence happens under a
    `SELECT ... FOR UPDATE` row lock taken at the top of this function --
    see module docstring's concurrency section for why this is required
    for just_completed's exactly-once guarantee to actually hold.

    Raises shared.errors.NotFound (error_code="unit_progress_row_not_found")
    if unit_progress_row_name does not resolve to any existing row. Every
    real production caller (handle_review_result, and this module's own
    force_recompute_if_all_signals_met) only ever calls this with a name
    it just read off an existing row, so this can only fire for a
    genuinely stale/invalid name. Ad-hoc/console callers must catch
    NotFound explicitly.
    """
    row = frappe.db.sql(
        f"""
        SELECT video_watched, quiz_json, submission, unit_status, completed_at
        FROM "{UNIT_PROGRESS_CHILD_TABLE}"
        WHERE name = %s
        LIMIT 1
        FOR UPDATE
        """,
        (unit_progress_row_name,),
        as_dict=True,
    )
    if not row:
        raise NotFound(
            f"Unit Progress row {unit_progress_row_name!r} does not exist "
            f"(it may have been renamed/replaced by a parent-document save, "
            f"or the name was never valid) -- cannot recompute its status",
            error_code="unit_progress_row_not_found",
        )
    row = row[0]

    old_status = row.unit_status
    quiz_graded = is_quiz_graded(row)
    submission_valid = is_submission_valid(row)
    any_touch = bool(row.video_watched) or quiz_graded or bool(row.submission)
    all_signals_met = bool(row.video_watched) and quiz_graded and submission_valid

    new_status = row.unit_status
    set_completed_at = False
    clear_completed_at = False

    if all_signals_met:
        if allow_complete:
            new_status = "Completed"
            if not row.completed_at:
                set_completed_at = True
        else:
            # Deliberately held back: every signal says "done", but this
            # call site (review_result.py at grade time) does not want
            # the unit to actually complete yet. Report the real status
            # as "In Progress" (never silently write "Completed") so the
            # student sees their feedback before the unit -- and any
            # course-advance side effects gated on just_completed --
            # moves on. The caller reads all_signals_met to know a later
            # promotion call is warranted.
            new_status = "In Progress"
    elif any_touch and row.unit_status == "Not Started":
        new_status = "In Progress"

    # If the row had previously been marked Completed but one of its
    # three component signals is no longer satisfied (e.g. a submission
    # was invalidated/replaced after completion, or its validity was
    # corrected after the fact), the row regresses out of Completed --
    # clear the now-stale completed_at rather than leaving a timestamp
    # that no longer reflects reality.
    if old_status == "Completed" and new_status != "Completed" and row.completed_at:
        clear_completed_at = True

    if new_status != row.unit_status or set_completed_at or clear_completed_at:
        if set_completed_at:
            frappe.db.sql(
                f"""
                UPDATE "{UNIT_PROGRESS_CHILD_TABLE}"
                SET unit_status = %s, completed_at = NOW(), modified = NOW()
                WHERE name = %s
                """,
                (new_status, unit_progress_row_name),
            )
        elif clear_completed_at:
            frappe.db.sql(
                f"""
                UPDATE "{UNIT_PROGRESS_CHILD_TABLE}"
                SET unit_status = %s, completed_at = NULL, modified = NOW()
                WHERE name = %s
                """,
                (new_status, unit_progress_row_name),
            )
        else:
            frappe.db.sql(
                f"""
                UPDATE "{UNIT_PROGRESS_CHILD_TABLE}"
                SET unit_status = %s, modified = NOW()
                WHERE name = %s
                """,
                (new_status, unit_progress_row_name),
            )

    just_completed = (old_status != "Completed") and (new_status == "Completed")
    return {"status": new_status, "just_completed": just_completed, "all_signals_met": all_signals_met}


def recompute_unit_status(row, allow_complete: bool = True) -> UnitStatusResult:
    """Doc-based variant: mutates the live, in-memory child row object --
    the caller is responsible for saving the parent doc. Returns
    {"status": ..., "just_completed": ..., "all_signals_met": ...} -- see
    module docstring and recompute_unit_status_by_name's docstring above
    for the exact meaning of just_completed and the allow_complete /
    all_signals_met behavior, and for this revision's fix requiring
    genuine submission validity (not merely "complete") for the
    submission leg of all_signals_met.

    allow_complete defaults to True, matching every caller's behavior
    before the deferred-completion feature was introduced
    (shared/progress/activities.py's submit_video_watched and submit_quiz
    both call this with no explicit value). Pass allow_complete=False
    only from a call site that deliberately wants to hold back
    completion -- no current doc-based caller needs to; the
    deferred-completion call site (review_result.py) uses the by-name
    variant, not this one, since it operates on a submission's owning row
    by name, not on an already-loaded parent document.

    Mirrors recompute_unit_status_by_name's completed_at-clearing
    behavior for consistency -- a row that regresses out of Completed in
    memory (a component signal became invalid before save) has its
    completed_at cleared here too, rather than only in the by-name
    variant.
    """
    old_status = row.unit_status
    quiz_graded = is_quiz_graded(row)
    submission_valid = is_submission_valid(row)
    any_touch = bool(row.video_watched) or quiz_graded or bool(row.submission)
    all_signals_met = bool(row.video_watched) and quiz_graded and submission_valid

    if all_signals_met:
        if allow_complete:
            row.unit_status = "Completed"
            if not row.completed_at:
                row.completed_at = frappe.utils.now_datetime()
        else:
            row.unit_status = "In Progress"
    elif any_touch and row.unit_status == "Not Started":
        row.unit_status = "In Progress"

    if old_status == "Completed" and row.unit_status != "Completed" and row.completed_at:
        row.completed_at = None

    just_completed = (old_status != "Completed") and (row.unit_status == "Completed")
    return {"status": row.unit_status, "just_completed": just_completed, "all_signals_met": all_signals_met}


def infer_last_activity_type(row) -> Optional[str]:
    """Reports the most recently updated of the three possible per-unit
    activity signals (video, quiz, submission).

    BUGFIX: previously this always returned "quiz" whenever the quiz had
    ever been graded, with no regard for whether a submission was graded
    more recently. Quiz is one-shot per unit (CapReached on a second
    attempt), but a submission can be reattempted and re-graded well after
    the quiz, so "quiz was ever graded" being permanently first in this
    precedence chain meant a student whose submission was graded after
    their quiz would show last_activity_type: "quiz" forever, masking the
    more recent submission event.

    Unit Progress rows carry no per-signal timestamp of their own
    (video_watched/quiz_json/submission are plain boolean/pointer fields
    with no "when"), so a fully exact chronological ordering across all
    three signals isn't representable without a schema change, which is
    out of scope here. What IS representable with existing fields:
    comparing the linked Submission's own `modified` timestamp (bumped on
    every grading-pipeline update -- see shared/submission/review_result.py)
    against this Unit Progress row's own `modified` timestamp. If the
    submission is valid/graded (is_submission_valid -- after this
    revision's fix, this means GENUINELY valid, not merely "complete") and
    its own `modified` is at or after this row's `modified`, the
    submission is reported as more recent than quiz -- this directly fixes
    the reported, concrete case (grading landing after the quiz was
    already recorded) without claiming perfect fidelity for every
    conceivable interleaving.

    NOTE (this revision): because is_submission_valid now requires
    genuine validity, a FLAGGED submission no longer qualifies for this
    recency-preference branch. It still falls through to the plain
    existence check later in this function (`if submission: return
    "submission"`), so "last activity was a submission" is still reported
    correctly for a flagged result -- what changes is only that a flagged
    submission can no longer win a tie-break against a quiz graded
    earlier the same way a genuinely valid one would (the validity-gated
    branch is specifically about preferring a *valid* submission's
    recency over "quiz was ever graded"; a flagged submission falls back
    to the simpler, order-independent precedence below instead).

    Accepts either a Frappe Document child row (attribute access, with
    row.modified present as a live field) or a plain dict such as the
    ones find_unit_progress_row_for_submission /
    find_unit_progress_row_by_name_global return (which also select
    `modified` -- see those functions above) -- both call sites that feed
    rows into this function rely on one or the other shape.

    Precedence is otherwise unchanged from before: quiz, then submission,
    then video, for whichever case the submission-recency check above
    doesn't resolve (e.g. no submission at all, or a submission that
    exists but isn't yet validly graded).
    """
    quiz_graded = is_quiz_graded(row)
    submission = row.submission if hasattr(row, "submission") else row.get("submission")
    video_watched = row.video_watched if hasattr(row, "video_watched") else row.get("video_watched")

    if submission and is_submission_valid(row):
        row_modified = row.modified if hasattr(row, "modified") else row.get("modified")
        sub_modified = frappe.db.get_value("Submission", submission, "modified")
        if not row_modified or (sub_modified and sub_modified >= row_modified):
            return "submission"

    if quiz_graded:
        return "quiz"
    if submission:
        return "submission"
    if video_watched:
        return "video"
    return None


def resolve_current_unit_for_track(parent_doc, unit_type: str, table_fieldname: str = "unit_progress", fallback_resolver=None):
    rows = getattr(parent_doc, table_fieldname)
    candidates = [r for r in rows if r.unit_type == unit_type and r.unit_status != "Completed"]
    if candidates:
        candidates.sort(key=lambda r: r.idx, reverse=True)
        return candidates[0].learning_unit
    if fallback_resolver:
        return fallback_resolver(parent_doc)
    return None


def resolve_last_activity_type_for_track(parent_doc, unit_type: str, table_fieldname: str = "unit_progress") -> Optional[str]:
    """Reads last_activity_type straight off parent_doc's own child table.
    SAFE for unit_type == "program": now that
    shared.enrollment.enrollment.create_enrollment guarantees exactly one
    ProgramEnrollment per (student, course_level) for life, a program-context
    row always lives on that one, lifelong doc, which is exactly what
    get_active_program_enrollment loads.

    NOT safe for unit_type == "event" in general -- an event's Unit Progress
    row is not guaranteed to live on the currently-active enrollment. Use
    resolve_last_activity_type(..., unit_type="event", event_id=...) for
    that case instead; it resolves the row the same way
    shared.events.enrollment.is_enrolled does.
    """
    rows = [r for r in getattr(parent_doc, table_fieldname) if r.unit_type == unit_type]
    if not rows:
        return None
    rows.sort(key=lambda r: r.idx, reverse=True)
    return infer_last_activity_type(rows[0])


def resolve_last_activity_type(student_id: str, program_enrollment_doc, unit_type: str,
                                event_id: str | None = None, table_fieldname: str = "unit_progress") -> Optional[str]:
    """
    The one correct entrypoint for "what did this student last do",
    covering BOTH tracks:

    - unit_type == "program": delegates to resolve_last_activity_type_for_track
      on program_enrollment_doc's own unit_progress table. Safe because a
      program-context row always lives on the student's one, lifelong
      ProgramEnrollment (see that function's docstring).

    - unit_type == "event": program_enrollment_doc.unit_progress is NOT a
      safe source -- an event's Unit Progress row can live on a
      ProgramEnrollment that is no longer the student's active one (see
      shared/progress/activities.py's _resolve_event_unit_progress_row
      docstring for the full reasoning). This branch instead resolves
      the row exactly the way shared.events.enrollment.is_enrolled does:
      find the student's Student Event Enrollment row for event_id, take
      its stored unit_progress pointer, and resolve that globally via
      find_unit_progress_row_by_name_global. event_id is required here.

    Returns None if there is no row yet for that track (student hasn't
    started), not an error -- "no activity yet" is a valid, common state.
    """
    if unit_type not in VALID_UNIT_TYPES:
        raise InvalidInput(f"unit_type must be one of {VALID_UNIT_TYPES}")

    if unit_type == "program":
        return resolve_last_activity_type_for_track(program_enrollment_doc, "program", table_fieldname)

    if not event_id:
        raise InvalidInput("event_id is required to resolve last_activity_type for unit_type='event'")

    event_row = frappe.db.sql(
        """
        SELECT unit_progress
          FROM "tabStudent Event Enrollment"
         WHERE parent = %(student_id)s AND event = %(event_id)s
         ORDER BY idx DESC
         LIMIT 1
        """,
        {"student_id": student_id, "event_id": event_id},
        as_dict=True,
    )
    if not event_row or not event_row[0].get("unit_progress"):
        return None

    up_row = find_unit_progress_row_by_name_global(event_row[0]["unit_progress"])
    if not up_row:
        return None

    return infer_last_activity_type(up_row)