"""
tap_lms/tap_app/api/school.py

Worker-facing endpoints for the school login flow. Thin wrappers only --
all real logic lives in shared/auth/school/*.

REVISION (this change, v2):

  - Class now carries a required `course` field (shared/tap_lms/doctype/
    class/class.json + class.py). Multiple classes can share
    (school, grade, division) as long as course differs -- e.g. two "7A"
    classes, one per course. Uniqueness is keyed on
    (school, grade, division, course, academic_year, active).

  - New endpoint: find_class_by_code. Resolves a class code typed
    directly by the student/device (skips the schoolwide class list
    entirely), scoped to `school` -- the school the caller's
    school_token was issued for, same trust model as every other call
    here. Returns teacher_name and course_name alongside grade/division.
    Does NOT mint any new token -- reuses the existing school_token.

  - list_classes_for_school (via resolve()) now also returns
    teacher_name and course_name per class.

  - find_name_in_class / find_name_in_school are REMOVED from this
    file's public API surface (no longer exposed as @tap_app_method
    endpoints) but their implementations in shared/auth/school/roster.py
    are left completely untouched, per explicit instruction, as a
    rollback safety net / for a possible future "search whole school"
    UI option. Nothing in this file imports or calls them any more.

  - New: once a class is resolved (either via resolve()'s schoolwide
    list, or via the new find_class_by_code), the frontend calls
    get_class_roster -- a new endpoint wrapping
    roster.get_class_roster_denormalized -- to get every student
    currently on that class's roster as flat {student_id, name1,
    phone_last2} rows. This REPLACES the old search-by-name round trip.
    No fuzzy matching, no normalization: the frontend matches a typed
    name + last-2-phone-digits against this list client-side and picks a
    student_id from it.

  - confirm() is UNCHANGED in its parameter shape (still takes
    student_id + found_via) -- the roster list above already hands the
    frontend a student_id next to each name/phone_last2 pair, so by the
    time confirm() is called the frontend has already resolved its
    selection to a student_id, same as before. found_via's two values
    keep their existing meaning (see roster.py docstrings) -- "school_
    search" still triggers assert_student_not_in_another_class. A lookup
    from get_class_roster should pass found_via="class_roster" (the
    roster list IS the class's own roster); "school_search" remains
    available for any future caller that resolves a student id by some
    other, broader means and still wants the conflict check to run.

  - confirm() now returns shared.auth.school.confirm.
    build_school_login_payload(student_id, class_id) instead of calling
    get_profile_select_payload directly. This wraps the same payload but
    overwrites course_id/course_name from Class.course -- now the single
    source of truth for course on this flow, since a student can only
    ever be on one class (and therefore one course) at a time within an
    academic year, per assert_student_not_in_another_class's own
    one-active-class guarantee.

  - register_new is REMOVED from this revision -- the "create a brand
    new student" flow is dropped from the exposed endpoints for now
    (product decision), not implemented differently. Its underlying
    helper, roster.create_and_join_class, is left completely untouched
    in shared/auth/school/roster.py for the same rollback-safety-net
    reason find_name_in_class/find_name_in_school are kept: re-adding
    this endpoint later is a one-line wire-up, not a rewrite. If a
    request arrives today for a student with no roster match, the
    frontend has no endpoint to call for that case until this comes
    back.

  - Class Student (the roster child table) now carries only `student`
    (a Link) -- its old `student_name` fetched field is dropped. Nothing
    in this file ever read student_name directly (display names were
    always resolved via joins in roster.py), so this file is unaffected
    by that change.

RATE LIMITING: not implemented here, by design -- the Worker owns rate
limiting for this entire flow (unchanged from before this revision).
Two endpoints are called out as particularly worth limiting Worker-side:
  - find_class_by_code: a 6-character class code (ALPHABET = A-Z0-9,
    CLASS_ID_LENGTH = 6, see class.py::autoname) is 36^6 ~= 2.2 billion
    combinations -- large, but well within brute-force range for an
    unthrottled endpoint hit from a single device/IP over time.
  - resolve: same concern for school codes.
This file assumes the Worker already enforces per-IP/per-token limits
on both, as it does today for every other route in this module.

Everything below REVISION (prior change) in the previous version of this
file's docstring (Worker-owned JWT minting for student/phone/school
tokens) is unchanged by this revision and not repeated here -- see git
history for that note if needed.
"""

from __future__ import annotations

import frappe

from tap_lms.tap_app.api import tap_app_method
from tap_lms.shared.errors import InvalidInput
from tap_lms.shared.auth.school.school import (
    resolve_school,
    list_classes_for_school,
    find_class_by_code as _find_class_by_code,
)
from tap_lms.shared.auth.school.roster import (
    get_class_roster_denormalized,
    join_class,
)
from tap_lms.shared.auth.school.confirm import build_school_login_payload


@tap_app_method
def resolve(school_id: str):
    """Entry point of the flow: resolves a typed school code and returns
    every active Class at that school for the current academic year,
    now including teacher_name and course_name per class.

    No token is minted or returned here -- the Worker mints the
    school_token itself (schoolHandlers.ts::resolve), off this
    response's own `school` field (the resolved doc name), never off the
    raw, client-typed school_id.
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
def find_class_by_code(school: str, class_id: str):
    """New: resolves a class code typed directly by the student/device,
    skipping the schoolwide class list in resolve() entirely. Scoped to
    `school` -- the Worker-verified school this call's school_token was
    issued for, forwarded as an ordinary parameter exactly like every
    other `school` param in this module. No new token type is minted or
    required.
    """
    return _find_class_by_code(school, class_id)


@tap_app_method
def get_class_roster(school: str, class_id: str):
    """Returns the denormalized roster for an already-resolved class:
    every student currently on class_id's roster, as flat {student_id,
    name1, phone_last2} rows. Replaces the old find_name_in_class /
    find_name_in_school search round trip -- no fuzzy matching, no
    normalization. The frontend matches a typed name + last-2-digits
    against this list and picks a student_id from it, which it then
    passes to confirm() unchanged.

    class_id is checked against `school` first (same guard confirm()
    already runs) so a roster from one school's class can't be pulled
    using another school's school_token.
    """
    _assert_class_belongs_to_school(class_id, school)
    return {"roster": get_class_roster_denormalized(class_id)}


@tap_app_method
def confirm(school: str, class_id: str, student_id: str, found_via: str):
    """Confirms a found student (student_id resolved by the frontend
    from get_class_roster's list): joins them to class_id, then logs
    them straight in and returns build_school_login_payload's payload
    (course_id/course_name now sourced from Class.course, not
    ProgramEnrollment -- see module docstring).

    Raises ConflictError (409, error_code='student_already_in_class')
    when found_via='school_search' and the student is already on a
    different active class this academic year -- blocks, does not
    auto-move. found_via='class_roster' is the expected value for a
    student_id obtained via get_class_roster (they're already confirmed
    to be on THIS class's roster by construction); 'school_search'
    remains valid for any other resolution path that still wants the
    conflict check enforced.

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