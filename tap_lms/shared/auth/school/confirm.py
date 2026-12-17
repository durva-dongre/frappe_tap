# tap_lms/shared/auth/school/confirm.py

from __future__ import annotations

import frappe

from tap_lms.shared.errors import StudentNotFound
from tap_lms.shared.profile.sync import get_profile_select_payload


def confirm_student(school: str, student_id: str) -> dict:
    """Returns plain student fields for the just-confirmed student, for
    the Worker to mint a student session token off (student_id), with no
    token minted on the Frappe side.

    UNUSED by api/school.py::confirm as of this revision --
    build_school_login_payload (below) is called there instead, since
    the login response now needs the full profile-select payload shape
    (points/gems/current unit, etc.) plus Class.course_vertical-derived
    course fields, not just these bare identity fields. Left here
    untouched in case a lighter-weight caller wants just these fields
    later.
    """
    student = frappe.db.get_value(
        "Student", student_id,
        ["name", "name1", "gender", "grade", "school_id"],
        as_dict=True,
    )
    if not student:
        raise StudentNotFound(f"Student {student_id} not found")

    return {
        "student_id": student["name"],
        "name1": student["name1"],
        "gender": student["gender"],
        "grade": student["grade"],
        "school_id": student["school_id"],
    }


def build_school_login_payload(student_id: str, class_id: str) -> dict:
    """Wraps get_profile_select_payload for the school-login flow only.
    Course for THIS flow is authoritative from Class.course_vertical (a
    student only ever belongs to one class at a time within an academic
    year -- see assert_student_not_in_another_class -- so
    Class.course_vertical IS their course vertical for as long as
    they're on this roster). Overwrites whatever course_id/course_name
    get_profile_select_payload would otherwise resolve from
    ProgramEnrollment, for school-login students specifically.
    Everything else in the payload (points, gems, current unit, etc.)
    comes from get_profile_select_payload unchanged -- it is still the
    one place that assembles the full post-login shape, for both the
    phone flow and this one.

    course_id/course_name are populated from the Course Verticals
    doctype (not Course): course_id is the Course Verticals row name
    (its autoname is format:{name2}, so this is the vertical's short
    label id, e.g. "Coding"), and course_name is that row's name1 field
    (the vertical's full display name, e.g. "STEM - Coding"). The
    top-level payload keys are kept as course_id/course_name rather than
    renamed to course_vertical_id/course_vertical_name, so any existing
    frontend/Worker consumer of this payload's shape does not need a
    matching rename; only what populates those two keys has changed.

    If get_profile_select_payload's return shape doesn't actually use
    course_id/course_name as the top-level keys, this function's job is
    unchanged -- find whichever keys it uses for course and overwrite
    those; adjust the two overwritten keys below rather than the overall
    shape of this wrapper.
    """
    payload = get_profile_select_payload(student_id)

    course_vertical = frappe.db.get_value("Class", class_id, "course_vertical")
    course_vertical_name = (
        frappe.db.get_value("Course Verticals", course_vertical, "name1")
        if course_vertical
        else None
    )

    payload["course_id"] = course_vertical
    payload["course_name"] = course_vertical_name
    return payload