
from __future__ import annotations

import frappe

from tap_lms.shared.errors import SchoolNotFound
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

    Deliberately excludes inactive Classes and Classes from a prior
    academic year -- a student resolving their school today should only
    ever see this year's live classes.
    """
    academic_year = get_current_academic_year()
    rows = frappe.db.sql(
        """
        SELECT name, grade, division, teacher
          FROM "tabClass"
         WHERE school = %(school)s
           AND academic_year = %(academic_year)s
           AND active = 1
         ORDER BY CAST(grade AS INTEGER) ASC, division ASC
        """,
        {"school": school, "academic_year": academic_year},
        as_dict=True,
    )
    return [
        {"class_id": r["name"], "grade": r["grade"], "division": r["division"]}
        for r in rows
    ]