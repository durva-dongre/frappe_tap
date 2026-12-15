
from __future__ import annotations

import time
import uuid

import jwt

from tap_lms.shared.config.secrets_cache import (
    get_jwt_secret,
    get_jwt_algorithm,
    get_school_token_ttl_seconds,
    get_phone_token_ttl_seconds,
)
from tap_lms.shared.errors import Unauthorized

# Two token kinds in this module: "school" (pre-confirm, issued by
# school.resolve, TTL configured via
# Shared Settings.school_token_ttl_seconds -- default 30 days, a long-lived
# credential here rather than a short pre-confirm token) and "student"
# (post-confirm session, issued once a student is confirmed/created).
# Reuses the same jwt_secret / jwt_algorithm Shared Settings fields
# shared.auth.jwt_tokens already uses for the phone token -- generic JWT
# signing config, not specific to this one flow.


def issue_school_token(school: str) -> str:
    algorithm = get_jwt_algorithm()
    ttl = get_school_token_ttl_seconds()
    now = int(time.time())
    claims = {"typ": "school", "school": school, "iat": now, "jti": uuid.uuid4().hex}
    if ttl > 0:
        claims["exp"] = now + ttl
    return jwt.encode(claims, get_jwt_secret(), algorithm=algorithm)


def verify_school_token(token: str) -> dict:
    algorithm = get_jwt_algorithm()
    try:
        claims = jwt.decode(token, get_jwt_secret(), algorithms=[algorithm])
    except jwt.ExpiredSignatureError:
        raise Unauthorized("school token expired", error_code="token_expired")
    except jwt.InvalidTokenError:
        raise Unauthorized("school token invalid", error_code="token_invalid")
    if claims.get("typ") != "school" or not claims.get("school"):
        raise Unauthorized("school token invalid", error_code="token_invalid")
    return claims


def issue_student_session_token(student_id: str) -> str:
    """Mirrors shared.auth.jwt_tokens.issue_phone_token's own claim shape,
    with typ="student" and sid instead of typ="phone"/phone. Reuses
    get_phone_token_ttl_seconds() rather than inventing a third TTL
    setting."""
    algorithm = get_jwt_algorithm()
    now = int(time.time())
    ttl = get_phone_token_ttl_seconds()
    claims = {"typ": "student", "sid": student_id, "iat": now, "jti": uuid.uuid4().hex}
    if ttl > 0:
        claims["exp"] = now + ttl
    return jwt.encode(claims, get_jwt_secret(), algorithm=algorithm)


def verify_student_session_token(token: str) -> dict:
    """Companion verifier for issue_student_session_token, kept here for
    symmetry even though confirm.py only mints this token today -- any
    future route authenticating an already-issued student session can
    use this instead of re-implementing it."""
    algorithm = get_jwt_algorithm()
    try:
        claims = jwt.decode(token, get_jwt_secret(), algorithms=[algorithm])
    except jwt.ExpiredSignatureError:
        raise Unauthorized("session token expired", error_code="token_expired")
    except jwt.InvalidTokenError:
        raise Unauthorized("session token invalid", error_code="token_invalid")
    if claims.get("typ") != "student" or not claims.get("sid"):
        raise Unauthorized("session token invalid", error_code="token_invalid")
    return claims