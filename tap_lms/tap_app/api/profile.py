from __future__ import annotations

from tap_lms.tap_app.api import tap_app_method
from tap_lms.shared.profile import student as student_profile
from tap_lms.shared.enrollment.active_batch import get_active_program_enrollment


@tap_app_method
def get_profile(student_id: str):
    fields = student_profile.get_profile_fields(student_id)
    pe = get_active_program_enrollment(student_id)
    return {
        "student_id": student_id,
        "name1": fields["name1"],
        "gender": fields["gender"],
        "language": fields["language_code"],
        "grade": fields["grade"],
        "course_id": pe.course_level,
        "state_id": fields["state_id"],
        "district_id": fields["district_id"],
        "school_id": fields["school_id"],
        "state_name": fields["state_name"],
        "district_name": fields["district_name"],
        "school_name": fields["school_name"],
        "phone": fields["phone"],
    }


@tap_app_method
def get_profile_scope(student_id: str):
    return student_profile.get_profile_scope(student_id)


@tap_app_method
def update_profile(student_id: str, name1: str | None = None, language: str | None = None):
    """Worker route: POST /app/profile/update -> FRAPPE_METHODS.updateProfile
    ("tap_lms.tap_app.api.profile.update_profile"). Thin wrapper, same
    convention as get_profile/get_profile_scope above -- all real logic
    lives in shared.profile.student.update_profile_fields, this function
    only forwards args and lets @tap_app_method map any SharedError onto
    the Worker's {http_status, error_code, message} wire shape.

    Both name1 and language are optional, independently: send only the
    field(s) you want changed -- an omitted argument leaves that field
    untouched (see update_profile_fields's own docstring for the exact
    partial-update semantics, including how an explicit empty string
    differs from an omitted argument).

    Returns the same shape get_profile does above, reflecting the
    just-written values, so the Worker's own client never needs a
    separate re-fetch after a successful edit.
    """
    fields = student_profile.update_profile_fields(student_id, name1=name1, language=language)
    pe = get_active_program_enrollment(student_id)
    return {
        "student_id": student_id,
        "name1": fields["name1"],
        "gender": fields["gender"],
        "language": fields["language_code"],
        "grade": fields["grade"],
        "course_id": pe.course_level,
        "state_id": fields["state_id"],
        "district_id": fields["district_id"],
        "school_id": fields["school_id"],
        "state_name": fields["state_name"],
        "district_name": fields["district_name"],
        "school_name": fields["school_name"],
        "phone": fields["phone"],
    }