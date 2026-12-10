"""
tap_lms/shared/__init__.py

Bootstrap: guarantees the bench app root (the directory that directly
contains this "shared" package) is on sys.path BEFORE any shared.xxx
submodule is imported, regardless of entrypoint.

WHY THIS LIVES HERE AND NOT IN tap_app/__init__.py OR
shared/internal/magic_link.py: those two already insert the same path,
but only run when something imports tap_app first, or when Frappe's
frappe.get_attr() dispatches directly into shared/internal/magic_link.py.
Neither of those happens for a standalone process like
feedback_handler/consumer_runner.py (started via supervisor/systemd,
never going through tap_app/__init__.py or tap_app/api/__init__.py first).

Putting the bootstrap in shared/__init__.py instead means it runs on the
FIRST import of the shared package from ANYWHERE -- Python always
executes a package's __init__.py before any of its submodules, so this
fires before the "from shared.config.secrets_cache import ..." style
imports deep in feedback_handler/rubric_eval_processor.py ->
shared/submission/review_result.py's chain ever get a chance to fail with
"No module named 'shared'".

This file lives at tap_lms/shared/__init__.py, so one dirname() call from
this file's own path reaches tap_lms/ (the bench app root that directly
contains this "shared" package) -- the same directory tap_app/__init__.py
and shared/internal/magic_link.py already insert, just computed with one
fewer dirname() hop since this file is one level shallower than those two.
"""

import os
import sys

_APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)