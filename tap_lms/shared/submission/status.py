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

ADDITIVE (this revision): is_validity_valid and is_reward_eligible_and_valid
below are NEW predicates. They do not modify is_reward_eligible or
is_submission_complete in any way -- every existing caller of those two
functions (shared/profile/sync.py, shared/progress/unit_progress.py,
shared/internal/magic_link.py) keeps behaving exactly as before.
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


def is_reward_eligible_and_valid(result_status: str, submission_validity: str | None) -> bool:
    """The real reward gate for handle_review_result: result_status must
    be reward-eligible (Success - Original) AND submission_validity must
    independently say 'valid' (case-insensitive). Both are required --
    neither alone is sufficient. Does not replace is_reward_eligible
    (still used elsewhere, e.g. shared/profile/sync.py's own grading-award
    recovery) -- this is an additive, new predicate."""
    return is_reward_eligible(result_status) and is_validity_valid(submission_validity)


# Deprecated: old name, old (broader) meaning. Kept only so any existing
# caller that hasn't been migrated yet doesn't break. New code must call
# is_submission_complete or is_reward_eligible by name -- never this.
def is_valid_review_result(result_status: str) -> bool:
    return is_submission_complete(result_status)