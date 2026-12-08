"""Schema migration from the 0.1.0 layout (no topic1..topic3 columns)."""

import pytest
from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    inspect,
    select,
    text,
)

from soroban_indexer import db
from soroban_indexer.indexer import event_to_row
from soroban_indexer.rpc import RawEvent

from .helpers import ALICE, BOB, rpc_event

# The events table exactly as 0.1.0 created it.
OLD = MetaData()
OLD_EVENTS = Table(
    "events",
    OLD,
    Column("id", String(64), primary_key=True),
    Column("ledger", Integer, nullable=False),
    Column("ledger_closed_at", String(40)),
    Column("contract_id", String(64)),
    Column("type", String(16), nullable=False),
    Column("tx_hash", String(64)),
    Column("in_successful_contract_call", Boolean),
    Column("topic0", Text),
    Column("topics", JSON, nullable=False),
    Column("value", JSON),
    Column("topics_xdr", JSON, nullable=False),
    Column("value_xdr", Text, nullable=False),
    Column("decode_ok", Boolean, nullable=False),
    Column("indexed_at", DateTime(timezone=True), nullable=False),
)


def old_row(ledger: int, **kw) -> dict:
    row = event_to_row(RawEvent.from_rpc(rpc_event(ledger, **kw)))
    for k in ("topic1", "topic2", "topic3"):
        row.pop(k)
    from datetime import UTC, datetime

    row["indexed_at"] = datetime.now(UTC)
    return row


def test_init_db_adds_and_backfills_topic_columns(engine, monkeypatch):
    db.Base.metadata.drop_all(engine)
    OLD.create_all(engine)
    rows = [old_row(n, tx=t) for n in range(1, 8) for t in (1, 2)]  # 14 rows
    rows.append(old_row(9, topic_xdr=["garbage", "garbage"]))
    with engine.begin() as conn:
        conn.execute(OLD_EVENTS.insert(), rows)

    monkeypatch.setattr(db, "BACKFILL_BATCH_SIZE", 4)  # force several batches
    db.init_db(engine)

    cols = {c["name"] for c in inspect(engine).get_columns("events")}
    assert {"topic1", "topic2", "topic3"} <= cols
    index_names = {i["name"] for i in inspect(engine).get_indexes("events")}
    assert {"ix_events_topic1", "ix_events_topic2"} <= index_names
    with db.make_session_factory(engine)() as s:
        got = s.execute(select(db.Event.id, db.Event.topic1, db.Event.topic2, db.Event.topic3))
        by_id = {r.id: (r.topic1, r.topic2, r.topic3) for r in got}
    assert len(by_id) == 15
    garbage_id = rows[-1]["id"]
    assert by_id.pop(garbage_id) == (None, None, None)
    assert set(by_id.values()) == {(ALICE, BOB, None)}


def test_init_db_is_idempotent(engine):
    db.init_db(engine)
    db.init_db(engine)
    cols = [c["name"] for c in inspect(engine).get_columns("events")]
    assert cols.count("topic1") == 1


def test_topic_keys_pads_and_skips_markers():
    marker = {"$undecodable": True, "xdr": "x", "error": "e"}
    assert db.topic_keys(["a", 7, marker]) == ["a", "7", None, None]
    assert db.topic_keys(["a", "b", "c", "d", "e"]) == ["a", "b", "c", "d"]
    assert db.topic_keys([]) == [None, None, None, None]


class _StaleInspector:
    """Reports topic1 as missing the first ``stale`` times, like a racing process."""

    def __init__(self, real, stale: int) -> None:
        self.real = real
        self.stale = stale

    def get_columns(self, table):
        cols = self.real.get_columns(table)
        if self.stale > 0:
            self.stale -= 1
            cols = [c for c in cols if c["name"] != "topic1"]
        return cols


def test_concurrent_column_add_is_tolerated(engine, monkeypatch):
    # The column exists, but this process saw it missing: ALTER fails, re-check passes.
    inspector = _StaleInspector(inspect(engine), stale=1)
    monkeypatch.setattr(db, "inspect", lambda _e: inspector)
    assert db._add_missing_topic_columns(engine) == []


def test_real_alter_failure_is_raised(engine, monkeypatch):
    from sqlalchemy.exc import DBAPIError

    inspector = _StaleInspector(inspect(engine), stale=99)
    monkeypatch.setattr(db, "inspect", lambda _e: inspector)
    with pytest.raises(DBAPIError):
        db._add_missing_topic_columns(engine)


# --- single-writer lock --------------------------------------------------------


def test_writer_lock_acquire_then_block_other_owner(session_factory):
    with session_factory() as s:
        assert db.acquire_writer_lock(s, "a", 60, now=1000.0).acquired
    with session_factory() as s:
        info = db.acquire_writer_lock(s, "b", 60, now=1001.0)
    assert not info.acquired
    assert info.holder == "a"
    assert info.heartbeat == 1000.0
    assert info.age_seconds(now=1030.0) == 30.0


def test_writer_lock_same_owner_can_reacquire(session_factory):
    with session_factory() as s:
        assert db.acquire_writer_lock(s, "a", 60, now=1000.0).acquired
    with session_factory() as s:
        assert db.acquire_writer_lock(s, "a", 60, now=1001.0).acquired


def test_writer_lock_stale_holder_can_be_taken_over(session_factory):
    with session_factory() as s:
        assert db.acquire_writer_lock(s, "a", 60, now=1000.0).acquired
    with session_factory() as s:
        still_held = db.acquire_writer_lock(s, "b", 60, now=1059.0)
    assert not still_held.acquired  # 59s < 60s lease
    with session_factory() as s:
        assert db.acquire_writer_lock(s, "b", 60, now=1061.0).acquired  # expired


def test_writer_lock_force_takes_over_a_fresh_lock(session_factory):
    with session_factory() as s:
        assert db.acquire_writer_lock(s, "a", 60, now=1000.0).acquired
    with session_factory() as s:
        assert db.acquire_writer_lock(s, "b", 60, now=1001.0, force=True).acquired
    with session_factory() as s:
        assert db.get_writer_lock(s).holder == "b"


def test_writer_lock_renew_only_by_owner(session_factory):
    with session_factory() as s:
        db.acquire_writer_lock(s, "a", 60, now=1000.0)
    with session_factory() as s:
        assert db.renew_writer_lock(s, "a", now=1010.0) is True
        assert db.renew_writer_lock(s, "b", now=1011.0) is False


def test_writer_lock_release_only_by_owner(session_factory):
    with session_factory() as s:
        db.acquire_writer_lock(s, "a", 60, now=1000.0)
    with session_factory() as s:
        db.release_writer_lock(s, "b")  # not the owner: no-op
        assert db.get_writer_lock(s).holder == "a"
        db.release_writer_lock(s, "a")
        assert db.get_writer_lock(s).acquired is False
        assert db.get_writer_lock(s).holder is None
    with session_factory() as s:
        assert db.acquire_writer_lock(s, "b", 60, now=1001.0).acquired


# --- ledger coverage -----------------------------------------------------------


def test_record_coverage_merges_adjacent_overlapping_and_bridging(session_factory):
    with session_factory() as s:
        db.record_coverage(s, 10, 20)
        db.record_coverage(s, 21, 30)  # adjacent
        s.commit()
        assert db.get_coverage_ranges(s) == [(10, 30)]
        db.record_coverage(s, 15, 25)  # contained
        db.record_coverage(s, 40, 50)  # separate
        s.commit()
        assert db.get_coverage_ranges(s) == [(10, 30), (40, 50)]
        db.record_coverage(s, 31, 39)  # bridges the two
        s.commit()
        assert db.get_coverage_ranges(s) == [(10, 50)]
        assert db.coverage_end(s) == 50


def test_record_coverage_ignores_empty_range(session_factory):
    with session_factory() as s:
        db.record_coverage(s, 10, 9)
        s.commit()
        assert db.get_coverage_ranges(s) == []
        assert db.coverage_end(s) is None


@pytest.mark.parametrize(
    ("ranges", "lo", "hi", "expected"),
    [
        ([(10, 20), (30, 40)], 1, 50, [(1, 9), (21, 29), (41, 50)]),
        ([(10, 20), (30, 40)], 10, 40, [(21, 29)]),
        ([(10, 20), (30, 40)], 15, 35, [(21, 29)]),
        ([], 1, 5, [(1, 5)]),
        ([(10, 20), (30, 40)], 60, 70, [(60, 70)]),
        ([(10, 20), (30, 40)], 50, 40, []),
        ([(10, 20), (30, 40)], 10, 20, []),
    ],
)
def test_find_coverage_gaps(ranges, lo, hi, expected):
    assert db.find_coverage_gaps(ranges, lo, hi) == expected


def test_coverage_gaps_reads_the_database(session_factory):
    with session_factory() as s:
        db.record_coverage(s, 5, 10)
        db.record_coverage(s, 20, 25)
        s.commit()
        assert db.coverage_gaps(s, 1, 30) == [(1, 4), (11, 19), (26, 30)]


# --- Alembic migrations --------------------------------------------------------


def test_fresh_database_is_created_by_alembic(tmp_path):
    engine = db.make_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
    try:
        db.init_db(engine)
        assert db._current_revision(engine) == "0001_initial"
        assert set(inspect(engine).get_table_names()) == {
            "alembic_version",
            "events",
            "indexer_lock",
            "indexer_state",
            "ledger_coverage",
        }
        indexes = {i["name"] for i in inspect(engine).get_indexes("events")}
        assert {
            "ix_events_ledger",
            "ix_events_contract_ledger",
            "ix_events_topic0",
            "ix_events_topic1",
            "ix_events_topic2",
        } <= indexes
    finally:
        engine.dispose()


def test_pre_alembic_database_is_upgraded_and_stamped(engine):
    db.Base.metadata.drop_all(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE alembic_version"))
    OLD.create_all(engine)
    row = old_row(7)
    with engine.begin() as conn:
        conn.execute(OLD_EVENTS.insert(), [row])

    db.init_db(engine)

    assert db._current_revision(engine) == "0001_initial"
    with db.make_session_factory(engine)() as s:
        assert s.scalar(select(db.Event.id)) == row["id"]
        assert s.scalar(select(db.Event.topic1)) == ALICE


# --- retention -----------------------------------------------------------------


def test_prune_events_keeps_the_newest_ledgers(session_factory):
    rows = [event_to_row(RawEvent.from_rpc(rpc_event(n))) for n in range(1, 11)]
    with session_factory() as s:
        db.insert_events_ignore_duplicates(s, rows)
        s.commit()
        assert db.prune_events(s, 0) == 0  # disabled
        assert db.prune_events(s, 3) == 7  # keep ledgers 8, 9, 10
        ledgers = list(s.scalars(select(db.Event.ledger).order_by(db.Event.ledger)))
    assert ledgers == [8, 9, 10]


def test_prune_events_uses_coverage_as_the_reference(session_factory):
    with session_factory() as s:
        db.record_coverage(s, 1, 20)
        db.insert_events_ignore_duplicates(s, [event_to_row(RawEvent.from_rpc(rpc_event(5)))])
        s.commit()
        assert db.prune_events(s, 5) == 1  # cutoff 16, based on scanned head 20
        assert db.get_coverage_ranges(s) == [(1, 20)]  # retention keeps coverage


def test_prune_events_without_data_is_a_noop(session_factory):
    with session_factory() as s:
        assert db.prune_events(s, 10) == 0
