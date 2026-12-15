"""
tap_lms/tap_app/api/config.py

New module. One whitelisted, read-only method -- get_reward_config -- backing
the Worker's GET /app/config "video"/"quiz"/"submission" reward/cap fields
(worker/src/storage/rewardConfig.ts). Mirrors every other tap_app/api/*.py
module's own convention exactly: @tap_app_method from tap_lms.tap_app.api
(the real decorator -- requires an authenticated Frappe session/API key,
maps any SharedError onto the Worker's {http_status, error_code, message}
shape, same as auth.py/events.py/profile.py/progress.py/submission.py all
already do).

This method performs NO reward computation or cap enforcement of its own --
it only reports the currently configured numbers, exactly as every other
accessor it delegates to (shared/progress/rewards.py) already does for its
own real callers (shared/progress/activities.py, shared/submission/
lifecycle.py, shared/submission/review_result.py). Each accessor already
carries its own hardcoded-default fallback for the "Shared Settings
singleton never re-saved since this field was added" gap (see that module's
own docstring) -- this endpoint adds no new fallback logic of its own, it
is a thin, read-only pass-through.

Requires only an authenticated Frappe session/API key (allow_guest=False,
via @tap_app_method) -- no additional role check, consistent with every
other tap_app/api/*.py whitelisted method in this codebase. It is read-only
and deployment-wide (not scoped to any one student), so there is nothing
student-specific to authorize beyond "the caller can reach the Worker at
all" -- the same posture mint_magic_link documents for itself in auth.py.

get_languages (NEW) is a second, read-only, deployment-wide endpoint added
alongside get_reward_config in this same module, for the exact same reason
and with the exact same posture: it reports the currently configured TAP
Language rows (a small, slow-changing reference table) so the Worker can
cache them the same way worker/src/storage/rewardConfig.ts already caches
get_reward_config's own response. It performs no writes and adds no new
doctype fields anywhere.
"""

from __future__ import annotations

import frappe

from tap_lms.tap_app.api import tap_app_method
from tap_lms.shared.progress.rewards import (
    points_for_video,
    points_per_quiz_correct,
    points_for_submission_first_attempt,
    points_for_submission_review_valid,
    gems_for_submission_review_valid,
    max_submission_attempts,
    max_submissions_per_week,
)


@tap_app_method
def get_reward_config():
    """Worker route: GET /app/config -> FRAPPE_METHODS.getRewardConfig
    ("tap_lms.tap_app.api.config.get_reward_config"), consumed through
    worker/src/storage/rewardConfig.ts's cached wrapper (never called
    directly from a Worker handler).

    Read-only snapshot of every reward number and cap this contract
    documents as Frappe-configured (API_Reference.md §0.1). Each value
    already carries its own hardcoded-default fallback inside the
    accessor it calls -- the exact same functions submit_video_watched,
    submit_quiz, submit_artwork, and handle_review_result call directly
    for their own real point/gem/cap decisions -- so this endpoint can
    never report a number that drifts from what those write paths
    actually enforce/award.
    """
    return {
        "points_video_complete": points_for_video(),
        "points_per_correct_answer": points_per_quiz_correct(),
        "points_submission_first_attempt": points_for_submission_first_attempt(),
        "points_submission_review_valid": points_for_submission_review_valid(),
        "gems_submission_review_valid": gems_for_submission_review_valid(),
        "max_submission_attempts": max_submission_attempts(),
        "max_submissions_per_week": max_submissions_per_week(),
    }


@tap_app_method
def get_languages():
    """Worker route: GET /app/config/languages -> FRAPPE_METHODS.getLanguages
    ("tap_lms.tap_app.api.config.get_languages"). Companion to
    get_reward_config above -- same module, same read-only,
    deployment-wide (not student-scoped) posture, meant to be cached by
    the Worker the same way rewardConfig.ts caches get_reward_config's
    own response, since the set of configured TAP Language rows changes
    about as rarely as the reward schedule does.

    Returns every TAP Language row as {"by_code": {code: display_name}}
    plus a flat "languages" list of [{"code": ..., "name": ...}, ...] for
    a client that wants to render an ordered picker rather than iterate a
    dict. Both shapes carry the exact same rows; which one a given
    client uses is up to it.

    language_code falls back to the TAP Language document's own name
    (frappe autoname) whenever language_code itself is blank, so a row
    missing that field still shows up rather than being silently
    dropped -- the same "never silently drop a row" posture
    get_profile_fields already takes for a student's own language
    lookup (shared/profile/student.py).

    No pagination, no filtering -- this is a small, slow-changing
    reference table (same as get_reward_config's own numbers), not a
    student- or request-scoped lookup.
    """
    rows = frappe.get_all(
        "TAP Language",
        fields=["name", "language_code", "language_name"],
        order_by="language_name asc",
    )
    by_code = {}
    languages = []
    for row in rows:
        code = row.get("language_code") or row.get("name")
        display_name = row.get("language_name") or code
        by_code[code] = display_name
        languages.append({"code": code, "name": display_name})

    return {
        "by_code": by_code,
        "languages": languages,
    }