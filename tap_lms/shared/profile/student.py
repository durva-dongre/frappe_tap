"""
shared/profile/student.py

get_profile_scope now runs its resolved assignment_id through the shared
normalize_assignment_id_for_scope() before returning it, instead of returning
the raw UnitContentItem.content value. This is the read-side fix: a client that
never passes its own assignment_id falls back to this profile-derived value,
and the Worker's gallery query binds it as-is into WHERE assignment_id = ?1 --
so it must be byte-identical to whatever normalize_assignment_id_for_scope
produced on the write side (the nightly sweep), or a space-containing
assignment_id never matches any row even though matching rows exist.

update_profile_fields is the companion WRITE to this module's existing
read-only get_profile_fields / get_profile_scope -- see that function's own
docstring below for the full behavior. Same doctype (Student), same field
names (name1, language) already read elsewhere in this file; no new fields
were added anywhere.

LANGUAGE INPUT IS NOW A CODE, NOT A DOCUMENT NAME (this revision):
update_profile_fields's own `language` parameter previously had to be the
TAP Language document's own name (e.g. "Marathi") -- the same string
Student.language itself stores as a Link. Callers now pass the short
language_code instead (e.g. "mr"), matching the code shape
get_profile_fields already reports back in its own "language_code" field,
and matching tap_app/api/config.py::get_languages' own by_code/list
output. _resolve_language_doc_by_code is the single new place this code is
translated into the actual TAP Language document name before it is
written -- storage is completely unchanged: Student.language is still a
Link, still holding the TAP Language document's own name (e.g.
"Marathi"), never the code itself. Nothing about get_profile_fields'
own read-side code resolution (student.language -> language_code) needed
to change for this.

MASKED PHONE (this revision): get_profile_fields now also returns a
"phone" field -- the student's own Student.phone, masked for display
via mask_phone_for_display (defined in this module). Masking shows only
the first 2 and last 2 digits of the student's actual 10-digit number
(with the stored '91' country-code prefix stripped first, for a
12-digit phone) and replaces everything in between with asterisks. The
raw Student.phone value itself is never changed by this -- masking is
applied only at the point this dict is built, the same "compute on
read" convention shared/profile/sync.py already uses elsewhere in this
codebase (e.g. _grading_award_for_submission, _completion_fields_for_
submission). No endpoint lives in this module -- tap_app/api/profile.py
is still the only place a Worker-facing route is defined; it simply
forwards this dict's own "phone" key through unchanged.
"""

from __future__ import annotations

import frappe

from tap_lms.shared.errors import StudentNotFound, InvalidInput
from tap_lms.shared.submission.object_naming import normalize_assignment_id_for_scope


def _resolve_language_doc_by_code(language_code: str) -> str:
    """Resolves a TAP Language *code* (e.g. "mr", "en") to the TAP
    Language document's own name (e.g. "Marathi") -- the value
    Student.language is actually stored as a Link to.

    This is the ONLY place update_profile_fields' `language` input is
    interpreted as a code rather than a raw document name. It does not
    change what gets stored: Student.language still holds the TAP
    Language document's own name, exactly as it always has -- only how
    update_profile_fields' caller is allowed to *specify* that document
    changes, from "give me the doc name" to "give me the code and I'll
    look up the doc name myself."

    Raises InvalidInput (not a bare frappe.throw, per this module's own
    SharedError contract -- see shared/errors.py) if no TAP Language row
    has this language_code. Looked up via frappe.db.get_value with a
    filter dict (not frappe.db.exists on the code as if it were a name),
    since the code is never itself the document's primary key/name.
    """
    doc_name = frappe.db.get_value(
        "TAP Language", {"language_code": language_code}, "name"
    )
    if not doc_name:
        raise InvalidInput(f"No TAP Language found with language_code '{language_code}'")
    return doc_name


def mask_phone_for_display(phone: str | None) -> str | None:
    """Masks a student's phone number for display: shows only the first 2
    and last 2 digits, with every digit in between replaced by an
    asterisk.

    For a 12-digit phone stored with the '91' country-code prefix, the
    prefix is stripped first, and the mask is computed on the remaining
    10 digits -- so a 10-digit phone and its 12-digit ('91'-prefixed)
    equivalent produce the identical masked output (e.g. both
    "9876543210" and "919876543210" mask to "98******10").

    Returns None if phone is falsy (so a student with no phone on file
    still reports "phone": None, not a masked empty string). Any value
    that isn't a plain 10-digit number, or a 12-digit number starting
    with '91' followed by 10 digits, is returned completely unchanged --
    this function only knows how to mask those two known stored phone
    shapes (see Student._get_phone_lookup_variants, which recognizes the
    same two shapes on the write/lookup side) and never partially masks
    or guesses at any other format.
    """
    if not phone:
        return phone

    digits = str(phone).strip()

    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]

    if len(digits) == 10 and digits.isdigit():
        return f"{digits[:2]}{'*' * 6}{digits[-2:]}"

    return phone


def get_profile_fields(student_id: str) -> dict:
    student = frappe.db.get_value(
        "Student",
        student_id,
        ["name1", "gender", "grade", "language", "state_id", "district_id", "school_id", "phone"],
        as_dict=True,
    )
    if not student:
        raise StudentNotFound(f"Student {student_id} not found")

    state_name = frappe.db.get_value("State", student.state_id, "state_name") if student.state_id else None
    district_name = frappe.db.get_value("District", student.district_id, "district_name") if student.district_id else None
    school_name = frappe.db.get_value("School", student.school_id, "name1") if student.school_id else None

    language_code = student.language
    if student.language:
        try:
            resolved_code = frappe.db.get_value("TAP Language", student.language, "language_code")
            if resolved_code:
                language_code = resolved_code
        except Exception:
            pass

    return {
        "student_id": student_id,
        "name1": student.name1,
        "gender": student.gender,
        "grade": student.grade,
        "language_code": language_code,
        "state_id": student.state_id,
        "district_id": student.district_id,
        "school_id": student.school_id,
        "state_name": state_name,
        "district_name": district_name,
        "school_name": school_name,
        "phone": mask_phone_for_display(student.phone),
    }


def update_profile_fields(student_id: str, name1: str | None = None, language: str | None = None) -> dict:
    """Edits a student's own display name (Student.name1) and/or language
    (Student.language, a Link to TAP Language) in place. Companion write
    to this module's existing read-only get_profile_fields /
    get_profile_scope -- same doctype, same field names, no new ones.

    Both parameters are optional and independent: a caller may send only
    name1, only language, or both in one call. A parameter left as None
    (not supplied at all) leaves that field completely untouched -- this
    is a partial update, not a full-replace, matching every other
    partial-write convention in this codebase (e.g.
    shared.internal.student_handling._onboard_one_student's own
    `if row.get("gender"): doc.gender = ...` style). Passing an empty
    string explicitly IS a real value and is written as given (e.g. to
    deliberately clear language) -- only an absent/None argument is
    skipped.

    language, when given and non-empty, is now a TAP Language *code*
    (e.g. "mr", "en", "hi-en") -- NOT the document's own name. It is
    resolved to the actual TAP Language document name via
    _resolve_language_doc_by_code, which raises InvalidInput (via the
    SharedError contract -- see shared/errors.py's own module docstring)
    if no TAP Language row has that code. The RESOLVED document name --
    never the raw code the caller sent -- is what is written to
    Student.language, so storage is completely unchanged: this doctype's
    Link field still holds the same kind of value ("Marathi") it always
    has. An explicit empty string (language="") still means "clear the
    field" and skips resolution entirely, exactly as before.

    name1, when given, must be non-blank after stripping -- mirrors
    _onboard_one_student's own `if not name1: frappe.throw(...)` guard
    for the same field.

    Returns the same shape get_profile_fields already returns (full,
    freshly-read profile fields, including the resolved language_code,
    the masked phone, and the state/district/school display names) so a
    caller gets back exactly what it would see on its next /app/profile
    read, with no separate re-fetch needed. This also means a response
    here is byte-for-byte comparable with get_profile's own wire response
    (see tap_app/api/profile.py). In particular, a successful
    update_profile_fields(..., language="mr") call returns
    "language_code": "mr" in its response, the same code the caller just
    sent -- get_profile_fields' own doc-name -> code resolution round-
    trips back to it.
    """
    if not frappe.db.exists("Student", student_id):
        raise StudentNotFound(f"Student {student_id} not found")

    updates: dict = {}

    if name1 is not None:
        cleaned_name = name1.strip()
        if not cleaned_name:
            raise InvalidInput("name1 must not be blank")
        updates["name1"] = cleaned_name

    if language is not None:
        if language:
            # language is a TAP Language *code* (e.g. "mr") -- resolve it
            # to the actual document name before writing. Only the
            # resolved name is ever stored.
            updates["language"] = _resolve_language_doc_by_code(language)
        else:
            # Explicit empty string: deliberately clear the field. No
            # code to resolve.
            updates["language"] = language

    if updates:
        frappe.db.set_value("Student", student_id, updates, update_modified=True)

    return get_profile_fields(student_id)


def _resolve_assignment_id_for_unit(learning_unit: str) -> str | None:
    """Reverse lookup of lifecycle.resolve_learning_unit_for_assignment: given a
    unit, find the Assignment content item it owns, if any. Returns None if the
    unit has no assignment content item configured."""
    if not learning_unit:
        return None
    row = frappe.db.sql(
        """
        SELECT uci.content
          FROM "tabUnitContentItem" uci
         WHERE uci.parent = %s
           AND uci.content_type = 'Assignment'
           AND uci.content IS NOT NULL AND uci.content != ''
         LIMIT 1
        """,
        (learning_unit,),
    )
    if row and row[0][0]:
        return row[0][0]
    return None


def get_profile_scope(student_id: str) -> dict:
    """Returns the student's gallery-scoping fields, read by the Worker's
    storage/profileScope.ts. assignment_id is normalized the same way the sweep
    normalizes it on write (see module docstring) before being returned, so a
    space-containing assignment_id never silently fails to match in the
    gallery's D1 query."""
    student = frappe.db.get_value(
        "Student", student_id,
        ["grade", "state_id", "district_id", "school_id"], as_dict=True,
    )
    if not student:
        raise StudentNotFound(f"Student {student_id} not found")

    assignment_id = None
    try:
        from tap_lms.shared.enrollment.active_batch import get_active_program_enrollment
        from tap_lms.shared.enrollment.unit_rotation import next_unit_for
        from tap_lms.shared.progress.unit_progress import resolve_current_unit_for_track

        pe = get_active_program_enrollment(student_id)
        current_unit = resolve_current_unit_for_track(pe, "program", fallback_resolver=next_unit_for)
        assignment_id = _resolve_assignment_id_for_unit(current_unit)
    except StudentNotFound:
        pass

    return {
        "state_id": student.state_id,
        "district_id": student.district_id,
        "school_id": student.school_id,
        "grade": student.grade,
        "assignment_id": normalize_assignment_id_for_scope(assignment_id),
    }