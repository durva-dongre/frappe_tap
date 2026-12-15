"""
tap_lms/tap_app/api/school.py

Worker-facing endpoints for the school login flow. Thin wrappers only --
all real logic lives in shared/auth/school/*.

REVISION (this change): confirm() and register_new() now return the SAME
payload shape the phone/magic-link flow returns after login --
shared.profile.sync.get_profile_select_payload(student_id) -- instead of
confirm_student()'s bare {student_id, name1, gender, grade, school_id}
fields. There is no "siblings"/picker concept in the school-login flow
(unlike redeem_magic_link, which can return multiple students for one
phone): once a student is confirmed or newly created here, there is
exactly one student_id, so this always logs that one student straight
in, mirroring what shared.auth.login.select_profile already does for the
phone flow (minus select_profile's own phone-ownership check, which does
not apply here -- school-login has no phone to check against).

confirm_student() (shared/auth/school/confirm.py) is left completely
unchanged and unremoved -- this file simply stops calling it from confirm()
/ register_new(). join_class / create_and_join_class (shared/auth/school/
roster.py) are also completely unchanged -- only what gets RETURNED after
they succeed has changed.

REVISION (prior change): Frappe no longer mints or verifies ANY token for
this flow. Per the latest plan, the Worker's own auth/sessionToken.ts now
owns all three token kinds ("student", "phone", "school") as
Worker-signed, Worker-verified JWTs -- consistent with how the
phone/magic-link flow already works (authHandlers.ts::redeem mints
phone_token itself; Frappe's redeemMagicLink never returns one). So:

  - resolve() no longer calls issue_school_token or returns school_token.
    It returns only {school: <resolved id>, school_name, classes}. The
    Worker (schoolHandlers.ts::resolve) mints the school_token from the
    `school` field in this response.
  - find_name_in_class / find_name_in_school / confirm / register_new are
    now ordinary @tap_app_method calls (Worker->Frappe session/API-key
    auth, same as every other FRAPPE_METHODS call) instead of
    @school_token_method. The Worker itself verifies the school_token on
    the app->Worker hop (requireSchoolToken in auth/middleware.ts) and
    forwards the resolved `school` id to Frappe as a plain parameter --
    exactly like student_id is forwarded for every other
    requireStudentToken-gated route.
  - confirm() / register_new() no longer call issue_student_session_token
    directly. The Worker still mints the real student session token
    itself (mintStudentToken, the same function the phone/magic-link flow
    already uses) off this response's own student_id field -- unchanged
    by this revision; only the REST of the payload alongside student_id
    has grown to match the full login shape.

shared/auth/school/token.py is retired by the prior change (no longer
imported anywhere) -- Frappe no longer has any JWT-signing code for this
flow. school_token_method in tap_app/api/__init__.py is likewise unused
by this file now, but left in place since nothing else in this module
references it.
"""

from __future__ import annotations

import frappe

from tap_lms.tap_app.api import tap_app_method
from tap_lms.shared.errors import InvalidInput
from tap_lms.shared.auth.school.school import resolve_school, list_classes_for_school
from tap_lms.shared.auth.school.roster import (
    find_name_in_class as _find_name_in_class,
    find_student_in_school as _find_student_in_school,
    join_class,
    create_and_join_class,
)
from tap_lms.shared.profile.sync import get_profile_select_payload


@tap_app_method
def resolve(school_id: str):
    """Entry point of the flow: resolves a typed school code and returns
    every active Class at that school for the current academic year.

    No token is minted or returned here any more -- the Worker mints the
    school_token itself (schoolHandlers.ts::resolve), off this response's
    own `school` field (the resolved doc name), never off the raw,
    client-typed school_id.
    """
    if not school_id or not str(school_id).strip():
        raise InvalidInput("school_id missing")

    school = resolve_school(school_id)
    classes = list_classes_for_school(school["name"])

    return {
        "school": school["name"],
        "school_name": school["school_name"],
        "classes": classes,
    }


@tap_app_method
def find_name_in_class(school: str, class_id: str, name_query: str):
    """Student has picked a Class -- search for their name on that
    class's own roster. `school` here is whatever the Worker forwarded
    after verifying the caller's school_token itself -- see
    requireSchoolToken in auth/middleware.ts; Frappe trusts it as an
    ordinary parameter the same way it already trusts student_id from
    every requireStudentToken-gated route."""
    _assert_class_belongs_to_school(class_id, school)
    matches = _find_name_in_class(class_id, name_query)
    return {"matches": matches}


@tap_app_method
def find_name_in_school(school: str, class_id: str, name_query: str):
    """Not found in the class -- fall back to a Student-table search by
    (school, grade), with grade derived server-side from class_id."""
    grade = _grade_for_class(class_id, school)
    matches = _find_student_in_school(school, grade, name_query)
    return {"matches": matches}


@tap_app_method
def confirm(school: str, class_id: str, student_id: str, found_via: str):
    """Confirms a found student (either search path): joins them to
    class_id, then logs them straight in and returns the SAME payload
    shape the phone/magic-link flow returns after login
    (shared.profile.sync.get_profile_select_payload) -- not the old bare
    confirm_student() fields. Raises ConflictError (409,
    error_code='student_already_in_class') when found_via='school_search'
    and the student is already on a different active class this academic
    year -- blocks, does not auto-move.

    The Worker still mints the real student session token off this
    response's own student_id field (mintStudentToken, the same function
    authHandlers.ts::redeem/selectProfile already use) -- unchanged by
    this revision."""
    _assert_class_belongs_to_school(class_id, school)
    _assert_student_belongs_to_school(student_id, school)
    join_class(class_id, student_id, found_via)
    return get_profile_select_payload(student_id)


@tap_app_method
def register_new(school: str, class_id: str, name1: str, gender: str | None = None):
    """No Student match anywhere -- creates a brand-new Student scoped to
    this class's own school/grade, joins them directly, and logs them in
    the same way confirm() now does: returns
    shared.profile.sync.get_profile_select_payload's full payload, not
    the old bare confirm_student() fields. The Worker mints the token off
    this response's student_id field, same as confirm() above.

    NOTE: get_profile_select_payload internally resolves the student's
    active ProgramEnrollment. A brand-new student created here has no
    enrollment yet -- this is UNTESTED against that case and may raise
    rather than return a payload; see get_active_program_enrollment's own
    behavior for a student with zero enrollments."""
    _assert_class_belongs_to_school(class_id, school)
    result = create_and_join_class(class_id, name1, gender)
    return get_profile_select_payload(result["student_id"])


def _grade_for_class(class_id: str, school: str) -> str:
    row = frappe.db.get_value("Class", class_id, ["grade", "school"], as_dict=True)
    if not row or row.school != school:
        frappe.throw("class does not belong to this school")
    return row.grade


def _assert_class_belongs_to_school(class_id: str, school: str) -> None:
    if not frappe.db.exists("Class", {"name": class_id, "school": school}):
        frappe.throw("class does not belong to this school")


def _assert_student_belongs_to_school(student_id: str, school: str) -> None:
    if not frappe.db.exists("Student", {"name": student_id, "school_id": school}):
        frappe.throw("student does not belong to this school")