"""DONE 10 — 6-digit code service (F5).

- 5 wrong attempts -> code dead (code_attempts_exceeded).
- Replay after consume -> rejected.
- Expired code -> rejected.
"""

from __future__ import annotations

import os
import sys
from datetime import timedelta

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from sqlalchemy import select as sa_select
from sqlalchemy import text as sa_text

from app import advisory, codes  # noqa: E402
from app.db import new_uuid7, utcnow  # noqa: E402
from app.models import Booking, PortalUser, SmsCode  # noqa: E402


def _locks():
    return advisory.ThreadingAdvisoryLockBackend()


def _booking_id(db):
    """A real bookings row: sms_codes.booking_id is a foreign key, which
    PostgreSQL enforces (SQLite here does not)."""
    start = utcnow().replace(microsecond=0) + timedelta(days=30)
    b = Booking(id=new_uuid7(), reference_number="T" + new_uuid7()[-12:],
                event_code="free-30-min-consultation", slot_start=start,
                slot_end=start + timedelta(minutes=30), guest_timezone="America/Regina",
                guest_name="Code Test", guest_email="code-test@example.com", payload_hash="0" * 64)
    db.add(b)
    db.flush()
    return b.id


def _user_id(db):
    """A real portal_users row, for sms_codes.user_id (a foreign key)."""
    u = PortalUser(id=new_uuid7(), role="client", email=f"code-{new_uuid7()[-12:]}@example.com",
                   password_hash="x", status="active")
    db.add(u)
    db.flush()
    return u.id


def _newest(db, booking_id):
    """The candidate row as verify_booking_code looks it up."""
    return db.execute(
        sa_select(SmsCode).where(SmsCode.booking_id == booking_id)
        .order_by(SmsCode.created_at.desc()).limit(1)
    ).scalars().one()


def test_happy_path_and_replay_rejected(db):
    b1 = _booking_id(db)
    raw = codes.issue_code(db, scope="booking_verify", target="Guest@Example.com",
                           booking_id=b1, lock_backend=_locks())
    assert len(raw) == 6 and raw.isdigit()
    row = _newest(db, b1)
    result = codes.check_candidate(db, row, raw, utcnow())
    assert result.ok and result.reason == "ok"
    assert row.consumed_at is not None
    # Replay after consume -> rejected.
    again = codes.check_candidate(db, row, raw, utcnow())
    assert not again.ok and again.reason == "code_consumed"


def test_five_wrong_attempts_kills_code(db):
    b2 = _booking_id(db)
    raw = codes.issue_code(db, scope="booking_verify", target="victim@example.com",
                           booking_id=b2, lock_backend=_locks())
    wrong = "000000" if raw != "000000" else "111111"
    row = _newest(db, b2)
    reasons = [codes.check_candidate(db, row, wrong, utcnow()).reason for _ in range(5)]
    assert reasons[:4] == ["invalid_code"] * 4
    assert reasons[4] == "code_attempts_exceeded"
    assert row.attempts == 5 and row.consumed_at is not None
    # Even the right code is now dead.
    r = codes.check_candidate(db, row, raw, utcnow())
    assert not r.ok and r.reason == "code_consumed"


def test_expired_code_rejected(db):
    u1 = _user_id(db)
    raw = codes.issue_code(db, scope="mfa_sms", target="+17782274891", user_id=u1,
                           ttl_minutes=10, lock_backend=_locks())
    # Backdate past the TTL.
    db.execute(
        sa_text("UPDATE sms_codes SET expires_at = :past"),
        {"past": utcnow() - timedelta(minutes=1)},
    )
    db.flush()
    row = db.execute(sa_select(SmsCode).where(SmsCode.user_id == u1)).scalars().one()
    db.refresh(row)
    now = utcnow()
    r = codes.check_candidate(db, row, raw, now)
    assert not r.ok and r.reason == "code_expired"
    assert row.consumed_at == now  # an expired live code is retired


def test_check_candidate_consumed_wins_over_expired(db):
    """The per-row rule: an already consumed row is ``code_consumed`` whatever
    its age, and judging it never rewrites ``consumed_at``."""
    u2 = _user_id(db)
    raw = codes.issue_code(db, scope="mfa_sms", target="+17782274892", user_id=u2,
                           lock_backend=_locks())
    row = db.execute(sa_select(SmsCode)).scalars().one()
    used_at = utcnow() - timedelta(minutes=20)
    row.consumed_at = used_at
    row.expires_at = utcnow() - timedelta(minutes=5)
    db.flush()
    result = codes.check_candidate(db, row, raw, utcnow())
    assert not result.ok and result.reason == "code_consumed"
    assert row.consumed_at == used_at


def test_code_storage_is_digest_only(db):
    b3 = _booking_id(db)
    raw = codes.issue_code(db, scope="booking_verify", target="digest@example.com",
                           booking_id=b3, lock_backend=_locks())
    row = db.execute(
        sa_text("SELECT code_hash, target_hash FROM sms_codes")
    ).fetchall()
    blob = " ".join(f"{a} {b}" for a, b in row)
    assert raw not in blob
    assert "digest@example.com" not in blob  # target is hashed too (A6)


def test_resend_supersedes_prior_code(db):
    b4 = _booking_id(db)
    first = codes.issue_code(db, scope="booking_verify", target="re@example.com",
                             booking_id=b4, lock_backend=_locks())
    second = codes.issue_code(db, scope="booking_verify", target="re@example.com",
                              booking_id=b4, lock_backend=_locks())
    assert first != second
    rows = db.execute(
        sa_select(SmsCode).where(SmsCode.booking_id == b4).order_by(SmsCode.created_at)
    ).scalars().all()
    assert len(rows) == 2
    assert rows[0].consumed_at is not None  # superseded
    assert codes.check_candidate(db, rows[0], first, utcnow()).reason == "code_consumed"
    assert _newest(db, b4) is rows[1]
    assert codes.check_candidate(db, rows[1], second, utcnow()).ok
