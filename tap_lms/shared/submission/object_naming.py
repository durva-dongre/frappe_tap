"""
shared/submission/object_naming.py

NEW OBJECT-KEY SHAPE (this revision):
    submissions/tapapp{submission_id}_{media_type}.{ext}
    e.g. submissions/tapapp0a193640eb_image.jpg

Replaces the old shape (tapapp/{assignment_id}/{student_id}/{submission_id}.{ext}).
assignment_id/student_id/attempt are kept as accepted-but-unused parameters
on build_object_key so every existing call site keeps compiling unchanged —
they are not embedded in the key string anymore.

BACKWARD COMPATIBILITY (critical): existing rows already have the OLD shape
stored in Submission.submission_url. parse_object_key (OBJECT_KEY_RE) now
matches ONLY the new shape going forward — this is what the Worker's own
request_upload now mints, and what a correctly-shaped read should expect.
For reading OLD data, use parse_object_key_any_shape (tries the new shape
first, then falls back to the legacy shape) — resolve_wire_submission_id
below has been updated to call this instead of the strict parse_object_key,
so old submissions keep resolving their Worker-shaped id correctly forever,
with no need to migrate/rewrite existing GCS objects.

R2 reads (worker/src/storage/r2.ts) are shape-agnostic — they sign whatever
key string is stored in D1's gallery_items.object_key, so old gallery rows
keep working forever as-is with no compatibility work needed on that side.

ASSIGNMENT_ID_KEY_SEGMENT_MAX_LEN is removed — it only ever bounded the
assignment_id segment of the old key shape, which no longer exists.
"""

from __future__ import annotations

import re

from tap_lms.shared.errors import InvalidInput

# ─────────────────────────────────────────────────────────────────────────
# NEW shape: submissions/tapapp{submission_id}_{media_type}.{ext}
# ─────────────────────────────────────────────────────────────────────────
OBJECT_KEY_RE = re.compile(
    r"^submissions/tapapp(?P<submission_id>[a-z2-7]{6,16})_"
    r"(?P<media_type>image|video)\.(?P<ext>[a-z0-9]{1,10})$"
)

# ─────────────────────────────────────────────────────────────────────────
# LEGACY shape, kept ONLY for reading pre-existing data:
#   tapapp/{assignment_id}/{student_id}/{submission_id}.{ext}
# Matches the Worker's own OLD, space-tolerant GCS-key character class
# exactly: assignment_id/student_id {3,80} chars, [A-Za-z0-9_ -].
# ─────────────────────────────────────────────────────────────────────────
_LEGACY_OBJECT_KEY_RE = re.compile(
    r"^tapapp/(?P<assignment_id>[A-Za-z0-9_ -]{3,80})/"
    r"(?P<student_id>[A-Za-z0-9_ -]{3,80})/"
    r"(?P<submission_id>[a-z2-7]{6,16})\.(?P<ext>[a-z0-9]{1,10})$"
)

_KEY_SEGMENT_DISALLOWED_CHARS = re.compile(r"[^A-Za-z0-9_-]")
_SCOPE_VALUE_DISALLOWED_CHARS = re.compile(r"[^a-z0-9-]+")

EXT_FOR_SUBMISSION_TYPE = {"image": "webp", "video": "mp4"}
CONTENT_TYPE_FOR_SUBMISSION_TYPE = {"image": "image/webp", "video": "video/mp4"}
SUBMISSION_TYPE_FOR_EXT = {v: k for k, v in EXT_FOR_SUBMISSION_TYPE.items()}

EXT_TO_SUBMISSION_TYPE = {
    "webp": "image",
    "jpg": "image",
    "jpeg": "image",
    "png": "image",
    "heic": "image",
    "mp4": "video",
    "mov": "video",
    "webm": "video",
    "3gp": "video",
}

CONTENT_TYPE_TO_SUBMISSION_TYPE = {
    "image/webp": "image",
    "image/jpeg": "image",
    "image/png": "image",
    "image/heic": "image",
    "video/mp4": "video",
    "video/quicktime": "video",
    "video/webm": "video",
    "video/3gpp": "video",
}

_GCS_URL_PREFIX = "https://storage.googleapis.com/"


def sanitize_key_segment(value: str) -> str:
    """Kept for any other importer (e.g. gallery_promotion.py's
    _build_index_row still sanitizes assignment_id for the D1 scope
    column, which is unrelated to the object-key shape itself). No longer
    used by build_object_key, since there is no assignment_id/student_id
    segment left in the key to sanitize."""
    if not value:
        return value
    return _KEY_SEGMENT_DISALLOWED_CHARS.sub("-", value.strip())


def normalize_assignment_id_for_scope(value: str | None) -> str | None:
    """Unchanged — still the one normalization assignment_id goes through
    before being stored as (or compared against) a D1/gallery scope value.
    Entirely independent of the object-key shape change."""
    if not value:
        return None
    return sanitize_key_segment(value)


def sanitize_scope_value(value: str | None) -> str | None:
    """Unchanged — sanitizes state/district/school for the gallery's D1
    scope columns. Independent of the object-key shape change."""
    if not value:
        return None
    collapsed = _SCOPE_VALUE_DISALLOWED_CHARS.sub("-", value.strip().lower())
    stripped = collapsed.strip("-")
    return stripped or None


def build_object_key(
    submission_id: str,
    media_type: str,
    ext: str,
    assignment_id: str | None = None,
    student_id: str | None = None,
    attempt: int | None = None,
) -> str:
    """Builds the new-shape object key:
    submissions/tapapp{submission_id}_{media_type}.{ext}

    assignment_id/student_id/attempt are accepted-but-unused — kept so
    every existing call site (shared/jobs/gallery_promotion_sweep.py,
    shared/storage/gallery_r2_promotion.py, shared/storage/
    gallery_promotion.py) keeps compiling and calling this the same way,
    without needing to strip those arguments out everywhere at once.
    """
    return f"submissions/tapapp{submission_id}_{media_type}.{ext}"


def parse_object_key(object_key: str) -> dict:
    """Parses the NEW object-key shape only. Raises InvalidInput for
    anything else, including a legacy-shaped key — use
    parse_object_key_any_shape for a read path that must tolerate both
    shapes (pre-existing data)."""
    m = OBJECT_KEY_RE.match(object_key or "")
    if not m:
        raise InvalidInput("object_key does not match the expected shape")
    d = m.groupdict()
    d["attempt"] = 1
    return d


def parse_object_key_any_shape(object_key: str) -> dict | None:
    """Tries the current (new) shape first, then the legacy (pre-rename)
    shape. Returns None instead of raising -- callers treat this exactly
    like 'could not resolve', same as before this change.

    This is the ONLY function that should ever be used to read an
    object_key embedded in EXISTING, already-stored data (i.e.
    Submission.submission_url) where the row could have been written
    either before or after this rename. New writes always use the new
    shape (build_object_key above); this function exists purely for
    backward-compatible reads.

    Returned dict always has "submission_id" and "attempt" (fixed at 1).
    For a new-shape match it also has "media_type" and "ext"; for a
    legacy-shape match it has "assignment_id", "student_id", "ext", and
    "media_type" set to None (the legacy shape never encoded media_type
    in the key at all).
    """
    m = OBJECT_KEY_RE.match(object_key or "")
    if m:
        d = m.groupdict()
        d["attempt"] = 1
        return d

    m = _LEGACY_OBJECT_KEY_RE.match(object_key or "")
    if m:
        d = m.groupdict()
        d.setdefault("media_type", None)
        d["attempt"] = 1
        return d

    return None


def submission_type_from_ext(ext: str) -> str | None:
    if not ext:
        return None
    return EXT_TO_SUBMISSION_TYPE.get(ext.strip().lower())


def submission_type_from_content_type(content_type: str | None) -> str | None:
    if not content_type:
        return None
    base = content_type.split(";", 1)[0].strip().lower()
    return CONTENT_TYPE_TO_SUBMISSION_TYPE.get(base)


def ext_for_submission_type(submission_type: str) -> str | None:
    return EXT_FOR_SUBMISSION_TYPE.get(submission_type)


def extract_object_key_from_submission_url(submission_url: str | None) -> str | None:
    """Unchanged behavior — pure string parsing of the GCS URL, independent
    of which object-key shape lives inside it."""
    parsed = extract_gcs_bucket_and_key(submission_url)
    return parsed[1] if parsed else None


def extract_gcs_bucket_and_key(gcs_url: str | None) -> tuple[str, str] | None:
    """Unchanged — generic "https://storage.googleapis.com/{bucket}/{key...}"
    parsing, for any bucket, independent of object-key shape."""
    if not gcs_url or not isinstance(gcs_url, str):
        return None

    trimmed = gcs_url.strip()
    if not trimmed or trimmed.lower() in ("null", "none"):
        return None

    if not trimmed.startswith(_GCS_URL_PREFIX):
        return None

    rest = trimmed[len(_GCS_URL_PREFIX):]
    parts = rest.split("/", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None

    bucket = parts[0]
    object_key = parts[1].split("?", 1)[0]
    if not object_key:
        return None

    return bucket, object_key


def resolve_wire_submission_id(sub) -> str:
    """The one function every READ of an EXISTING submission should call to
    get its Worker-shaped submission_id.

    CHANGED: now calls parse_object_key_any_shape (not the strict
    parse_object_key), so a submission whose submission_url still carries
    the OLD object-key shape (written before this rename) keeps resolving
    its real Worker-minted id instead of silently falling back to the
    Frappe autoname. New-shape rows resolve exactly as before.

    Accepts either a Frappe Document (attribute access) or a plain dict.
    Never raises: a submission_url that fails to parse under EITHER shape
    is treated exactly like a missing one, falling through to the Frappe
    autoname (sub.name / sub["name"]) -- correct and expected for a
    submission whose async upload job hasn't populated submission_url yet.
    """
    if isinstance(sub, dict):
        submission_url = sub.get("submission_url")
        name = sub.get("name")
    else:
        submission_url = getattr(sub, "submission_url", None)
        name = getattr(sub, "name", None)

    object_key = extract_object_key_from_submission_url(submission_url)
    if object_key:
        parsed = parse_object_key_any_shape(object_key)
        if parsed:
            return parsed["submission_id"]

    return name