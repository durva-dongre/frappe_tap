"""
shared/progress/rewards.py

Points/gems ledger helpers plus accessors for the reward schedule on the
shared settings singleton. Deliberately doctype-light: these functions
award against whatever enrollment-shaped row is handed to them (by name),
using direct SQL increments rather than load-mutate-save, so concurrent
awards never clobber each other and no full document load is needed on
the hot path.

Gem-award policy: nothing in this module auto-awards gems on video/quiz.
The one place gems are awarded in this codebase is the feedback-review
path (shared/submission/review_result.py), which calls
award_gems_for_submission once per submission the moment its review comes
back valid for the first time. Keeping that trigger in one call site makes
"where do gems come from" auditable at a glance.

SINGLETON-DEFAULT GAP
----------------------
Every reward-amount accessor below falls back to a hardcoded default
instead of returning whatever Shared Settings reads back, because Shared
Settings is a Frappe Singleton ("issingle": 1): a field's `"default"` in
the doctype JSON only applies on save -- it does not retroactively
backfill a Singleton row that was never re-saved after the field was
added to the schema. On a site where the Singleton predates one of these
fields (or predates the whole doctype) and has never been opened and
saved once since, frappe.get_single(...).<field> reads back as None, not
the schema default.

This fallback is load-bearing, not cosmetic: award_points_by_name(name,
None) feeds directly into "SET points = COALESCE(points,0) + %s" with
amount=None, and Postgres NULL arithmetic sets the row's points/gems
column to NULL outright -- COALESCE only protects the LEFT side of the +,
never the right. Returning a sane int here is what keeps that arithmetic
safe; it is not optional defensive styling.

max_submissions_per_week() follows this exact same pattern: it is the
weekly submission cap (shared/submission/lifecycle.py::submit_artwork
checks ProgramEnrollment.submission_this_week against it before accepting
a new attempt, raising CapReached/CONFLICT if the cap is already reached).
Its fallback (1000) mirrors Shared Settings.max_submissions_per_week's own
doctype-JSON default exactly, for the same "singleton never re-saved"
reason as every other accessor in this file.

The permanent fix for the underlying gap is a migration patch that
force-saves the Shared Settings singleton once after any doctype field
addition (so defaults are actually persisted into tabSingles) -- see
shared/config/secrets_cache.py's get_magic_link_ttl for the equivalent gap
and its own fallback on that side. These fallbacks are defense in depth
underneath that migration, not a replacement for it: a site that has
correctly saved its Shared Settings at least once will never exercise
them; one that hasn't gets the documented default behavior instead of a
silently corrupted points/gems column.

LAST_ACTIVITY_AT POLICY (REVISED)
------------------------------------
award_points() and award_points_by_name() take an explicit bump_activity
flag controlling whether the call also advances last_activity_at to now()
as part of the same update, alongside the points delta.

PREVIOUS POLICY (no longer in effect -- kept here, struck through in
spirit, as a record of what changed and why): video/quiz activity used to
pass bump_activity=False, with the stated goal of keeping
last_activity_at -- and therefore /progress/sync's own "has anything
changed" check -- advancing only on a SUBMISSION update, so a plain video
watch or quiz attempt would not make sync report changed: true for
"the submission-related fields it was never meant to signal."

THE BUG THAT POLICY CAUSED: shared/profile/sync.py::get_sync_payload uses
last_activity_at for ONE THING ONLY -- deciding whether to send ANY of
points, gems, current_learning_unit, completed_activities, or
last_activity_type back to the client at all (the "changed" gate). It is
not a submission-only signal; it is sync's entire "is there anything new
to report" switch. Because video/quiz never bumped it, a client that
synced right after watching a video or finishing a quiz (e.g. a page
refresh) would get back {"changed": false, "updated_at": 0} -- hiding the
very activity that just happened. Since there is no other route that
reports completed_activities (submission.list/get are submission-only
reads), the client had no way to learn "the video/quiz is already done"
and would let the student redo it. For quiz specifically this led to a
hard dead end: quiz grading is one-shot (a second graded submission raises
CapReached, a 409), so "just do it again" -- the only recovery a client
had for the video case -- doesn't even work for quiz.

CURRENT POLICY: every caller now passes bump_activity=True on the call
that actually records a genuine state change for this activity:
  - shared/progress/activities.py (submit_video_watched, submit_quiz):
    bump_activity=True on the one award_points call made when a FRESH
    activity is recorded (first watch; first grading). A true repeat
    (already-watched video; already-graded quiz, now replayed via its own
    repeat path rather than re-graded) does not call award_points again at
    all, so there is nothing to bump redundantly.
  - shared/submission/lifecycle.py (submit_artwork): unchanged,
    bump_activity=True on every successful attempt (first or reattempt) --
    see that module's Decision D docstring.
  - shared/submission/review_result.py: unchanged, continues to bump
    last_activity_at directly via frappe.db.set_value on its own
    reward/completion branches.

With this change, video, quiz, and submission activity all agree: "this
unit's progress state changed in a way the student should see reflected"
is exactly the condition that advances last_activity_at, and therefore
exactly the condition that makes /progress/sync report something new.
There is no remaining caller that relies on video/quiz NOT bumping this
clock -- the original concern (submission-field false positives) does not
apply, since completed_activities/current_learning_unit are meant to
reflect video/quiz activity, not just submissions.

award_points_by_name's bump_activity parameter has always existed with
this meaning; award_points (the doc-mutating variant) carries the same
parameter for parity. Both default to True for any future caller that
doesn't pass it explicitly -- every caller in this codebase now passes it
explicitly regardless; see above for the full list.
"""

from __future__ import annotations

import frappe

from tap_lms.shared.config.settings_cache import get_shared_settings
from tap_lms.shared.enrollment.active_batch import PROGRAM_ENROLLMENT_TABLE

# Hardcoded fallbacks, used ONLY when the Shared Settings singleton has never
# been saved since a field was added (see module docstring). These mirror
# each field's own doctype-JSON "default" exactly, so a site that HAS saved
# its settings at least once behaves identically whether or not this
# fallback path is ever exercised.
_DEFAULT_POINTS_VIDEO_COMPLETE = 10
_DEFAULT_POINTS_PER_CORRECT_ANSWER = 1
_DEFAULT_POINTS_SUBMISSION_FIRST_ATTEMPT = 25
_DEFAULT_POINTS_SUBMISSION_REVIEW_VALID = 10
_DEFAULT_GEMS_SUBMISSION_REVIEW_VALID = 1
_DEFAULT_MAX_SUBMISSION_ATTEMPTS = 2
_DEFAULT_MAX_SUBMISSIONS_PER_WEEK = 1000


def award_points_by_name(program_enrollment_name: str, amount: int, bump_activity: bool = True) -> int:
    if bump_activity:
        row = frappe.db.sql(
            f"""
            UPDATE "{PROGRAM_ENROLLMENT_TABLE}"
            SET points = COALESCE(points, 0) + %s,
                last_activity_at = NOW(),
                modified = NOW()
            WHERE name = %s
            RETURNING points
            """,
            (amount, program_enrollment_name),
        )
    else:
        row = frappe.db.sql(
            f"""
            UPDATE "{PROGRAM_ENROLLMENT_TABLE}"
            SET points = COALESCE(points, 0) + %s,
                modified = NOW()
            WHERE name = %s
            RETURNING points
            """,
            (amount, program_enrollment_name),
        )
    if not row:
        frappe.throw(f"ProgramEnrollment {program_enrollment_name} not found")
    return row[0][0]


def award_gems_by_name(program_enrollment_name: str, amount: int) -> int:
    row = frappe.db.sql(
        f"""
        UPDATE "{PROGRAM_ENROLLMENT_TABLE}"
        SET gems = COALESCE(gems, 0) + %s,
            modified = NOW()
        WHERE name = %s
        RETURNING gems
        """,
        (amount, program_enrollment_name),
    )
    if not row:
        frappe.throw(f"ProgramEnrollment {program_enrollment_name} not found")
    return row[0][0]


def award_points(enrollment_doc, amount: int, bump_activity: bool = True) -> int:
    """Adds `amount` (may be 0) to enrollment_doc.points, in memory --
    caller is responsible for saving the doc, exactly as before.

    bump_activity controls whether enrollment_doc.last_activity_at is also
    advanced to now(), in memory, as part of this same call. See module
    docstring ("LAST_ACTIVITY_AT POLICY (REVISED)") for the full current
    policy and the bug that motivated it:

      - bump_activity=True: last_activity_at is always bumped, even when
        amount is 0 (e.g. a submission reattempt that earns no points
        must still advance last_activity_at so sync's changed-detection
        sees it). This is now the policy for every caller that records a
        genuine, fresh activity -- video watched, quiz graded, or a
        submission attempt (first or reattempt).
      - bump_activity=False: points are still added, but last_activity_at
        is left untouched. No current caller in this codebase passes
        False -- it remains available for a future caller that genuinely
        wants a silent point adjustment with no effect on sync's
        changed-detection (e.g. a manual admin correction), but is not
        used by the video/quiz/submission activity paths anymore.

    Defaults to True to match the current policy for any caller that
    doesn't pass this explicitly.
    """
    if amount:
        enrollment_doc.points = (enrollment_doc.points or 0) + amount
    if bump_activity:
        enrollment_doc.last_activity_at = frappe.utils.now_datetime()
    return enrollment_doc.points


def award_gems(enrollment_doc, amount: int) -> int:
    if amount:
        enrollment_doc.gems = (enrollment_doc.gems or 0) + amount
    return enrollment_doc.gems


def points_for_video() -> int:
    val = get_shared_settings().points_video_complete
    return val if val is not None else _DEFAULT_POINTS_VIDEO_COMPLETE


def points_per_quiz_correct() -> int:
    val = get_shared_settings().points_per_correct_answer
    return val if val is not None else _DEFAULT_POINTS_PER_CORRECT_ANSWER


def points_for_submission_first_attempt() -> int:
    val = get_shared_settings().points_submission_first_attempt
    return val if val is not None else _DEFAULT_POINTS_SUBMISSION_FIRST_ATTEMPT


def points_for_submission_review_valid() -> int:
    val = get_shared_settings().points_submission_review_valid
    return val if val is not None else _DEFAULT_POINTS_SUBMISSION_REVIEW_VALID


def gems_for_submission_review_valid() -> int:
    """gems_submission_review_valid is a real field on Shared Settings
    (tap_lms/doctype/shared_settings/shared_settings.json). Reads it
    directly, falling back to the documented default of 1 only if the
    singleton has never been saved since the field was added (see module
    docstring) -- this is defense in depth, not a replacement for actually
    saving Shared Settings once post-deploy."""
    val = get_shared_settings().gems_submission_review_valid
    return val if val is not None else _DEFAULT_GEMS_SUBMISSION_REVIEW_VALID


def max_submission_attempts() -> int:
    val = get_shared_settings().max_submission_attempts
    return val if val is not None else _DEFAULT_MAX_SUBMISSION_ATTEMPTS


def max_submissions_per_week() -> int:
    """Weekly cap on graded submission reviews per student, program
    context only (Shared Settings.max_submissions_per_week). Checked by
    shared/submission/lifecycle.py::submit_artwork against
    ProgramEnrollment.submission_this_week before accepting a new attempt
    -- a student at or over this cap is rejected with CapReached
    (CONFLICT), the same error used for the existing per-assignment
    attempt cap, but this is a separate, weekly, cross-assignment cap.
    Falls back to the documented default (1000 -- deliberately high, so
    the cap is a practical no-op until an operator lowers it) only if the
    singleton has never been saved since this field was added -- same
    "singleton never re-saved" reasoning as every other accessor in this
    module; see module docstring.

    NOTE: this cap is checked at SUBMIT time against a counter
    (submission_this_week) that is only incremented at GRADE time (see
    shared/submission/review_result.py). Because grading is asynchronous,
    rapid resubmission before earlier attempts finish grading can submit
    past this cap before the counter catches up -- the cap is a practical
    deterrent, not a hard guarantee against burst submission. This is a
    known, accepted limitation of checking a counter that free-runs ahead
    of its own increment site; tightening it (e.g. counting in-flight
    Pending/Processing submissions too) is a deliberate follow-up, not
    done here.
    """
    val = get_shared_settings().max_submissions_per_week
    return val if val is not None else _DEFAULT_MAX_SUBMISSIONS_PER_WEEK