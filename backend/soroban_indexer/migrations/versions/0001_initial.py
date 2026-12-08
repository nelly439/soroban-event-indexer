"""Initial schema: events, indexer state, writer lock and ledger coverage.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the base tables and indexes."""
    op.create_table(
        "events",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("ledger", sa.Integer(), nullable=False),
        sa.Column("ledger_closed_at", sa.String(length=40), nullable=True),
        sa.Column("contract_id", sa.String(length=64), nullable=True),
        sa.Column("type", sa.String(length=16), nullable=False),
        sa.Column("tx_hash", sa.String(length=64), nullable=True),
        sa.Column("in_successful_contract_call", sa.Boolean(), nullable=True),
        sa.Column("topic0", sa.Text(), nullable=True),
        sa.Column("topic1", sa.Text(), nullable=True),
        sa.Column("topic2", sa.Text(), nullable=True),
        sa.Column("topic3", sa.Text(), nullable=True),
        sa.Column("topics", sa.JSON(), nullable=False),
        sa.Column("value", sa.JSON(), nullable=True),
        sa.Column("topics_xdr", sa.JSON(), nullable=False),
        sa.Column("value_xdr", sa.Text(), nullable=False),
        sa.Column("decode_ok", sa.Boolean(), nullable=False),
        sa.Column("indexed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_events_ledger", "events", ["ledger"])
    op.create_index("ix_events_contract_ledger", "events", ["contract_id", "ledger"])
    op.create_index("ix_events_topic0", "events", ["topic0"])
    op.create_index("ix_events_topic1", "events", ["topic1"])
    op.create_index("ix_events_topic2", "events", ["topic2"])

    op.create_table(
        "indexer_state",
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("key"),
    )

    op.create_table(
        "indexer_lock",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("owner", sa.String(length=64), nullable=False),
        sa.Column("heartbeat", sa.Float(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "ledger_coverage",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("start_ledger", sa.Integer(), nullable=False),
        sa.Column("end_ledger", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_ledger_coverage_start_ledger", "ledger_coverage", ["start_ledger"])


def downgrade() -> None:
    """Drop everything created by this revision."""
    op.drop_index("ix_ledger_coverage_start_ledger", table_name="ledger_coverage")
    op.drop_table("ledger_coverage")
    op.drop_table("indexer_lock")
    op.drop_table("indexer_state")
    op.drop_index("ix_events_topic2", table_name="events")
    op.drop_index("ix_events_topic1", table_name="events")
    op.drop_index("ix_events_topic0", table_name="events")
    op.drop_index("ix_events_contract_ledger", table_name="events")
    op.drop_index("ix_events_ledger", table_name="events")
    op.drop_table("events")
