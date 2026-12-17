from __future__ import annotations

import frappe

from tap_lms.shared.errors import SchoolNotFound, ClassNotFound, InvalidInput
from tap_lms.shared.config.secrets_cache import get_current_academic_year


def resolve_school(school_id: str) -> dict:
    """Resolves a School row by its own doc name (school_id, as typed by
    the student). Returns {"name":..., "school_name":...}. Raises
    SchoolNotFound if no such row exists. Read-only; no passcode check
    (not in scope for this flow)."""
    row = frappe.db.get_value("School", school_id, ["name", "name1"], as_dict=True)
    if not row:
        raise SchoolNotFound()
    return {"name": row["name"], "school_name": row.get("name1") or row["name"]}


def list_classes_for_school(school: str) -> list[dict]:
    """Every ACTIVE Class row for this school, for the CURRENT academic
    year (Shared Settings.current_academic_year) -- this is what the
    student picks from after entering their school code. Ordered by
    grade (numeric) then division, so the picker renders in a natural
    order rather than creation order.

    Returns teacher_name and course_vertical_name per class (one query,
    two LEFT JOINs -- not a second round trip per class) since multiple
    same-grade/division classes can now differ only by course vertical,
    and the picker needs to disambiguate them visually. course_vertical_name
    here is Course Verticals.name2 (the short label, e.g. "Coding"), same
    field find_class_by_code uses below -- kept consistent across both
    functions so the two never show a different name for the same vertical.

    Teacher has no single "name" field -- it's first_name + last_name
    (last_name is optional, not reqd) -- so teacher_name is built with
    SQL's own concatenation/trim rather than a plain column reference;
    doing this in SQL avoids a second pass over the rows in Python.
    NULLIF(..., '') turns an empty-string last_name into SQL NULL so
    CONCAT_WS's separator doesn't leave a trailing space on teacherless
    rows or dangle one between first and last name when last_name is
    unset.

    Deliberately excludes inactive Classes and Classes from a prior
    academic year -- a student resolving their school today should only
    ever see this year's live classes.
    """
    academic_year = get_current_academic_year()
    rows = frappe.db.sql(
        """
        SELECT c.name, c.grade, c.division,
               CONCAT_WS(' ', t.first_name, NULLIF(t.last_name, '')) AS teacher_name,
               cv.name2 AS course_vertical_name
          FROM "tabClass" c
          LEFT JOIN "tabTeacher" t ON t.name = c.teacher
          LEFT JOIN "tabCourse Verticals" cv ON cv.name = c.course_vertical
         WHERE c.school = %(school)s
           AND c.academic_year = %(academic_year)s
           AND c.active = 1
         ORDER BY CAST(c.grade AS INTEGER) ASC, c.division ASC
        """,
        {"school": school, "academic_year": academic_year},
        as_dict=True,
    )
    return [
        {
            "class_id": r["name"],
            "grade": r["grade"],
            "division": r["division"],
            "teacher_name": r.get("teacher_name") or None,
            "course_vertical_name": r.get("course_vertical_name"),
        }
        for r in rows
    ]


def find_class_by_code(school: str, class_id: str) -> dict:
    """Resolves a class code typed directly by the student/device,
    scoped to `school` -- the school this call's school_token was issued
    for (Worker-verified and forwarded, same trust model as every other
    `school` param in this module). Does NOT mint or require any new
    token type: reuses the existing school_token exactly as the
    schoolwide list path already does.

    Returns teacher name and course vertical name alongside
    grade/division, since this is the "is this your class?"
    confirmation screen and the UI needs to show more than just
    grade+division once a course vertical can differ between
    same-grade classes. course_vertical_name is Course Verticals.name2
    (the short label, e.g. "Coding") -- not name1 (the fuller display
    name, e.g. "STEM - Coding") -- matching list_classes_for_school
    above, so the label shown here is the same one shown there. One
    query for the class row, two scalar lookups for the names
    (teacher/course-vertical rows are tiny reference tables, each hit by
    primary key -- cheap relative to the single round trip this endpoint
    saves the caller by skipping the schoolwide list).

    Teacher has no single "name" field -- it's first_name + last_name
    (last_name is optional) -- so teacher_name is assembled here from
    both parts rather than read off a non-existent "name1"/"name" column
    on Teacher (Course Verticals' name2 is a real field on that
    doctype; Teacher's is not the same shape).

    Raises ClassNotFound (not a generic InvalidInput) if class_id exists
    but belongs to a DIFFERENT school, or does not exist at all -- the
    caller should not be able to distinguish "wrong code" from "code
    belongs to another school" (same reasoning _assert_class_belongs_to_
    school uses one error message for both cases).
    """
    if not class_id or not str(class_id).strip():
        raise InvalidInput("class_id is required")

    row = frappe.db.get_value(
        "Class",
        {"name": class_id, "school": school, "active": 1},
        ["name", "grade", "division", "course_vertical", "teacher"],
        as_dict=True,
    )
    if not row:
        raise ClassNotFound("class not found for this school")

    teacher_name = None
    if row.teacher:
        teacher_row = frappe.db.get_value(
            "Teacher", row.teacher, ["first_name", "last_name"], as_dict=True
        )
        if teacher_row:
            teacher_name = " ".join(
                part for part in (teacher_row.get("first_name"), teacher_row.get("last_name")) if part
            ) or None

    course_vertical_name = (
        frappe.db.get_value("Course Verticals", row.course_vertical, "name2")
        if row.course_vertical
        else None
    )

    return {
        "class_id": row.name,
        "grade": row.grade,
        "division": row.division,
        "teacher_name": teacher_name,
        "course_vertical_name": course_vertical_name,
    }