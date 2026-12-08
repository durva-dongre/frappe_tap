"""
shared/submission/status.py

Closed-value helpers for a Submission doctype's own status/result_status
fields. Kept framework-free (no frappe import) so it can be unit tested and
reused by any app with the same Select option strings on its Submission
doctype (status: Pending/Processing/Completed/Failed, result_status:
Pending/Success - Original/Success - Flagged/Failed).

Two distinct eligibility definitions live here, and they are NOT the same
set of result statuses:

- is_submission_complete: whether the submission counts toward unit/track
  completion. Both "Success - Original" and "Success - Flagged" qualify --
  a flagged submission is still a completed, scored submission, not a
  failure, for the purpose of "did the student finish this unit."

- is_reward_eligible: whether the submission earns the review-valid points
  and gem. Only "Success - Original" qualifies. A flagged submission is
  deliberately excluded from reward even though it's complete -- this is
  the single gate used by the gem/point award path, kept as the one place
  that definition lives.

Call the one that matches what you're deciding. Do not use either name to
answer the other question.

ADDITIVE -- is_validity_valid and is_reward_eligible_and_valid below are
predicates that do not modify is_reward_eligible or is_submission_complete
in any way -- every existing caller of those two functions
(shared/profile/sync.py, shared/progress/unit_progress.py,
shared/internal/magic_link.py) keeps behaving exactly as before.

DISPLAY-CORRECTION HELPERS (this revision)
---------------------------------------------
is_invalid_validity, display_result_status, and display_submission_status
are new, read-time-only helpers. They never write back to the Submission
doctype -- they exist solely for callers that are about to SEND submission
data out (e.g. shared/profile/sync.py's _build_submission_block) and want
to correct two known display inconsistencies at that single point:

  1. submission_validity being "invalid" is sometimes stored with
     inconsistent casing ("Invalid", "invalid", "INVALID"). The existing
     is_validity_valid() only ever recognizes the literal 'valid' string
     and is NOT a safe way to detect "invalid" (it also returns False for
     '', None, or any other unrecognized value). is_invalid_validity()
     is the explicit, case-insensitive counterpart for detecting the
     'invalid' marking itself.

  2. Two doctype-review inconsistencies observed in the wild:
       a. Submission.status sometimes reads "Failed" even though
          result_status shows the submission was actually graded to
          completion (Success - Original / Success - Flagged).
          display_submission_status corrects this for display: "Failed"
          is reported as "Completed" whenever is_submission_complete(
          result_status) is True. Every other combination passes
          through unchanged.
       b. A submission can have result_status = "Success - Original"
          while submission_validity independently says "invalid"
          (case-insensitively). display_result_status corrects this for
          display: in that specific combination, result_status is
          downgraded to "Success - Flagged" when sent out. Every other
          combination (including a genuinely "Failed" result_status, or
          a submission_validity that isn't invalid) passes through
          unchanged.

Neither helper mutates stored data; both are meant to be called at the
point a submission's fields are about to be read and handed to a client.
"""

from __future__ import annotations

SUBMISSION_STATUS_OPTIONS = ("Pending", "Processing", "Completed", "Failed")
RESULT_STATUS_OPTIONS = ("Pending", "Success - Original", "Success - Flagged", "Failed")

COMPLETE_RESULT_STATUSES = ("Success - Original", "Success - Flagged")
REWARD_ELIGIBLE_RESULT_STATUSES = ("Success - Original",)
TERMINAL_STATUSES = ("Completed", "Failed")


def is_submission_complete(result_status: str) -> bool:
    """True iff this result status counts the submission as done for unit/
    track completion purposes. Includes flagged-but-scored submissions."""
    return result_status in COMPLETE_RESULT_STATUSES


def is_reward_eligible(result_status: str) -> bool:
    """True iff this result status earns the submission-review-valid points
    and gem. Only "Success - Original" -- a flagged submission is complete
    but not rewarded. This is the one place that gate is defined; the
    gem/point award path must call this, never is_submission_complete."""
    return result_status in REWARD_ELIGIBLE_RESULT_STATUSES


def is_terminal(status: str) -> bool:
    return status in TERMINAL_STATUSES


def is_validity_valid(submission_validity: str | None) -> bool:
    """Case-insensitive check against Submission.submission_validity.
    Data in the wild can be 'Valid'/'valid'/'Invalid'/'invalid'/''/None --
    only the literal string 'valid' (any case, trimmed) counts. '', None,
    'Invalid' all return False. This is the ONLY place this comparison is
    defined; callers must use this function rather than re-inlining
    .lower() == 'valid' at the call site."""
    return bool(submission_validity) and submission_validity.strip().lower() == "valid"


def is_invalid_validity(submission_validity: str | None) -> bool:
    """Case-insensitive check for an explicitly-invalid submission_validity
    value ('invalid', 'Invalid', 'INVALID', etc, trimmed). This is the
    counterpart to is_validity_valid, and is deliberately NOT the same as
    `not is_validity_valid(x)` -- that would also be True for '', None, or
    any other unrecognized value, none of which should be treated as
    "explicitly marked invalid". Use this function whenever you need to
    detect the 'invalid' marking itself, case-insensitively, as opposed to
    merely "not valid"."""
    return bool(submission_validity) and submission_validity.strip().lower() == "invalid"


def is_reward_eligible_and_valid(result_status: str, submission_validity: str | None) -> bool:
    """The real reward gate for handle_review_result: result_status must
    be reward-eligible (Success - Original) AND submission_validity must
    independently say 'valid' (case-insensitive). Both are required --
    neither alone is sufficient. Does not replace is_reward_eligible
    (still used elsewhere, e.g. shared/profile/sync.py's own grading-award
    recovery) -- this is an additive predicate."""
    return is_reward_eligible(result_status) and is_validity_valid(submission_validity)


def display_result_status(result_status: str, submission_validity: str | None) -> str:
    """Corrects result_status for display/wire purposes only -- never
    writes back to the doctype.

    When submission_validity is explicitly, case-insensitively "invalid"
    (is_invalid_validity) and the stored result_status still reads
    "Success - Original", the stored value is stale/wrong for a
    human-facing read: this downgrades it to "Success - Flagged" so an
    invalid-but-marked-original submission is shown as flagged instead of
    as a clean success.

    Every other combination passes through completely unchanged:
      - result_status == "Failed" is never touched, regardless of
        submission_validity.
      - result_status == "Success - Flagged" is never touched.
      - Any result_status is left as-is whenever submission_validity is
        NOT explicitly invalid (including '', None, or 'valid').

    This is a read-time correction applied at the single point data is
    about to be sent out (e.g. shared/profile/sync.py's
    _build_submission_block); it must not be used to decide reward
    eligibility -- that gate is, and remains, is_reward_eligible_and_valid.
    """
    if is_invalid_validity(submission_validity) and result_status == "Success - Original":
        return "Success - Flagged"
    return result_status


def display_submission_status(status: str, result_status: str) -> str:
    """Corrects the wire-facing Submission.status for display purposes
    only -- never writes back to the doctype.

    Covers a known doctype-review inconsistency where `status` gets stuck
    at "Failed" even though `result_status` actually shows the submission
    was graded to completion (is_submission_complete -- "Success -
    Original" or "Success - Flagged"). In that specific combination, this
    reports "Completed" instead of the stored "Failed".

    Every other combination passes through unchanged:
      - A genuinely Pending/Processing/Completed status is untouched.
      - A "Failed" status whose result_status is NOT complete (e.g. also
        "Failed", or "Pending") stays "Failed".

    This is a read-time correction applied at the single point data is
    about to be sent out (e.g. shared/profile/sync.py's
    _build_submission_block). It has no effect on unit/course completion
    logic, which continues to be driven entirely by result_status via
    is_submission_complete, not by this corrected display status.
    """
    if status == "Failed" and is_submission_complete(result_status):
        return "Completed"
    return status


# Deprecated: old name, old (broader) meaning. Kept only so any existing
# caller that hasn't been migrated yet doesn't break. New code must call
# is_submission_complete or is_reward_eligible by name -- never this.
def is_valid_review_result(result_status: str) -> bool:
    return is_submission_complete(result_status)