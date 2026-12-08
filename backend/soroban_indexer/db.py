"""Database schema and data-access helpers (SQLAlchemy 2.0).

Two tables:

* ``events`` - one row per contract event; the RPC event id is the primary key,
  which makes re-inserting the same event a no-op.
* ``indexer_state`` - a small key/value table holding the RPC cursor and the
  ledger the indexer started from.

Works on SQLite (default) and PostgreSQL.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
    and_,
    create_engine,
    delete,
    event,
    func,
    inspect,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from .decoder import UNDECODABLE_KEY, topic_key

log = logging.getLogger("soroban_indexer.db")

STATE_CURSOR = "cursor"
STATE_START_LEDGER = "start_ledger"
STATE_LAST_LEDGER = "last_seen_ledger"
STATE_LAST_POLL = "last_poll_at"

#: ``indexer_lock`` is a single-row table; this is its fixed primary key.
LOCK_ROW_ID = 1

#: Rows per INSERT statement.
INSERT_BATCH_SIZE = 500

#: Topic positions stored in their own filterable column (topic0..topic3).
TOPIC_POSITIONS = 4
#: Topic columns added after 0.1.0; :func:`init_db` adds them to older databases.
ADDED_TOPIC_COLUMNS = ("topic1", "topic2", "topic3")
#: Rows per batch when backfilling the added topic columns.
BACKFILL_BATCH_SIZE = 1000


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


class Event(Base):
    """A decoded Soroban contract event."""

    __tablename__ = "events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    ledger: Mapped[int] = mapped_column(Integer, nullable=False)
    ledger_closed_at: Mapped[str | None] = mapped_column(String(40))
    contract_id: Mapped[str | None] = mapped_column(String(64))
    type: Mapped[str] = mapped_column(String(16), nullable=False)
    tx_hash: Mapped[str | None] = mapped_column(String(64))
    in_successful_contract_call: Mapped[bool | None] = mapped_column(Boolean)
    topic0: Mapped[str | None] = mapped_column(Text)
    topic1: Mapped[str | None] = mapped_column(Text)
    topic2: Mapped[str | None] = mapped_column(Text)
    topic3: Mapped[str | None] = mapped_column(Text)
    topics: Mapped[list[Any]] = mapped_column(JSON, nullable=False)
    value: Mapped[Any] = mapped_column(JSON, nullable=True)
    topics_xdr: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    value_xdr: Mapped[str] = mapped_column(Text, nullable=False)
    decode_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    indexed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )

    __table_args__ = (
        Index("ix_events_ledger", "ledger"),
        Index("ix_events_contract_ledger", "contract_id", "ledger"),
        Index("ix_events_topic0", "topic0"),
        Index("ix_events_topic1", "topic1"),
        Index("ix_events_topic2", "topic2"),
    )

    def to_dict(self) -> dict[str, Any]:
        """Serialise for the API."""
        return {
            "id": self.id,
            "ledger": self.ledger,
            "ledger_closed_at": self.ledger_closed_at,
            "contract_id": self.contract_id,
            "type": self.type,
            "tx_hash": self.tx_hash,
            "in_successful_contract_call": self.in_successful_contract_call,
            "topics": self.topics,
            "value": self.value,
            "topics_xdr": self.topics_xdr,
            "value_xdr": self.value_xdr,
            "decode_ok": self.decode_ok,
        }


class IndexerState(Base):
    """Key/value store for indexer progress (cursor etc.)."""

    __tablename__ = "indexer_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)


class IndexerLock(Base):
    """Single row recording which process may write to the database.

    Only one indexer process may advance the cursor, otherwise two processes
    could interleave pages and skip or overwrite events. The holder renews
    ``heartbeat`` (Unix seconds) as it works; a lock whose heartbeat is older
    than the lease is considered abandoned and may be taken over.
    """

    __tablename__ = "indexer_lock"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner: Mapped[str] = mapped_column(String(64), nullable=False)
    heartbeat: Mapped[float] = mapped_column(Float, nullable=False)


class LedgerCoverage(Base):
    """A contiguous, inclusive range of ledgers the indexer has fully scanned.

    Ranges are merged as they are recorded, so the table stays small. Rows with
    no events between them still count as scanned; a gap here means the indexer
    never looked at those ledgers (as opposed to them simply having no events).
    """

    __tablename__ = "ledger_coverage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    start_ledger: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    end_ledger: Mapped[int] = mapped_column(Integer, nullable=False)


def make_engine(database_url: str) -> Engine:
    """Create an engine. For SQLite, enables WAL so the API can read while indexing."""
    kwargs: dict[str, Any] = {"pool_pre_ping": True}
    if database_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    engine = create_engine(database_url, **kwargs)
    if engine.dialect.name == "sqlite":

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.close()

    return engine


def topic_keys(topics: Sequence[Any]) -> list[str | None]:
    """Filter keys for topic positions 0..3 (see :func:`decoder.topic_key`).

    Missing positions and topics that failed to decode get ``None``.
    """
    keys: list[str | None] = []
    for i in range(TOPIC_POSITIONS):
        t = topics[i] if i < len(topics) else None
        undecodable = isinstance(t, dict) and t.get(UNDECODABLE_KEY)
        keys.append(None if i >= len(topics) or undecodable else topic_key(t))
    return keys


#: Alembic script directory shipped inside the package.
MIGRATIONS_DIR = Path(__file__).with_name("migrations")


def _alembic_config(engine: Engine) -> AlembicConfig:
    """Alembic config pointing at the packaged migrations and this engine's URL."""
    url = engine.url.render_as_string(hide_password=False)
    cfg = AlembicConfig()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", url)
    cfg.attributes["database_url"] = url
    return cfg


def _current_revision(engine: Engine) -> str | None:
    """Version stored in ``alembic_version``, or ``None`` for a fresh database."""
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def _run_migrations(engine: Engine) -> None:
    """Upgrade to head, tolerating another process that migrated first."""
    cfg = _alembic_config(engine)
    head = ScriptDirectory.from_config(cfg).get_current_head()
    for attempt in range(3):
        try:
            with engine.begin() as conn:
                cfg.attributes["connection"] = conn
                command.upgrade(cfg, "head")
            return
        except (CommandError, DBAPIError):
            if _current_revision(engine) == head:
                return
            if attempt == 2:
                raise
            time.sleep(0.2 * (attempt + 1))
        finally:
            cfg.attributes.pop("connection", None)


def _stamp_head(engine: Engine) -> None:
    """Mark an existing schema as current without running migrations."""
    cfg = _alembic_config(engine)
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.stamp(cfg, "head")
    cfg.attributes.pop("connection", None)


def _upgrade_pre_alembic(engine: Engine) -> None:
    """Bring a database created before Alembic up to the initial schema."""
    Base.metadata.create_all(engine)
    added = _add_missing_topic_columns(engine)
    if added:
        _backfill_topic_columns(engine)
    for index in Base.metadata.tables["events"].indexes:
        index.create(engine, checkfirst=True)
    _stamp_head(engine)


def init_db(engine: Engine) -> None:
    """Create or migrate the schema to the latest revision.

    Fresh databases are created by the Alembic migrations. Databases created
    before Alembic (including 0.1.0, which lacks ``topic1``..``topic3``) are
    upgraded in place and then stamped at the current revision, so no data is
    lost and later migrations apply normally. Safe to run from several
    processes at once (the indexer and the API both call it).
    """
    tables = set(inspect(engine).get_table_names())
    has_events = "events" in tables
    columns = {c["name"] for c in inspect(engine).get_columns("events")} if has_events else set()
    pre_alembic = has_events and "alembic_version" not in tables
    missing_topic_columns = has_events and not set(ADDED_TOPIC_COLUMNS) <= columns
    if pre_alembic or missing_topic_columns:
        _upgrade_pre_alembic(engine)
        return
    _run_migrations(engine)


def _add_missing_topic_columns(engine: Engine) -> list[str]:
    """Add the topic1..topic3 columns if missing. Returns the ones added."""
    existing = {c["name"] for c in inspect(engine).get_columns("events")}
    added = []
    for name in ADDED_TOPIC_COLUMNS:
        if name in existing:
            continue
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE events ADD COLUMN {name} TEXT"))
            added.append(name)
        except DBAPIError:
            # Another process added it first; anything else is a real error.
            if name not in {c["name"] for c in inspect(engine).get_columns("events")}:
                raise
    if added:
        log.info("schema upgrade: added events columns %s", ", ".join(added))
    return added


def _backfill_topic_columns(engine: Engine) -> None:
    """Fill topic1..topic3 for existing rows from the decoded ``topics`` JSON."""
    done = 0
    last_id = ""
    with Session(engine) as session:
        while True:
            batch = session.execute(
                select(Event.id, Event.topics)
                .where(Event.id > last_id)
                .order_by(Event.id)
                .limit(BACKFILL_BATCH_SIZE)
            ).all()
            if not batch:
                break
            updates = []
            for row in batch:
                keys = topic_keys(row.topics or [])
                updates.append(
                    {"id": row.id, "topic1": keys[1], "topic2": keys[2], "topic3": keys[3]}
                )
            session.execute(update(Event), updates)
            session.commit()
            done += len(batch)
            last_id = batch[-1].id
    log.info("schema upgrade: filled topic1..topic3 for %d existing events", done)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Return a session factory bound to ``engine``."""
    return sessionmaker(bind=engine, expire_on_commit=False)


# --- indexer state -----------------------------------------------------------


def get_state(session: Session, key: str) -> str | None:
    """Return the stored value for ``key`` or ``None``."""
    row = session.get(IndexerState, key)
    return row.value if row else None


def set_state(session: Session, key: str, value: str) -> None:
    """Insert or update a state key (caller commits)."""
    row = session.get(IndexerState, key)
    if row is None:
        session.add(IndexerState(key=key, value=value))
    else:
        row.value = value


def get_all_state(session: Session) -> dict[str, str]:
    """Return every state key/value pair."""
    return {r.key: r.value for r in session.scalars(select(IndexerState))}


# --- single-writer lock --------------------------------------------------------


def _rowcount(result: Any) -> int:
    """Rows affected by an ``UPDATE``/``DELETE`` (Session.execute is typed loosely)."""
    return int(getattr(result, "rowcount", 0))


@dataclass
class WriterLock:
    """Outcome of :func:`acquire_writer_lock`."""

    acquired: bool
    #: Current holder (owner token) when the lock was not acquired.
    holder: str | None = None
    #: Unix timestamp of the holder's last heartbeat.
    heartbeat: float | None = None

    def age_seconds(self, now: float | None = None) -> float | None:
        """Seconds since the holder's last heartbeat, or ``None`` if unknown."""
        if self.heartbeat is None:
            return None
        return max(0.0, (now if now is not None else time.time()) - self.heartbeat)


def acquire_writer_lock(
    session: Session,
    owner: str,
    lease_seconds: float,
    *,
    force: bool = False,
    now: float | None = None,
) -> WriterLock:
    """Try to become the database's single writer.

    Succeeds when the lock is free, already held by ``owner``, abandoned
    (heartbeat older than ``lease_seconds``), or ``force`` is set. The claim is
    a single conditional ``UPDATE`` so two processes cannot both win. Caller
    commits inside this function.
    """
    now = time.time() if now is None else now
    stale_before = now - lease_seconds

    row = session.get(IndexerLock, LOCK_ROW_ID)
    if row is None:
        session.add(IndexerLock(id=LOCK_ROW_ID, owner=owner, heartbeat=now))
        try:
            session.commit()
            return WriterLock(acquired=True)
        except IntegrityError:
            # Another process inserted the row first; fall through to the update.
            session.rollback()
            row = session.get(IndexerLock, LOCK_ROW_ID)

    can_claim = force or row is None or row.owner == owner or row.heartbeat < stale_before
    if can_claim:
        conditions = [IndexerLock.id == LOCK_ROW_ID]
        if not force:
            conditions.append(or_(IndexerLock.owner == owner, IndexerLock.heartbeat < stale_before))
        result = session.execute(
            update(IndexerLock).where(*conditions).values(owner=owner, heartbeat=now)
        )
        session.commit()
        if _rowcount(result) == 1:
            return WriterLock(acquired=True)
        row = session.get(IndexerLock, LOCK_ROW_ID)

    if row is None:  # pragma: no cover - only if the row vanished mid-claim
        return WriterLock(acquired=False)
    return WriterLock(acquired=False, holder=row.owner, heartbeat=row.heartbeat)


def renew_writer_lock(session: Session, owner: str, *, now: float | None = None) -> bool:
    """Refresh the heartbeat if ``owner`` still holds the lock. Returns success."""
    now = time.time() if now is None else now
    result = session.execute(
        update(IndexerLock)
        .where(IndexerLock.id == LOCK_ROW_ID, IndexerLock.owner == owner)
        .values(heartbeat=now)
    )
    session.commit()
    return _rowcount(result) == 1


def release_writer_lock(session: Session, owner: str) -> None:
    """Delete the lock row if ``owner`` holds it (no-op otherwise)."""
    session.execute(
        delete(IndexerLock).where(IndexerLock.id == LOCK_ROW_ID, IndexerLock.owner == owner)
    )
    session.commit()


def get_writer_lock(session: Session) -> WriterLock:
    """Return the current lock holder (``acquired=False`` when free)."""
    row = session.get(IndexerLock, LOCK_ROW_ID)
    if row is None:
        return WriterLock(acquired=False)
    return WriterLock(acquired=False, holder=row.owner, heartbeat=row.heartbeat)


# --- ledger coverage -----------------------------------------------------------


def coverage_end(session: Session) -> int | None:
    """Highest fully-scanned ledger, or ``None`` if nothing is recorded yet."""
    return session.scalar(select(func.max(LedgerCoverage.end_ledger)))


def get_coverage_ranges(session: Session) -> list[tuple[int, int]]:
    """All scanned ranges as sorted ``(start, end)`` inclusive pairs."""
    rows = session.scalars(select(LedgerCoverage).order_by(LedgerCoverage.start_ledger))
    return [(r.start_ledger, r.end_ledger) for r in rows]


def record_coverage(session: Session, start_ledger: int, end_ledger: int) -> None:
    """Record that ``[start_ledger, end_ledger]`` was fully scanned (caller commits).

    Adjacent and overlapping ranges are merged into one so the table has at
    most one row per disjoint scanned span.
    """
    if end_ledger < start_ledger:
        return
    overlapping = list(
        session.scalars(
            select(LedgerCoverage)
            .where(
                LedgerCoverage.end_ledger >= start_ledger - 1,
                LedgerCoverage.start_ledger <= end_ledger + 1,
            )
            .order_by(LedgerCoverage.start_ledger)
        )
    )
    if not overlapping:
        session.add(LedgerCoverage(start_ledger=start_ledger, end_ledger=end_ledger))
        return
    merged_start = min(start_ledger, overlapping[0].start_ledger)
    merged_end = max(end_ledger, max(r.end_ledger for r in overlapping))
    for row in overlapping:
        session.delete(row)
    session.add(LedgerCoverage(start_ledger=merged_start, end_ledger=merged_end))


def find_coverage_gaps(
    ranges: Sequence[tuple[int, int]], start_ledger: int, end_ledger: int
) -> list[tuple[int, int]]:
    """Uncovered inclusive subranges within ``[start_ledger, end_ledger]``."""
    if end_ledger < start_ledger:
        return []
    gaps: list[tuple[int, int]] = []
    cursor = start_ledger
    for lo, hi in sorted(ranges):
        if hi < cursor:
            continue
        if lo > cursor:
            gaps.append((cursor, min(end_ledger, lo - 1)))
        cursor = max(cursor, hi + 1)
        if cursor > end_ledger:
            break
    if cursor <= end_ledger:
        gaps.append((cursor, end_ledger))
    return gaps


def coverage_gaps(session: Session, start_ledger: int, end_ledger: int) -> list[tuple[int, int]]:
    """Uncovered subranges within ``[start_ledger, end_ledger]`` from the database."""
    return find_coverage_gaps(get_coverage_ranges(session), start_ledger, end_ledger)


# --- events --------------------------------------------------------------------


def insert_events_ignore_duplicates(session: Session, rows: Sequence[dict[str, Any]]) -> int:
    """Insert event rows, silently skipping ids that already exist.

    Returns the number of rows actually inserted. Uses ``ON CONFLICT DO
    NOTHING`` on SQLite and PostgreSQL; other dialects fall back to a
    select-then-insert.
    """
    if not rows:
        return 0
    dialect = session.get_bind().dialect.name
    if dialect in ("sqlite", "postgresql"):
        insert_fn = sqlite.insert if dialect == "sqlite" else postgresql.insert
        inserted = 0
        # Batch to stay well under SQLite's bound-parameter limit.
        for batch in chunked(rows, INSERT_BATCH_SIZE):
            stmt = insert_fn(Event).values(batch).on_conflict_do_nothing(index_elements=["id"])
            inserted += len(session.execute(stmt.returning(Event.id)).all())
        return inserted
    ids = [r["id"] for r in rows]  # pragma: no cover - other dialects
    existing = set(session.scalars(select(Event.id).where(Event.id.in_(ids))))  # pragma: no cover
    new = [Event(**r) for r in rows if r["id"] not in existing]  # pragma: no cover
    session.add_all(new)  # pragma: no cover
    return len(new)  # pragma: no cover


def prune_events(
    session: Session,
    keep_ledgers: int,
    reference_ledger: int | None = None,
) -> int:
    """Delete events older than the newest ``keep_ledgers`` ledgers.

    ``keep_ledgers <= 0`` disables pruning. The reference defaults to the
    highest scanned ledger (falling back to the newest stored event), so quiet
    contracts still age out. Caller does not need to commit: like the lock
    helpers, this function commits the delete and returns the row count.
    Coverage records are intentionally kept: they describe what was scanned,
    not what is still retained.
    """
    if keep_ledgers <= 0:
        return 0
    reference = reference_ledger
    if reference is None:
        reference = coverage_end(session)
    if reference is None:
        reference = session.scalar(select(func.max(Event.ledger)))
    if reference is None:
        return 0
    cutoff = reference - keep_ledgers + 1
    result = session.execute(delete(Event).where(Event.ledger < cutoff))
    session.commit()
    deleted = _rowcount(result)
    if deleted:
        log.info("retention: pruned %d event(s) below ledger %d", deleted, cutoff)
    return deleted


@dataclass
class EventQuery:
    """Filters accepted by :func:`query_events`."""

    contract_id: str | None = None
    type: str | None = None
    topic0: str | None = None
    topic1: str | None = None
    topic2: str | None = None
    topic3: str | None = None
    from_ledger: int | None = None
    to_ledger: int | None = None
    limit: int = 50
    offset: int = 0
    #: Keyset position ``(ledger, id)``: only return events strictly after it
    #: in newest-first order. Use with ``offset=0``.
    after: tuple[int, str] | None = None
    #: Run the ``COUNT(*)`` for ``total``. It scans every matching row.
    with_total: bool = True


@dataclass
class EventPage:
    """Result of :func:`query_events`."""

    rows: list[Event]
    #: Number of events matching the filters (ignoring ``after``), or ``None``
    #: if ``with_total`` was false.
    total: int | None
    #: True if more events follow the last row.
    has_more: bool


def event_conditions(q: EventQuery) -> list[Any]:
    """SQLAlchemy conditions for the attribute filters in ``q``."""
    conditions: list[Any] = []
    if q.contract_id:
        conditions.append(Event.contract_id == q.contract_id)
    if q.type:
        conditions.append(Event.type == q.type)
    for column, wanted in (
        (Event.topic0, q.topic0),
        (Event.topic1, q.topic1),
        (Event.topic2, q.topic2),
        (Event.topic3, q.topic3),
    ):
        if wanted is not None:
            conditions.append(column == wanted)
    if q.from_ledger is not None:
        conditions.append(Event.ledger >= q.from_ledger)
    if q.to_ledger is not None:
        conditions.append(Event.ledger <= q.to_ledger)
    return conditions


def query_events(session: Session, q: EventQuery) -> EventPage:
    """Return one page of events for the filters in ``q``, newest first.

    Order is ``ledger DESC, id DESC``. ``q.after`` continues after a previous
    page (keyset pagination): it stays fast on deep pages, and events indexed
    between two requests do not shift the pages.
    """
    conditions = event_conditions(q)

    total = None
    if q.with_total:
        total = int(session.scalar(select(func.count()).select_from(Event).where(*conditions)) or 0)
    if q.after is not None:
        ledger, event_id = q.after
        conditions.append(
            or_(Event.ledger < ledger, and_(Event.ledger == ledger, Event.id < event_id))
        )
    stmt = (
        select(Event)
        .where(*conditions)
        .order_by(Event.ledger.desc(), Event.id.desc())
        .limit(q.limit + 1)  # one extra row tells whether another page exists
        .offset(q.offset)
    )
    rows = list(session.scalars(stmt))
    return EventPage(rows=rows[: q.limit], total=total, has_more=len(rows) > q.limit)


def query_events_after(
    session: Session,
    q: EventQuery,
    after: tuple[int, str] | None,
    limit: int,
) -> list[Event]:
    """Return up to ``limit`` events strictly after ``(ledger, id)``, oldest first.

    This is the tail direction used by the SSE stream. ``after=None`` means
    from the beginning. Filters from ``q`` still apply.
    """
    conditions = event_conditions(q)
    if after is not None:
        ledger, event_id = after
        conditions.append(
            or_(Event.ledger > ledger, and_(Event.ledger == ledger, Event.id > event_id))
        )
    stmt = (
        select(Event).where(*conditions).order_by(Event.ledger.asc(), Event.id.asc()).limit(limit)
    )
    return list(session.scalars(stmt))


def latest_event_position(session: Session) -> tuple[int, str] | None:
    """``(ledger, id)`` of the newest stored event, or ``None`` if empty."""
    row = session.execute(
        select(Event.ledger, Event.id).order_by(Event.ledger.desc(), Event.id.desc()).limit(1)
    ).first()
    return (int(row.ledger), row.id) if row else None


def list_contracts(session: Session) -> list[dict[str, Any]]:
    """Per-contract aggregates: event count and first/last ledger, busiest first."""
    stmt = (
        select(
            Event.contract_id,
            func.count().label("event_count"),
            func.min(Event.ledger).label("first_ledger"),
            func.max(Event.ledger).label("last_ledger"),
        )
        .where(Event.contract_id.is_not(None))
        .group_by(Event.contract_id)
        .order_by(func.count().desc(), Event.contract_id)
    )
    return [
        {
            "contract_id": r.contract_id,
            "event_count": int(r.event_count),
            "first_ledger": int(r.first_ledger),
            "last_ledger": int(r.last_ledger),
        }
        for r in session.execute(stmt)
    ]


def event_stats(session: Session) -> dict[str, Any]:
    """Global counters used by ``GET /stats``."""
    total, contracts, min_l, max_l = session.execute(
        select(
            func.count(),
            func.count(func.distinct(Event.contract_id)),
            func.min(Event.ledger),
            func.max(Event.ledger),
        ).select_from(Event)
    ).one()
    failed = session.scalar(
        select(func.count()).select_from(Event).where(Event.decode_ok.is_(False))
    )
    by_type = {
        t: int(c) for t, c in session.execute(select(Event.type, func.count()).group_by(Event.type))
    }
    return {
        "total_events": int(total),
        "contracts": int(contracts),
        "min_ledger": min_l,
        "max_ledger": max_l,
        "undecodable_events": int(failed or 0),
        "events_by_type": by_type,
    }


def chunked(items: Iterable[Any], size: int) -> Iterable[list[Any]]:
    """Yield lists of at most ``size`` items."""
    batch: list[Any] = []
    for item in items:
        batch.append(item)
        if len(batch) == size:
            yield batch
            batch = []
    if batch:
        yield batch
