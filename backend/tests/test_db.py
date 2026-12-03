"""Schema migration from the 0.1.0 layout (no topic1..topic3 columns)."""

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
    import pytest
    from sqlalchemy.exc import DBAPIError

    inspector = _StaleInspector(inspect(engine), stale=99)
    monkeypatch.setattr(db, "inspect", lambda _e: inspector)
    with pytest.raises(DBAPIError):
        db._add_missing_topic_columns(engine)
