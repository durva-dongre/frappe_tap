import secrets
import string

import frappe
from frappe.model.document import Document

from tap_lms.shared.config.secrets_cache import get_current_academic_year

# Random, non-sequential, collision-checked class id.
# Excludes visually ambiguous characters (0/O, 1/I) since this code is
# shown directly to humans to type.
ALPHABET = "".join(
    c for c in (string.ascii_uppercase + string.digits) if c not in "0O1I"
)
CLASS_ID_LENGTH = 5
MAX_AUTONAME_ATTEMPTS = 20


class Class(Document):
    def autoname(self):
        for _ in range(MAX_AUTONAME_ATTEMPTS):
            candidate = "".join(secrets.choice(ALPHABET) for _ in range(CLASS_ID_LENGTH))
            if not frappe.db.exists("Class", candidate):
                self.name = candidate
                return
        frappe.throw("Unable to allocate Class ID after 20 attempts")

    def validate(self):
        if not self.academic_year:
            self.academic_year = get_current_academic_year()
        self.validate_unique_active_section()
        self.validate_monitor_in_roster()

    def validate_unique_active_section(self):
        if not self.active:
            return
        clash = frappe.db.exists(
            "Class",
            {
                "school": self.school,
                "grade": self.grade,
                "division": self.division,
                "course_vertical": self.course_vertical,
                "academic_year": self.academic_year,
                "active": 1,
                "name": ["!=", self.name],
            },
        )
        if clash:
            frappe.throw(
                f"An active class already exists for {self.school} / Grade {self.grade} / "
                f"{self.division} / {self.course_vertical} / {self.academic_year}"
            )

    def validate_monitor_in_roster(self):
        if not self.monitor:
            return
        roster_student_names = {row.student for row in self.students}
        if self.monitor not in roster_student_names:
            frappe.throw("Monitor must be a student already present in this class's roster")