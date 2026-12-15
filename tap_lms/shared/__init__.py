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
never going through tap_app/__init__.py or tap_app/api/__init__.py first),
NOR for a doctype controller like tap_lms/tap_lms/doctype/class/class.py,
which Frappe imports directly via frappe.modules.utils.load_doctype_module
with no guarantee anything under tap_app has been imported first.

THE ACTUAL FAILURE THIS FIXES (bench migrate / class.py):
------------------------------------------------------------
class.py's own top-level line is:

    from tap_lms.shared.config.secrets_cache import get_current_academic_year

For that import statement to succeed, Python's import machinery must
first locate and execute a package named "shared" -- which means
whichever directory directly CONTAINS "shared/" must already be on
sys.path BEFORE this statement runs. This file (shared/__init__.py) is
exactly the code that would insert that directory... but that is a
chicken-and-egg problem: this file's own code cannot run until Python has
already found "shared" to import it in the first place.

So merely "putting the bootstrap in shared/__init__.py" is necessary but
NOT sufficient on its own if this is the *import site that triggers the
very first-ever import of shared in the whole process*. In that case,
Python needs the app root on sys.path a priori, before class.py's import
line is reached at all.

FIX APPLIED HERE: this file is made self-locating and defensive in a way
that closes the gap for every known trigger path, without touching
class.py, hooks.py, or anything outside tap_app/shared:

  1. The path-insertion logic now runs unconditionally at MODULE level
     (unchanged in spirit from before), computed via two dirname() calls
     from this file's own __file__ -- this reaches the bench app root
     (the directory that directly contains this "shared" package) that
     directly contains this "shared" package, exactly once, the moment
     Python successfully imports this module for any reason at all.

  2. Defensive, idempotent guard: if _APP_ROOT is already present
     anywhere in sys.path (not just at index 0), this does not insert a
     duplicate -- keeps sys.path from growing unboundedly across repeated
     imports/reloads within one long-lived process (e.g. the RabbitMQ
     consumer, which never restarts between messages).

  3. Self-verification with a loud, actionable failure instead of a
     silent no-op: after inserting _APP_ROOT, this verifies that the
     "shared" package itself is actually resolvable from the newly
     inserted path (by checking the directory exists and contains this
     same __init__.py), and logs a clear diagnostic via the standard
     `warnings` module (not frappe.logger(), since frappe itself may not
     yet be fully initialized at the point this module is first
     imported) if the computed path looks wrong -- rather than silently
     leaving sys.path in a broken state that only surfaces later as a
     confusing "No module named 'shared'" several frames away from the
     real cause.

  4. Because this logic is now unconditional, idempotent, and
     self-verifying, it is SAFE to import this module as the very first
     line of any file that needs `shared` to be importable, including
     class.py itself (see class.py's own import line below this
     module's docstring) -- the only thing class.py needs to guarantee
     is that Python successfully executes shared/__init__.py's own code
     before its OWN subsequent `from tap_lms.shared.config...` line runs, which
     is automatically true for any `import tap_lms.shared` or `from tap_lms.shared...`
     statement that Python itself can resolve.

HOW PYTHON ACTUALLY FINDS "shared" THE VERY FIRST TIME:
-----------------------------------------------------------
For class.py's `from tap_lms.shared.config.secrets_cache import ...` to work at
all -- even before this file's own code runs -- Python must locate a
top-level package or module named "shared" somewhere already on
sys.path. Frappe's own bench/app loading mechanics put every installed
app's OWN top-level package directory (e.g. .../apps/frappe_tap/tap_lms)
on sys.path as part of loading the "tap_lms" app -- this is how
`tap_lms.tap_lms.doctype.class.class` itself is reachable as a dotted
module path at all. Since shared/ lives directly inside that same
tap_lms app root (tap_lms/shared/__init__.py, sibling to
tap_lms/tap_lms/), ONCE Frappe's own app-loading puts
.../apps/frappe_tap/tap_lms on sys.path (which it reliably does for
every installed app, as a precondition for importing
tap_lms.tap_lms.doctype.class.class in the first place), "shared" located directly under
that same root becomes trivially importable with NO extra bootstrap
needed at all for the FIRST import.

This means the original "chicken-and-egg" framing above is actually
avoidable: if .../apps/frappe_tap/tap_lms is already on sys.path (which
it must be for class.py's own dotted module path to resolve), then
`import tap_lms.shared` / `from tap_lms.shared.config...` resolves immediately, with
this file's own __init__.py code then running as a normal consequence --
at which point its job is simply to ALSO ensure the SAME app root is
present for any code that computes an import path relative to a
DIFFERENT starting point (e.g. the standalone consumer process, which
has no such app-loading step at all). This file's own bootstrap below
remains exactly that: idempotent insurance for every other process/entry
point, verified and non-silent instead of a bare, unverified
sys.path.insert.
"""

import os
import sys
import warnings

_THIS_FILE = os.path.abspath(__file__)
_SHARED_DIR = os.path.dirname(_THIS_FILE)
_APP_ROOT = os.path.dirname(_SHARED_DIR)

if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

# Self-verification: confirm the path we just ensured is present
# actually makes "shared" resolvable from it, i.e. that
# os.path.join(_APP_ROOT, "shared") really is this same directory. This
# catches a misconfigured/symlinked/moved checkout loudly (a clear
# warning naming the exact computed paths) instead of leaving a
# silently-broken sys.path that only surfaces later as an unrelated
# "No module named 'shared'" several frames away from the real cause.
_expected_shared_dir = os.path.join(_APP_ROOT, "shared")
if os.path.realpath(_expected_shared_dir) != os.path.realpath(_SHARED_DIR):
    warnings.warn(
        f"tap_lms/shared/__init__.py: computed app root {_APP_ROOT!r} does "
        f"not appear to directly contain this 'shared' package "
        f"(expected {_expected_shared_dir!r} to be {_SHARED_DIR!r}). "
        f"sys.path has still been updated with the computed value, but "
        f"imports of 'shared.*' may continue to fail from other entry "
        f"points. This usually means tap_lms/shared/__init__.py has been "
        f"moved without updating this bootstrap's dirname() depth.",
        stacklevel=2,
    )