# tap_lms/shared/auth/school/confirm.py

from __future__ import annotations

import frappe

from tap_lms.shared.errors import StudentNotFound


def confirm_student(school: str, student_id: str) -> dict:
    """Returns plain student fields for the just-confirmed/just-created
    student, for the Worker to mint a student session token off
    (student_id), with no token minted on the Frappe side.

    Called from tap_app/api/school.py::confirm and ::register_new, after
    join_class/create_and_join_class has already placed the student on
    their Class roster.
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