from __future__ import annotations

import frappe

from tap_lms.shared.errors import InvalidInput, ConflictError
from tap_lms.shared.config.secrets_cache import get_current_academic_year


# ---------------------------------------------------------------------
# Step: search for the student's name WITHIN the chosen Class's roster
# ---------------------------------------------------------------------
def find_name_in_class(class_id: str, name_query: str) -> list[dict]:
    """Fuzzy search over the STUDENT rows already on this Class's own
    roster (Class.students -> Class Student -> Student), not over the
    whole school.

    UNUSED by api/school.py directly -- search_students (below) now
    calls this as its first step instead of api/school.py calling it
    on its own. Kept as its own function, untouched, since
    create_and_join_class / a future "search whole school" UI option
    may still want it standalone.

    Returns [{"student_id":..., "display_name":...}, ...].

    Requires the Postgres pg_trgm extension (CREATE EXTENSION IF NOT
    EXISTS pg_trgm;) enabled on the site's database for the `%`
    similarity operator used below.
    """
    if not class_id:
        raise InvalidInput("class_id is required")
    if not name_query or not str(name_query).strip():
        raise InvalidInput("name_query is required")

    rows = frappe.db.sql(
        """
        SELECT s.name, s.name1
          FROM "tabClass Student" cs
          JOIN "tabStudent" s ON s.name = cs.student
         WHERE cs.parent = %(class_id)s
           AND s.name1 %% %(name_query)s
         ORDER BY similarity(s.name1, %(name_query)s) DESC
         LIMIT 20
        """,
        {"class_id": class_id, "name_query": name_query},
        as_dict=True,
    )
    return [{"student_id": r["name"], "display_name": r["name1"]} for r in rows]


# ---------------------------------------------------------------------
# Step: NOT found in the class -> fall back to searching the Student
# doctype directly, scoped by (school, grade) derived from the chosen
# Class -- never by division, since the whole point of this fallback is
# that the student's real division is unknown/stale.
# ---------------------------------------------------------------------
def find_student_in_school(school: str, grade: str, name_query: str) -> list[dict]:
    """Fuzzy search over Student rows scoped to (school_id, grade) only.

    UNUSED by api/school.py directly as of this revision -- superseded
    for the exposed flow by search_across_school (below), which adds
    the "not already in an active class this year" exclusion this
    function deliberately does NOT apply (see its own docstring). Kept
    here untouched for any caller that genuinely wants the broader,
    unfiltered set (e.g. an admin tool).

    Does NOT filter out students already in some OTHER class -- that
    check happens separately, only once a specific student is CONFIRMED
    (see assert_student_not_in_another_class below), not during
    search."""
    if not school:
        raise InvalidInput("school is required")
    if not grade:
        raise InvalidInput("grade is required")
    if not name_query or not str(name_query).strip():
        raise InvalidInput("name_query is required")

    rows = frappe.db.sql(
        """
        SELECT name, name1
          FROM "tabStudent"
         WHERE school_id = %(school)s
           AND grade = %(grade)s
           AND name1 %% %(name_query)s
         ORDER BY similarity(name1, %(name_query)s) DESC
         LIMIT 20
        """,
        {"school": school, "grade": str(grade), "name_query": name_query},
        as_dict=True,
    )
    return [{"student_id": r["name"], "display_name": r["name1"]} for r in rows]


def search_across_school(school: str, grade: str, name_query: str, exclude_class_id: str) -> list[dict]:
    """Fuzzy search over Student rows scoped to (school_id, grade),
    EXCLUDING any student already on the roster of an ACTIVE Class for
    the CURRENT academic year (exclude_class_id's own roster included --
    a student already confirmed on exclude_class_id itself is, by
    definition, already found via the class-roster step and should not
    also show up as an "add from elsewhere" candidate).

    This is the function search_students (below) calls for its
    fallback step. It differs from find_student_in_school on purpose:
    find_student_in_school returns every name match in (school, grade)
    regardless of whether they're already in some other class this
    year, which made sense for the old flow where confirming via
    "school_search" ran assert_student_not_in_another_class and simply
    BLOCKED with a conflict error after the fact. For this "search
    across class" fallback, blocking after the fact is the wrong UX --
    a student who's already on another active class's roster shouldn't
    appear in these results at all, since they are not a valid "add to
    this class" candidate. The exclusion is done here, at search time,
    with one extra JOIN/NOT EXISTS, rather than leaving every such row
    in the list only to have confirm() reject it a step later.

    Requires pg_trgm, same as find_name_in_class / find_student_in_school.
    """
    if not school:
        raise InvalidInput("school is required")
    if not grade:
        raise InvalidInput("grade is required")
    if not name_query or not str(name_query).strip():
        raise InvalidInput("name_query is required")
    if not exclude_class_id:
        raise InvalidInput("exclude_class_id is required")

    academic_year = get_current_academic_year()
    rows = frappe.db.sql(
        """
        SELECT s.name, s.name1
          FROM "tabStudent" s
         WHERE s.school_id = %(school)s
           AND s.grade = %(grade)s
           AND s.name1 %% %(name_query)s
           AND NOT EXISTS (
                SELECT 1
                  FROM "tabClass Student" cs
                  JOIN "tabClass" c ON c.name = cs.parent
                 WHERE cs.student = s.name
                   AND c.academic_year = %(academic_year)s
                   AND c.active = 1
           )
         ORDER BY similarity(s.name1, %(name_query)s) DESC
         LIMIT 20
        """,
        {
            "school": school,
            "grade": str(grade),
            "name_query": name_query,
            "academic_year": academic_year,
        },
        as_dict=True,
    )
    return [{"student_id": r["name"], "display_name": r["name1"]} for r in rows]


def search_students(class_id: str, school: str, grade: str, name_query: str) -> dict:
    """Single search entry point combining both steps, in order:

      1. "class_roster" -- find_name_in_class(class_id, name_query).
         These are students already confirmed to be on class_id's own
         roster, same as a get_class_roster_denormalized row would be --
         join_class treats this found_via as an idempotent no-op join,
         no conflict check.
      2. "school_search" -- IF (and only if) step 1 returns NO rows,
         search_across_school(school, grade, name_query, class_id).
         These are students elsewhere in the school/grade who are NOT
         currently on ANY active class's roster this academic year --
         i.e. genuinely available to be added to this class. join_class
         still runs assert_student_not_in_another_class for this
         found_via, which will now always pass for rows returned here
         (the exclusion already happened at search time) -- the guard
         stays in join_class as defense in depth against a race (a
         student getting added to another class between this search and
         the confirm call), not as the primary filter.

    Returns {"results": [...], "found_via": "class_roster" | "school_search"},
    so the caller knows, without inspecting the list itself, which
    found_via to pass back into confirm(). "found_via" is "class_roster"
    even when step 1's list is empty but step 2 was never reached for
    some other reason -- in practice step 2 only runs when step 1 is
    empty, so an empty class_roster result and a non-empty school_search
    result never coexist in one response.
    """
    class_rows = find_name_in_class(class_id, name_query)
    if class_rows:
        return {"results": class_rows, "found_via": "class_roster"}

    school_rows = search_across_school(school, grade, name_query, class_id)
    return {"results": school_rows, "found_via": "school_search"}


def _phone_last2(phone: str | None) -> str:
    """Last 2 characters of the raw stored phone value. Student.phone is
    always stored digits-only (10 or 12-digit, 91-prefixed), so no
    stripping/normalization is done here. Returns "" for a missing/short
    phone rather than raising, since a student with no phone on file
    should still appear in the roster list (just with an empty
    disambiguator)."""
    phone = (phone or "").strip()
    return phone[-2:] if len(phone) >= 2 else phone


def get_class_roster_denormalized(class_id: str) -> list[dict]:
    """Every student on this Class's own roster, flat and denormalized:
    {student_id, name1, phone_last2}. No search, no similarity ranking,
    no pg_trgm -- this is a plain join replacing find_name_in_class for
    the current flow. Ordering is by name1 for a stable, human-scannable
    list in the UI.

    Class Student carries only `student` (a Link) -- no student_name
    column any more -- so name1 always comes from this join, never from
    a fetched/cached field on the child row.

    Intentionally denormalized per product decision: trades a
    normalized shape for a flat list the frontend can render directly
    without another join on its own side. Fine at this roster size (a
    single class, not the whole school).
    """
    if not class_id:
        raise InvalidInput("class_id is required")

    rows = frappe.db.sql(
        """
        SELECT s.name AS student_id, s.name1, s.phone
          FROM "tabClass Student" cs
          JOIN "tabStudent" s ON s.name = cs.student
         WHERE cs.parent = %(class_id)s
         ORDER BY s.name1 ASC
        """,
        {"class_id": class_id},
        as_dict=True,
    )
    return [
        {
            "student_id": r["student_id"],
            "name1": r["name1"],
            "phone_last2": _phone_last2(r.get("phone")),
        }
        for r in rows
    ]


# ---------------------------------------------------------------------
# Guard used by join_class for the school_search path: is this student
# already in ANY OTHER active class, for the CURRENT academic year?
# ---------------------------------------------------------------------
def assert_student_not_in_another_class(student_id: str, target_class_id: str) -> None:
    """Raises ConflictError (error_code='student_already_in_class') if
    this student is already on the roster of an ACTIVE Class for the
    CURRENT academic year that is NOT target_class_id.

    Per product decision: BLOCKS, does not auto-move. Scoped to
    academic_year -- a student's enrollment from a PRIOR year never
    blocks them from joining a class this year; only a conflicting
    CURRENT-year class blocks them.
    """
    academic_year = get_current_academic_year()
    existing = frappe.db.sql(
        """
        SELECT cs.parent AS class_id, c.grade, c.division
          FROM "tabClass Student" cs
          JOIN "tabClass" c ON c.name = cs.parent
         WHERE cs.student = %(student_id)s
           AND c.academic_year = %(academic_year)s
           AND c.active = 1
           AND cs.parent != %(target_class_id)s
         LIMIT 1
        """,
        {"student_id": student_id, "academic_year": academic_year, "target_class_id": target_class_id},
        as_dict=True,
    )
    if existing:
        row = existing[0]
        raise ConflictError(
            f"student is already enrolled in Grade {row['grade']} {row['division']} "
            f"for this academic year; ask a teacher or admin to move them",
            error_code="student_already_in_class",
        )


# ---------------------------------------------------------------------
# Add a CONFIRMED, already-existing Student to the chosen Class's roster.
# ---------------------------------------------------------------------
def join_class(class_id: str, student_id: str, found_via: str) -> dict:
    """Adds an existing, confirmed Student to class_id's roster.

    found_via:
      - "class_roster": student was found directly on the chosen
        class's own roster (via get_class_roster_denormalized, or
        search_students' step 1). Already there by construction, so
        this is an idempotent no-op join -- still runs through the
        same code path as "school_search" so callers have one shape to
        handle either way. No conflict check needed/run.
      - "school_search": student was found via a broader school+grade
        search (search_students' step 2 / find_student_in_school).
        Runs assert_student_not_in_another_class FIRST -- raises
        ConflictError if they're already elsewhere this year. Only once
        that passes does this append a Class Student row. For rows
        returned by search_students specifically, this should always
        pass (the exclusion already happened at search time) -- the
        check here is defense in depth against a race between search
        and confirm, not the primary filter.

    Returns {"student_id":..., "class_id":..., "already_in_class": bool}.
    """
    if found_via not in ("class_roster", "school_search"):
        raise InvalidInput("found_via must be 'class_roster' or 'school_search'")

    class_doc = frappe.get_doc("Class", class_id)

    already_in_class = any(row.student == student_id for row in class_doc.students)
    if already_in_class:
        return {"student_id": student_id, "class_id": class_id, "already_in_class": True}

    if found_via == "school_search":
        assert_student_not_in_another_class(student_id, class_id)

    class_doc.append("students", {"student": student_id})
    class_doc.save(ignore_permissions=True)
    frappe.db.commit()

    return {"student_id": student_id, "class_id": class_id, "already_in_class": False}


# ---------------------------------------------------------------------
# No Student match at all -> create a new Student AND join them to the
# chosen Class in one step.
#
# UNUSED by api/school.py as of this revision -- the "create new
# student" flow is dropped from the exposed endpoints for now (product
# decision). Left completely untouched here, same rollback-safety-net
# reasoning as find_name_in_class / find_student_in_school above: it's a
# one-line re-wire (re-add a register_new endpoint in api/school.py) if
# the flow comes back, not a rewrite.
# ---------------------------------------------------------------------
def create_and_join_class(class_id: str, name1: str, gender: str | None = None) -> dict:
    """Creates a brand-new Student row (consent_status: Not Requested,
    school_id + grade taken from the chosen Class) and adds them
    directly to that Class's roster. No cross-class conflict check is
    needed -- a newly created Student cannot already belong to any other
    class."""
    name1 = (name1 or "").strip()
    if not name1:
        raise InvalidInput("name1 must not be blank")

    class_doc = frappe.get_doc("Class", class_id)

    student = frappe.new_doc("Student")
    student.name1 = name1
    student.school_id = class_doc.school
    student.grade = class_doc.grade
    student.consent_status = "Not Requested"
    if gender:
        student.gender = gender
    student.insert(ignore_permissions=True)

    class_doc.append("students", {"student": student.name})
    class_doc.save(ignore_permissions=True)
    frappe.db.commit()

    return {"student_id": student.name, "class_id": class_id, "already_in_class": False}