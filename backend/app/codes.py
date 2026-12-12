"""6-digit verification-code service (F5).

CSPRNG codes, 10-minute default TTL, SHA-256 digest storage, atomic
single-use consume under an advisory lock, 5 attempts then dead. One table
(``sms_codes``); the scope column + CHECK matrix keeps the shapes separate
(B4). Booking verification is the only user: the ``mfa_sms`` issue/verify
path went with client 2FA (DECISIONS.md "Client 2FA removed entirely"), and
password reset uses link tokens (``password_resets``). Callers do their own
lookup under their own advisory lock and judge the row with
``check_candidate``.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select

from . import advisory
from .db import constant_time_compare, sha256_hex, utcnow, new_uuid7
from .models import SmsCode

CODE_TTL_MINUTES = 10
CODE_MAX_ATTEMPTS = 5


def new_code() -> str:
    """Mint a 6-digit code from a CSPRNG (no modulo bias)."""
    return f"{secrets.randbelow(1_000_000):06d}"


def code_digest(raw: str) -> str:
    return sha256_hex("jaro-code-v1", raw)


def target_hash(target: str) -> str:
    """PII-safe target reference (A6): the email/phone never sits raw in the row."""
    return sha256_hex("jaro-code-target-v1", target.strip().lower())


@dataclass
class CodeResult:
    ok: bool
    reason: str  # ok | invalid_code | code_expired | code_attempts_exceeded | code_consumed


def issue_code(
    db,
    *,
    scope: str,
    target: str,
    booking_id: str | None = None,
    user_id: str | None = None,
    ttl_minutes: int = CODE_TTL_MINUTES,
    max_attempts: int = CODE_MAX_ATTEMPTS,
    lock_backend: advisory.AdvisoryLockBackend | None = None,
    supersede_prior: bool = True,
) -> str:
    """Issue a code; returns the RAW code (the caller delivers it).

    Prior live codes of the same scope and the same owner (the booking, or
    the user: the scope CHECK gives each row exactly one) are superseded so
    only the newest code is valid — resend never leaves two live codes.
    Not keyed by target: two pending booking intents for one email each
    keep their own code (codes are intent-scoped, DECISIONS-backend.md
    item 2).
    """
    thash = target_hash(target)
    raw = new_code()
    now = utcnow()
    if supersede_prior:
        owner = (SmsCode.booking_id == booking_id if booking_id is not None
                 else SmsCode.user_id == user_id)
        prior = db.execute(
            select(SmsCode).where(
                SmsCode.scope == scope,
                owner,
                SmsCode.consumed_at.is_(None),
            )
        ).scalars()
        for row in prior:
            row.consumed_at = now
    db.add(
        SmsCode(
            id=new_uuid7(),
            scope=scope,
            target_hash=thash,
            booking_id=booking_id,
            user_id=user_id,
            code_hash=code_digest(raw),
            expires_at=now + timedelta(minutes=ttl_minutes),
            max_attempts=max_attempts,
        )
    )
    db.flush()
    return raw


def check_candidate(db, row: SmsCode, code: str, now) -> CodeResult:
    """Judge one candidate code row: the per-row rule shared by every lookup.

    The caller owns the lookup and holds its advisory lock (booking's
    ``verify_booking_code``: the newest row of the intent, any state). Already consumed
    (used, superseded or killed) -> ``code_consumed`` whatever its age: a used
    code is a replay, and its ``consumed_at`` keeps the moment it was really
    consumed. Expired -> consume and ``code_expired``; wrong guess ->
    ``attempts += 1``, and the guess that reaches ``max_attempts`` kills the
    code (``code_attempts_exceeded``); otherwise ``invalid_code``. Right guess
    -> consume and ``ok``.
    """
    if row.consumed_at is not None:
        return CodeResult(False, "code_consumed")
    if row.expires_at <= now:
        row.consumed_at = now
        db.flush()
        return CodeResult(False, "code_expired")
    if not constant_time_compare(code_digest(code.strip()), row.code_hash):
        row.attempts += 1
        if row.attempts >= row.max_attempts:
            row.consumed_at = now
            db.flush()
            # Security-critical: persist the kill even though the caller
            # will fail the request (see _consume_login_challenge for the
            # rationale — brute-force protection must survive rollback).
            db.commit()
            return CodeResult(False, "code_attempts_exceeded")
        db.flush()
        # Same rationale: the attempt counter must survive the caller's
        # rollback, or wrong guesses are free.
        db.commit()
        return CodeResult(False, "invalid_code")
    row.consumed_at = now
    db.flush()
    return CodeResult(True, "ok")
