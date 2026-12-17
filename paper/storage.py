from collections import deque
from contextlib import contextmanager, nullcontext
from pathlib import Path
import gzip
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from sqlalchemy import create_engine, event, String, Text, Integer, BigInteger, ForeignKey, UniqueConstraint, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, Session
from sqlalchemy.types import TypeDecorator
from .common import canonical, now_ms, Problem


class Document(TypeDecorator):
    impl = Text
    cache_ok = True
    def process_bind_param(self, value, dialect):
        return canonical(value) if value is not None else None
    def process_result_value(self, value, dialect):
        return json.loads(value) if value is not None else None


class Base(DeclarativeBase):
    pass


class Service(Base):
    __tablename__ = "service"
    id: Mapped[int] = mapped_column(primary_key=True)
    schema_version: Mapped[int] = mapped_column(default=1)
    mode: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="not_ready")
    epoch: Mapped[int] = mapped_column(BigInteger, default=1)
    reason: Mapped[str] = mapped_column(Text, default="initializing")


class Account(Base):
    __tablename__ = "accounts"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    course: Mapped[str] = mapped_column(String(80), index=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    state: Mapped[dict] = mapped_column(Document)
    version: Mapped[int] = mapped_column(BigInteger, default=0)
    sequence: Mapped[int] = mapped_column(BigInteger, default=0)
    accepted_ms: Mapped[int] = mapped_column(BigInteger, default=0)
    generation: Mapped[int] = mapped_column(BigInteger, default=0)
    execution_epoch: Mapped[int] = mapped_column(BigInteger, default=1)
    worker_fence: Mapped[int] = mapped_column(BigInteger, default=0)
    intake: Mapped[int] = mapped_column(Integer, default=1)
    created_ms: Mapped[int] = mapped_column(BigInteger)


class Credential(Base):
    __tablename__ = "credentials"
    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    email: Mapped[str] = mapped_column(String(254), index=True)
    role: Mapped[str] = mapped_column(String(20))
    account_id: Mapped[str | None] = mapped_column(ForeignKey("accounts.id"), nullable=True)
    course: Mapped[str] = mapped_column(String(80))
    active: Mapped[int] = mapped_column(default=1)


class LoginSession(Base):
    __tablename__ = "login_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    key_hash: Mapped[str] = mapped_column(ForeignKey("credentials.key_hash"))
    csrf_hash: Mapped[str] = mapped_column(String(64))
    expires_ms: Mapped[int] = mapped_column(BigInteger)


class Snapshot(Base):
    __tablename__ = "research_snapshots"
    id: Mapped[str] = mapped_column(String(90), primary_key=True)
    universe_version: Mapped[str] = mapped_column(String(90))
    cutoff_ms: Mapped[int] = mapped_column(BigInteger, index=True)
    published_ms: Mapped[int] = mapped_column(BigInteger)
    data: Mapped[dict] = mapped_column(Document)


class Signal(Base):
    __tablename__ = "signals"
    __table_args__ = (UniqueConstraint("account_id", "signal_id"), UniqueConstraint("account_id", "sequence"))
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True)
    signal_id: Mapped[str] = mapped_column(String(100))
    sequence: Mapped[int] = mapped_column(BigInteger)
    body: Mapped[dict] = mapped_column(Document)
    raw: Mapped[str] = mapped_column(Text)
    body_hash: Mapped[str] = mapped_column(String(64))
    channel: Mapped[str] = mapped_column(String(10))
    received_ms: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(40))


class Job(Base):
    __tablename__ = "execution_outbox"
    id: Mapped[str] = mapped_column(ForeignKey("signals.id"), primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True)
    service_epoch: Mapped[int] = mapped_column(BigInteger)
    execution_epoch: Mapped[int] = mapped_column(BigInteger)
    generation: Mapped[int] = mapped_column(BigInteger)
    fence: Mapped[int] = mapped_column(BigInteger, default=0)
    lease_ms: Mapped[int] = mapped_column(BigInteger, default=0)
    deadline_ms: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(30), default="pending", index=True)
    plan: Mapped[dict] = mapped_column(Document, default=dict)


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (UniqueConstraint("signal_pk", "instrument_id"),)
    id: Mapped[str] = mapped_column(String(90), primary_key=True)
    signal_pk: Mapped[str] = mapped_column(ForeignKey("signals.id"), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True)
    instrument_id: Mapped[str] = mapped_column(String(120))
    evidence_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(40))
    result: Mapped[dict] = mapped_column(Document)
    committed_ms: Mapped[int] = mapped_column(BigInteger)


class Ledger(Base):
    __tablename__ = "ledger"
    __table_args__ = (UniqueConstraint("account_id", "event_key"),)
    id: Mapped[str] = mapped_column(String(90), primary_key=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"), index=True)
    event_key: Mapped[str] = mapped_column(String(180))
    kind: Mapped[str] = mapped_column(String(30))
    effective_ms: Mapped[int] = mapped_column(BigInteger, index=True)
    recorded_ms: Mapped[int] = mapped_column(BigInteger)
    data: Mapped[dict] = mapped_column(Document)


class Consumption(Base):
    __tablename__ = "depth_consumption"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    data: Mapped[dict] = mapped_column(Document)


class Record(Base):
    """Immutable shared source event / report / administrative audit."""
    __tablename__ = "records"
    id: Mapped[str] = mapped_column(String(160), primary_key=True)
    kind: Mapped[str] = mapped_column(String(40), index=True)
    created_ms: Mapped[int] = mapped_column(BigInteger)
    data: Mapped[dict] = mapped_column(Document)


class MarketUniverse(Base):
    """Immutable exchange-info observation, independently available per market."""
    __tablename__ = 'market_universes'
    id: Mapped[str] = mapped_column(String(90), primary_key=True)
    market: Mapped[str] = mapped_column(String(10), index=True)
    fetched_ms: Mapped[int] = mapped_column(BigInteger, index=True)
    data: Mapped[dict] = mapped_column(Document)


class HourInput(Base):
    __tablename__ = 'market_hours'
    __table_args__ = (UniqueConstraint('instrument_id', 'cutoff_ms'),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    instrument_id: Mapped[str] = mapped_column(String(120), index=True)
    cutoff_ms: Mapped[int] = mapped_column(BigInteger, index=True)
    captured_ms: Mapped[int] = mapped_column(BigInteger)
    evidence_hash: Mapped[str] = mapped_column(String(64))
    valuation_close: Mapped[str] = mapped_column(String(160))
    has_mark: Mapped[int] = mapped_column(Integer)


class CollectionRun(Base):
    """Mutable progress, never used as immutable pricing or execution evidence."""
    __tablename__ = 'collection_runs'
    LEASE_MS = 120_000
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    cutoff_ms: Mapped[int] = mapped_column(BigInteger, index=True)
    started_ms: Mapped[int] = mapped_column(BigInteger)
    updated_ms: Mapped[int] = mapped_column(BigInteger, index=True)
    status: Mapped[str] = mapped_column(String(30))
    data: Mapped[dict] = mapped_column(Document)

    def lease_expired(self, now):
        return now - max(self.started_ms, self.updated_ms) > self.LEASE_MS


class PMCheckpoint(Base):
    """Mutable processing cursor/status. Financial facts remain append-only ledger."""
    __tablename__ = 'pm_checkpoints'
    id: Mapped[str] = mapped_column(String(160), primary_key=True)
    updated_ms: Mapped[int] = mapped_column(BigInteger)
    data: Mapped[dict] = mapped_column(Document)


def is_sqlite_busy(exc):
    """Recognize SQLite lock contention, including SQLAlchemy-wrapped errors."""
    error = getattr(exc, "orig", exc)
    if not isinstance(error, sqlite3.OperationalError):
        return False
    # Extended result codes (e.g. SQLITE_BUSY_SNAPSHOT) share the low byte.
    code = getattr(error, "sqlite_errorcode", 0) & 0xff
    return code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or str(error).partition(':')[0].lower() in (
        "database is locked", "database table is locked", "database schema is locked", "database is busy")


class Database:
    def __init__(self, url):
        self.sqlite = url.startswith("sqlite")
        self._writer = None
        self.engine = create_engine(url, pool_pre_ping=True, connect_args={"timeout": 30, "check_same_thread": False} if self.sqlite else {})
        if self.sqlite:
            self._write_queue = deque()
            self._turn_changed = threading.Condition()

            @event.listens_for(self.engine, "connect")
            def pragmas(connection, record):
                connection.execute("PRAGMA foreign_keys=ON")
                if connection.execute("PRAGMA journal_mode").fetchone()[0] != 'wal':
                    connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA synchronous=FULL")

    def initialize(self, mode):
        # Additive schema: existing ledger/account tables are never rewritten.
        Base.metadata.create_all(self.engine)
        with self.transaction() as db:
            state = db.get(Service, 1)
            if state and (state.schema_version != 1 or state.mode != mode):
                raise RuntimeError("Database version/mode mismatch; use a separate database")
            if not state:
                db.add(Service(id=1, mode=mode, status="not_ready", reason="initializing"))
        # Enforce append-only at the DB boundary too (including direct SQL).
        with self.engine.begin() as connection:
            for table in ("ledger", "records", "research_snapshots", "market_universes", "market_hours"):
                if self.sqlite:
                    for action in ("UPDATE", "DELETE"):
                        connection.exec_driver_sql(f"CREATE TRIGGER IF NOT EXISTS {table}_{action.lower()}_guard BEFORE {action} ON {table} BEGIN SELECT RAISE(ABORT, 'append_only'); END")
                else:
                    connection.exec_driver_sql("CREATE OR REPLACE FUNCTION paper_append_only() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'append_only'; END; $$")
                    found = connection.exec_driver_sql(f"SELECT 1 FROM pg_trigger WHERE tgname='{table}_immutable'").first()
                    if not found:
                        connection.exec_driver_sql(f"CREATE TRIGGER {table}_immutable BEFORE UPDATE OR DELETE ON {table} FOR EACH ROW EXECUTE FUNCTION paper_append_only()")

    @contextmanager
    def read(self):
        """Consistent WAL reads without reserving SQLite's single writer."""
        with Session(self.engine, autoflush=False) as db:
            if self.sqlite:
                db.connection().exec_driver_sql("BEGIN")
            yield db

    def sqlite_writer(self):
        """Best-effort attribution for the embedded worker and collector only."""
        writer = self._writer
        if writer is None:
            return 'unobserved'
        operation, started = writer
        return f'{operation} held_ms={int((time.monotonic() - started) * 1000)}'

    @contextmanager
    def _sqlite_write_turn(self):
        """Keep consecutive funding commits from passing a queued collector."""
        ticket = object()
        with self._turn_changed:
            self._write_queue.append(ticket)
        try:
            with self._turn_changed:
                if not self._turn_changed.wait_for(lambda: self._write_queue[0] is ticket, timeout=10):
                    raise Problem('DATABASE_BUSY', 503)
            yield
        finally:
            with self._turn_changed:
                self._write_queue.remove(ticket)
                self._turn_changed.notify_all()

    @contextmanager
    def transaction(self, *, busy_timeout_ms=None, operation='other', serialize_with_funding=False):
        # Keep the connection checked out until its per-operation timeout is
        # restored. The ordinary execution path retains its original timeout.
        bounded = self.sqlite and busy_timeout_ms is not None
        queued = self.sqlite and (operation == 'apply_funding' or serialize_with_funding)
        # Wait before checking out a connection. Hold the turn through commit
        # or rollback, never across market calls, evidence I/O or backoff.
        with (
            self._sqlite_write_turn() if queued else nullcontext(),
            self.engine.connect() if bounded else nullcontext(self.engine) as connection,
            Session(connection, expire_on_commit=False) as db,
        ):
            previous = None
            writer = None
            try:
                if self.sqlite:
                    if bounded:
                        driver = connection.connection.driver_connection
                        previous = driver.execute("PRAGMA busy_timeout").fetchone()[0]
                        driver.execute(f"PRAGMA busy_timeout={min(previous, busy_timeout_ms)}")
                    db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                    writer = self._writer = (operation, time.monotonic())
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
            finally:
                if writer is not None:
                    # A new writer may already have acquired the lock after commit.
                    if self._writer is writer:
                        self._writer = None
                    elapsed = time.monotonic() - writer[1]
                    if elapsed >= 1:
                        logging.getLogger(__name__).warning(
                            'Long SQLite write transaction (operation=%s, held_ms=%d)', operation, elapsed * 1000)
                if previous is not None and not connection.invalidated:
                    driver.execute(f"PRAGMA busy_timeout={previous}")

    def lock(self, db):
        return db.scalar(select(Service).where(Service.id == 1).with_for_update())


class EvidenceStore:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, value):
        raw = canonical(value).encode()
        sha = hashlib.sha256(raw).hexdigest()
        directory = self.root / sha[:2]
        directory.mkdir(exist_ok=True)
        target = directory / (sha + ".json.gz")
        if target.exists():
            self.get(sha)
            return sha
        temporary = directory / (sha + "." + secrets.token_hex(8) + ".tmp")
        try:
            with temporary.open("xb") as out:
                out.write(gzip.compress(raw, mtime=0))
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, target)
            if os.name != "nt":
                fd = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            temporary.unlink(missing_ok=True)
        return sha

    def get(self, sha):
        import re
        if not re.fullmatch(r"[a-f0-9]{64}", sha):
            raise Problem("INVALID_EVIDENCE_ID", 404)
        raw = gzip.decompress((self.root / sha[:2] / (sha + ".json.gz")).read_bytes())
        if hashlib.sha256(raw).hexdigest() != sha:
            raise Problem("EVIDENCE_CORRUPT", 503)
        return json.loads(raw)
