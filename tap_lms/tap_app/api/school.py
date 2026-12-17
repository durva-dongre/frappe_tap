"""
tap_lms/tap_app/api/school.py

Worker-facing endpoints for the school login flow. Thin wrappers only --
all real logic lives in shared/auth/school/*.

REVISION (this change, v5) -- resolve() no longer returns a schoolwide
class list:

  - resolve(school_id) now ONLY resolves the School row and mints no
    class data at all -- it returns {"school":..., "school_name":...}.
    list_classes_for_school is no longer called from here. The flow no
    longer has a "pick your class from a list" screen: every class is
    found by the student/device typing a class code, via
    find_class_by_code (unchanged, already the dedicated endpoint for
    this). Since find_class_by_code is scoped to `school` and re-checks
    that the code belongs to this school, dropping the schoolwide list
    from resolve() does not weaken anything that endpoint already
    guards.

  - list_classes_for_school itself (shared/auth/school/school.py) is
    left completely untouched -- not deleted, not deprecated in code,
    just no longer called from this file. Same rollback-safety-net
    reasoning used elsewhere in this module (find_name_in_class,
    find_student_in_school, create_and_join_class): if a schoolwide
    picker screen ever comes back, re-wiring it is a one-line change to
    resolve()'s own body, not a rewrite of school.py.

  - Every other endpoint (find_class_by_code, get_class_roster,
    search_students, confirm) is UNCHANGED by this revision.

Everything below REVISION (v4, search_students) is unchanged and not
repeated here -- see that revision's own docstring for the "search in
class, fall back to search across school" notes.
"""

from __future__ import annotations

import frappe

from tap_lms.tap_app.api import tap_app_method
from tap_lms.shared.errors import InvalidInput
from tap_lms.shared.auth.school.school import (
    resolve_school,
    find_class_by_code as _find_class_by_code,
)
from tap_lms.shared.auth.school.roster import (
    get_class_roster_denormalized,
    search_students as _search_students,
    join_class,
)
from tap_lms.shared.auth.school.confirm import build_school_login_payload


@tap_app_method
def resolve(school_id: str):
    """Entry point of the flow: resolves a typed school code to a School
    row. Returns ONLY {"school":..., "school_name":...} -- no class
    list any more (see module docstring). Every class is found by the
    student/device typing a class code next, via find_class_by_code,
    scoped to the `school` this call resolves.

    No token is minted or returned here -- the Worker mints the
    school_token itself (schoolHandlers.ts::resolve), off this
    response's own `school` field (the resolved doc name), never off the
    raw, client-typed school_id.
    """
    if not school_id or not str(school_id).strip():
        raise InvalidInput("school_id missing")

    school = resolve_school(school_id)

    return {
        "school": school["name"],
        "school_name": school["school_name"],
    }


@tap_app_method
def find_class_by_code(school: str, class_id: str):
    """Resolves a class code typed directly by the student/device. This
    is now the ONLY way a class is found after resolve() -- there is no
    schoolwide class list to pick from any more. Scoped to `school` --
    the Worker-verified school this call's school_token was issued for,
    forwarded as an ordinary parameter exactly like every other `school`
    param in this module. No new token type is minted or required.
    """
    return _find_class_by_code(school, class_id)


@tap_app_method
def get_class_roster(school: str, class_id: str):
    """Returns the denormalized roster for an already-resolved class:
    every student currently on class_id's roster, as flat {student_id,
    name1, phone_last2} rows. No search, no query -- for an initial
    "pick from this list" screen. See search_students below for the
    query-driven, class-then-school-fallback search.

    class_id is checked against `school` first (same guard confirm()
    already runs) so a roster from one school's class can't be pulled
    using another school's school_token.
    """
    _assert_class_belongs_to_school(class_id, school)
    return {"roster": get_class_roster_denormalized(class_id)}


@tap_app_method
def search_students(school: str, class_id: str, grade: str, name_query: str):
    """Searches for a student by name, in two steps:

      1. Within class_id's own roster first.
      2. If (and only if) step 1 finds nothing, falls back to a search
         across the rest of the school for students in `grade` who are
         not currently on any active class's roster this academic
         year -- i.e. students genuinely available to be added to this
         class.

    Returns {"results": [...], "found_via": "class_roster" |
    "school_search"}. The frontend passes found_via straight back into
    confirm(student_id, found_via) unchanged once the user picks a
    result -- confirm()'s own contract does not change.

    class_id is checked against `school` first, same guard every other
    class-scoped call in this module runs, so a search can't be run
    against another school's class using this school_token.
    """
    _assert_class_belongs_to_school(class_id, school)
    return _search_students(class_id, school, grade, name_query)


@tap_app_method
def confirm(school: str, class_id: str, student_id: str, found_via: str):
    """Confirms a found student (student_id resolved by the frontend
    from get_class_roster's list or search_students' results): joins
    them to class_id, then logs them straight in and returns
    build_school_login_payload's payload (course_id/course_name sourced
    from Class.course_vertical, not ProgramEnrollment -- see
    confirm.py's own docstring).

    Raises ConflictError (409, error_code='student_already_in_class')
    when found_via='school_search' and the student is already on a
    different active class this academic year -- blocks, does not
    auto-move. For a student_id obtained via search_students' fallback
    step, this should always pass (that step already excludes students
    on another active class) -- the check here is defense in depth
    against a race, not the primary filter. found_via='class_roster' is
    the expected value for a student_id obtained via get_class_roster or
    search_students' step 1 (they're already confirmed to be on THIS
    class's roster by construction).

    The Worker still mints the real student session token off this
    response's own student_id field (mintStudentToken) -- unchanged.
    """
    _assert_class_belongs_to_school(class_id, school)
    _assert_student_belongs_to_school(student_id, school)
    join_class(class_id, student_id, found_via)
    return build_school_login_payload(student_id, class_id)


def _assert_class_belongs_to_school(class_id: str, school: str) -> None:
    if not frappe.db.exists("Class", {"name": class_id, "school": school}):
        frappe.throw("class does not belong to this school")


def _assert_student_belongs_to_school(student_id: str, school: str) -> None:
    if not frappe.db.exists("Student", {"name": student_id, "school_id": school}):
        frappe.throw("student does not belong to this school")