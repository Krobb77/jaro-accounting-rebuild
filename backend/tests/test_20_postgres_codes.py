"""PostgreSQL-only: concurrent code verification under pg_advisory_xact_lock.

The default suite runs on SQLite, where the lock backend is a process-local
threading lock; the production path (``PostgresAdvisoryLockBackend``) never
runs there. These tests run it for real and are SKIPPED unless
``JARO_TEST_POSTGRES_URL`` names a throwaway server, e.g.::

    JARO_TEST_POSTGRES_URL='postgresql+psycopg2://postgres@/postgres?host=/tmp/pg&port=55432'

G1 still holds: the URL is used only to CREATE and DROP a uniquely named
scratch database (``jaro_t_<random>``); no test touches the database the URL
itself names, and DATABASE_URL is not read. The connecting role needs
CREATEDB (citext is a trusted extension, so the database owner can create it).

Each simulated request follows the verify route: its own session,
``verify_booking_code`` (or ``verify_code``), set ``code_verified_at`` on ok,
then commit. The helper commits inside the lock (attempt counter and kill
must survive the route's error response), which on PostgreSQL ends the
transaction and so releases the xact-scoped lock early; these tests show
that leaves the counter exact and no advisory lock behind.
"""

from __future__ import annotations

import os
import sys
import threading
import uuid
import warnings
from datetime import timedelta

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

PG_URL = os.environ.get("JARO_TEST_POSTGRES_URL", "")

if not PG_URL:
    pytest.skip("JARO_TEST_POSTGRES_URL not set: PostgreSQL-only tests skipped",
                allow_module_level=True)
pytest.importorskip("psycopg2", reason="psycopg2 not installed: PostgreSQL-only tests skipped")

from alembic import command as alembic_command  # noqa: E402
from alembic.config import Config  # noqa: E402
from sqlalchemy import create_engine, select, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.exc import OperationalError, SAWarning  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app import advisory, codes  # noqa: E402
from app import booking as booking_lib  # noqa: E402
from app.db import new_uuid7, utcnow  # noqa: E402
from app.models import Booking, SmsCode  # noqa: E402

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
THREADS = 8


@pytest.fixture(scope="module")
def pg_engine():
    admin_url = make_url(PG_URL)
    if admin_url.get_backend_name() != "postgresql":
        pytest.skip("JARO_TEST_POSTGRES_URL is not a postgresql URL")
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        conn = admin.connect()
    except OperationalError as exc:
        admin.dispose()
        pytest.skip(f"PostgreSQL server not reachable: {exc.orig}")
    name = f"jaro_t_{uuid.uuid4().hex[:12]}"
    conn.execute(text(f"CREATE DATABASE {name} ENCODING 'UTF8' TEMPLATE template0"))
    url = admin_url.set(database=name)
    try:
        # A fresh database with no extensions: migrating it is itself the
        # first check (0001 must create citext, which CIText columns need).
        cfg = Config()
        cfg.set_main_option("script_location", os.path.join(BACKEND_DIR, "alembic"))
        # "%" is ConfigParser interpolation; escape the URL-quoted characters.
        cfg.set_main_option("sqlalchemy.url",
                            url.render_as_string(hide_password=False).replace("%", "%%"))
        alembic_command.upgrade(cfg, "head")
        engine = create_engine(url, pool_size=THREADS + 2, max_overflow=0)
        yield engine
        engine.dispose()
    finally:
        conn.execute(text(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)"))
        conn.close()
        admin.dispose()


@pytest.fixture()
def sf(pg_engine):
    return sessionmaker(bind=pg_engine, autoflush=False, expire_on_commit=False)


_hour = iter(range(10_000))


def _booking_with_code(sf):
    s = sf()
    try:
        start = (utcnow().replace(minute=0, second=0, microsecond=0)
                 + timedelta(days=60, hours=next(_hour)))
        b = Booking(id=new_uuid7(), reference_number="T" + uuid.uuid4().hex[:12],
                    event_code="free-30-min-consultation", slot_start=start,
                    slot_end=start + timedelta(minutes=30), guest_timezone="America/Regina",
                    guest_name="PG Test", guest_email=f"pg{uuid.uuid4().hex[:8]}@example.com",
                    payload_hash="0" * 64)
        s.add(b)
        s.flush()
        raw, _ = booking_lib.issue_booking_code(s, booking_id=b.id, email=b.guest_email,
                                                enforce_cooldown=False)
        s.commit()
        return b.id, b.guest_email, raw
    finally:
        s.close()


def _concurrently(fn, args_list):
    out, errors = [], []
    barrier = threading.Barrier(len(args_list))

    def run(args):
        try:
            barrier.wait()
            with warnings.catch_warnings():
                warnings.simplefilter("error", SAWarning)
                out.append(fn(*args))
        except Exception as exc:  # noqa: BLE001 - surfaced by the assert below
            errors.append(repr(exc))

    threads = [threading.Thread(target=run, args=(a,)) for a in args_list]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    return out


def _route_like_booking(sf, locks, booking_id, code):
    vdb = sf()
    try:
        booking = vdb.get(Booking, booking_id)
        outcome = booking_lib.verify_booking_code(vdb, booking_id=booking_id, code=code,
                                                  lock_backend=locks)
        if outcome.ok:
            booking.code_verified_at = utcnow()
        vdb.commit()
        return outcome.code
    except Exception:
        vdb.rollback()
        raise
    finally:
        vdb.close()


def _route_like_shared(sf, locks, target, code):
    vdb = sf()
    try:
        result = codes.verify_code(vdb, scope="booking_verify", target=target, code=code,
                                   lock_backend=locks)
        vdb.commit()
        return result.reason
    except Exception:
        vdb.rollback()
        raise
    finally:
        vdb.close()


def _row(sf, booking_id):
    s = sf()
    try:
        return s.execute(select(SmsCode).where(SmsCode.booking_id == booking_id)).scalars().one()
    finally:
        s.close()


def _advisory_locks_held(pg_engine):
    with pg_engine.connect() as c:
        return c.execute(text(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND database = "
            "(SELECT oid FROM pg_database WHERE datname = current_database())"
        )).scalar()


def _wrong(raw):
    return "000000" if raw != "000000" else "111111"


def test_migrations_install_citext_on_a_fresh_database(pg_engine):
    with pg_engine.connect() as c:
        assert c.execute(text("SELECT 1 FROM pg_extension WHERE extname = 'citext'")).scalar() == 1
        assert c.execute(text(
            "SELECT data_type FROM information_schema.columns "
            "WHERE table_name = 'portal_users' AND column_name = 'email'"
        )).scalar() == "USER-DEFINED"  # citext


def test_backend_is_postgres(pg_engine):
    assert isinstance(advisory.get_backend(pg_engine), advisory.PostgresAdvisoryLockBackend)


@pytest.mark.parametrize("verify", ["booking", "shared"])
def test_concurrent_wrong_guesses_count_exactly(pg_engine, sf, verify):
    locks = advisory.get_backend(pg_engine)
    for _ in range(3):
        bid, email, raw = _booking_with_code(sf)
        if verify == "booking":
            out = _concurrently(_route_like_booking,
                                [(sf, locks, bid, _wrong(raw))] * THREADS)
        else:
            out = _concurrently(_route_like_shared,
                                [(sf, locks, email, _wrong(raw))] * THREADS)
        row = _row(sf, bid)
        assert row.attempts == min(THREADS, row.max_attempts)
        assert row.consumed_at is not None
        # Four counted misses, then the kill; later requests meet a dead code
        # (booking: the attempts pre-check; shared: no live row).
        assert out.count("invalid_code") == row.max_attempts - 1
        assert out.count("code_attempts_exceeded") >= 1
        if verify == "shared":
            assert out.count("code_attempts_exceeded") == 1
            assert out.count("code_consumed") == THREADS - row.max_attempts
        else:
            assert out.count("code_attempts_exceeded") == THREADS - row.max_attempts + 1
        assert _advisory_locks_held(pg_engine) == 0


@pytest.mark.parametrize("verify", ["booking", "shared"])
def test_concurrent_right_code_verifies_once(pg_engine, sf, verify):
    locks = advisory.get_backend(pg_engine)
    for _ in range(5):
        bid, email, raw = _booking_with_code(sf)
        if verify == "booking":
            out = _concurrently(_route_like_booking, [(sf, locks, bid, raw)] * 2)
            assert sorted(out) == ["invalid_code", "ok"]
        else:
            out = _concurrently(_route_like_shared, [(sf, locks, email, raw)] * 2)
            assert sorted(out) == ["code_consumed", "ok"]
        assert _row(sf, bid).attempts == 0
        assert _advisory_locks_held(pg_engine) == 0
