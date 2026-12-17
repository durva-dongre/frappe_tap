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
    (points/gems/current unit, etc.), not just these bare identity
    fields. Left here untouched in case a lighter-weight caller wants
    just these fields later.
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
    """Wraps get_profile_select_payload for the school-login flow.

    course_id/course_name are NO LONGER overwritten from
    Class.course_vertical here -- a school-login student's course comes
    from ProgramEnrollment, exactly the same as a magic-link student's
    does, via get_profile_select_payload's own normal resolution. This
    makes the two login doors genuinely identical past this point: the
    rest of the app (and the Worker) cannot tell, and should not be able
    to tell, which door a student signed in through.

    class_id is accepted but intentionally unused now -- kept as a
    parameter so api/school.py's call site (and the Worker's request
    shape) does not need to change; nothing about the exposed endpoint
    contract moves. If a future caller needs it for something else,
    it's already threaded through.
    """
    del class_id  # unused: course now comes from ProgramEnrollment, not Class
    return get_profile_select_payload(student_id)