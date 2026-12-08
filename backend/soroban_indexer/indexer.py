"""The polling loop that moves events from Stellar RPC into the database.

Correctness model
-----------------
* The RPC cursor is persisted in ``indexer_state`` **in the same transaction**
  as the events of the page it follows. Either both are committed or neither
  is, so a crash can never skip events (gap) or advance past uncommitted ones.
* Event ids are primary keys and inserts use ``ON CONFLICT DO NOTHING``, so
  re-reading a page after a crash cannot create duplicates.
* The first run starts at ``START_LEDGER`` or, if unset, at the latest ledger.
  The chosen start ledger is persisted so that a restart before the first
  page lands does not silently jump forward.
"""

from __future__ import annotations

import logging
import random
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from . import db
from .config import Config
from .decoder import decode_or_marker
from .rpc import (
    EventsPage,
    RateLimitedError,
    RawEvent,
    RetentionWindowError,
    RpcClient,
    RpcError,
)

log = logging.getLogger("soroban_indexer.indexer")

#: Random source for retry jitter; tests replace it.
_random: Callable[[], float] = random.random


def jittered(delay: float, rand: Callable[[], float] | None = None) -> float:
    """Return a random delay between ``delay / 2`` and ``delay`` ("equal jitter").

    Several indexers that hit the same RPC error (an outage, a rate limit)
    would otherwise retry in lockstep. Half the delay is kept so a retry is
    never much sooner than the backoff asks for.
    """
    r = (rand or _random)()
    return delay / 2 + delay / 2 * r


def ledger_from_cursor(cursor: str) -> int | None:
    """Best-effort ledger number encoded in a Stellar RPC paging token (TOID).

    Returns ``None`` for an unrecognised format. Used only to seed coverage
    tracking on databases that predate it; correctness never depends on it.
    """
    head = cursor.split("-", 1)[0]
    try:
        toid = int(head)
    except ValueError:
        return None
    ledger = toid >> 32
    return ledger if ledger > 0 else None


class WriterLockError(Exception):
    """Another indexer holds the writer lock, or this one lost it."""


def event_to_row(ev: RawEvent) -> dict[str, Any]:
    """Decode a raw RPC event into a row for the ``events`` table.

    Decoding failures are recorded with an undecodable marker and
    ``decode_ok=False``; they never raise.
    """
    topics: list[Any] = []
    ok = True
    for t in ev.topic_xdr:
        value, t_ok = decode_or_marker(t)
        topics.append(value)
        ok = ok and t_ok
    value, v_ok = decode_or_marker(ev.value_xdr)
    keys = db.topic_keys(topics)
    return {
        "id": ev.id,
        "ledger": ev.ledger,
        "ledger_closed_at": ev.ledger_closed_at,
        "contract_id": ev.contract_id,
        "type": ev.type,
        "tx_hash": ev.tx_hash,
        "in_successful_contract_call": ev.in_successful_contract_call,
        "topic0": keys[0],
        "topic1": keys[1],
        "topic2": keys[2],
        "topic3": keys[3],
        "topics": topics,
        "value": value,
        "topics_xdr": list(ev.topic_xdr),
        "value_xdr": ev.value_xdr,
        "decode_ok": ok and v_ok,
    }


@dataclass
class PollResult:
    """Outcome of one :meth:`Indexer.poll_once` call."""

    new_events: int
    pages: int
    cursor: str | None
    latest_ledger: int | None
    #: Events removed by retention during this poll (0 when disabled).
    pruned_events: int = 0


@dataclass
class BackfillResult:
    """Outcome of an :meth:`Indexer.backfill` run."""

    from_ledger: int
    to_ledger: int
    #: Last ledger proven fully scanned (``None`` if nothing was covered).
    coverage_to: int | None
    new_events: int
    pages: int

    @property
    def complete(self) -> bool:
        """True if the whole requested range was scanned (not just to the node head)."""
        return self.coverage_to is not None and self.coverage_to >= self.to_ledger


@dataclass
class AuditResult:
    """Outcome of an :meth:`Indexer.audit` call."""

    from_ledger: int
    to_ledger: int
    latest_ledger: int
    oldest_retained: int | None
    coverage: list[tuple[int, int]]
    gaps: list[tuple[int, int]]
    unrecoverable: list[tuple[int, int]]

    @property
    def ok(self) -> bool:
        """True if every ledger in the audited range was scanned."""
        return not self.gaps

    def to_dict(self) -> dict[str, Any]:
        """Serialise for the CLI (JSON-friendly lists, not tuples)."""
        return {
            "from_ledger": self.from_ledger,
            "to_ledger": self.to_ledger,
            "latest_ledger": self.latest_ledger,
            "oldest_retained": self.oldest_retained,
            "coverage": [list(r) for r in self.coverage],
            "gaps": [list(r) for r in self.gaps],
            "unrecoverable": [list(r) for r in self.unrecoverable],
            "ok": self.ok,
        }


def retention_help(err: RetentionWindowError, using_cursor: bool, start: int | None) -> str:
    """Return a multi-line, actionable explanation of a retention-window error."""
    window = (
        f"the node currently serves ledgers {err.oldest_ledger}..{err.latest_ledger}"
        if err.oldest_ledger is not None
        else "the node no longer has that history"
    )
    if using_cursor:
        what = (
            "The stored cursor points at ledgers the RPC node has already pruned "
            "(the indexer was probably stopped for longer than the node's retention window)"
        )
        fix = (
            "Run `soroban-indexer reset-cursor` and set START_LEDGER to a ledger inside the "
            "window (or leave it unset to start at the latest ledger). Events in the pruned "
            "range cannot be recovered from this node; use an RPC with longer retention if you "
            "need them."
        )
    elif start is not None and err.latest_ledger is not None and start > err.latest_ledger:
        what = f"START_LEDGER={start} is newer than the latest ledger the RPC node has seen"
        fix = (
            f"Set START_LEDGER to {err.latest_ledger} or earlier (check the network: a "
            "testnet ledger number will not exist on futurenet or a local node), or unset "
            "it to start at the latest ledger, then run `soroban-indexer reset-cursor`."
        )
    else:
        what = f"START_LEDGER={start} is older than the oldest ledger the RPC node keeps"
        fix = (
            f"Set START_LEDGER to {err.oldest_ledger} or later"
            if err.oldest_ledger is not None
            else "Set START_LEDGER to a more recent ledger"
        )
        fix += (
            ", or unset it to start at the latest ledger, then run "
            "`soroban-indexer reset-cursor`. RPC nodes only keep a rolling window "
            "of history (HISTORY_RETENTION_WINDOW on the node)."
        )
    return f"{what}; {window}. How to fix: {fix}"


class Indexer:
    """Polls ``getEvents`` and stores decoded events."""

    def __init__(
        self,
        config: Config,
        rpc: RpcClient,
        session_factory: sessionmaker[Session],
    ) -> None:
        self.config = config
        self.rpc = rpc
        self.session_factory = session_factory
        self.owner = uuid.uuid4().hex
        self._locked = False

    # -- single-writer lock ---------------------------------------------------

    def acquire_writer(self, force: bool = False) -> None:
        """Become the database's single writer or raise :class:`WriterLockError`."""
        with self.session_factory() as session:
            info = db.acquire_writer_lock(
                session, self.owner, self.config.writer_lease_seconds, force=force
            )
        if not info.acquired:
            age = info.age_seconds()
            when = f"{age:.0f}s ago" if age is not None else "recently"
            raise WriterLockError(
                f"another indexer (owner {info.holder or 'unknown'}) renewed the writer lock "
                f"{when}. Only one indexer may write to a database: stop it, pass --force to "
                f"take over, or wait up to {self.config.writer_lease_seconds:g}s for the lease "
                "to expire."
            )
        self._locked = True

    def _renew_writer(self, session: Session) -> bool:
        """Renew using an existing session; clears the flag if the lock was lost."""
        if not self._locked:
            return True
        ok = db.renew_writer_lock(session, self.owner)
        if not ok:
            self._locked = False
        return ok

    def release_writer(self) -> None:
        """Give up the writer lock so another process can start immediately."""
        if not self._locked:
            return
        self._locked = False
        with self.session_factory() as session:
            db.release_writer_lock(session, self.owner)

    def _ensure_locked(self, force: bool = False) -> bool:
        """Acquire the lock if we do not hold it. Returns True if acquired here."""
        if self._locked:
            return False
        self.acquire_writer(force=force)
        return True

    # -- position -------------------------------------------------------------

    def _resolve_position(self, session: Session) -> tuple[str | None, int | None]:
        """Return ``(cursor, start_ledger)``; exactly one is not ``None``."""
        cursor = db.get_state(session, db.STATE_CURSOR)
        if cursor:
            return cursor, None
        stored_start = db.get_state(session, db.STATE_START_LEDGER)
        if stored_start:
            return None, int(stored_start)
        if self.config.start_ledger is not None:
            start = self.config.start_ledger
            log.info("first run: starting at START_LEDGER=%s", start)
        else:
            start = self.rpc.get_latest_ledger()
            log.info("first run: START_LEDGER unset, starting at latest ledger %s", start)
        db.set_state(session, db.STATE_START_LEDGER, str(start))
        session.commit()
        return None, start

    # -- coverage -------------------------------------------------------------

    def _coverage_start(
        self, session: Session, start: int | None, cursor: str | None
    ) -> int | None:
        """First ledger this poll can claim to scan.

        With a stored cursor but no coverage (a database from before coverage
        tracking) the cursor's ledger is used: claiming from ``START_LEDGER``
        would falsely assert completeness for history that was never verified.
        """
        if start is not None:
            return start
        end = db.coverage_end(session)
        if end is not None:
            return end + 1
        if cursor is not None:
            return ledger_from_cursor(cursor)
        stored = db.get_state(session, db.STATE_START_LEDGER)
        return int(stored) if stored else None

    def _coverage_hi(self, page: EventsPage) -> int | None:
        """Highest ledger this page proves fully scanned, if any.

        A short page means the node returned everything up to its head, so the
        whole span through ``latestLedger`` was scanned. A full page may be cut
        mid-ledger, so only the ledgers before the last returned event are safe.
        """
        short = len(page.events) < self.config.page_limit
        if short:
            candidates = [page.latest_ledger] if page.latest_ledger is not None else []
            if page.events:
                candidates.append(page.events[-1].ledger)
            return max(candidates) if candidates else None
        if page.events:
            return page.events[-1].ledger - 1
        return None

    # -- one poll ---------------------------------------------------------------

    def _store_page(
        self, session: Session, page: EventsPage, coverage_floor: int | None
    ) -> tuple[int, int | None]:
        """Insert a page, advance the cursor and record coverage atomically.

        Returns ``(rows_inserted, next_coverage_floor)``.
        """
        rows = [event_to_row(e) for e in page.events]
        inserted = db.insert_events_ignore_duplicates(session, rows)
        if coverage_floor is not None:
            hi = self._coverage_hi(page)
            if hi is not None and hi >= coverage_floor:
                db.record_coverage(session, coverage_floor, hi)
                coverage_floor = hi + 1
        if page.cursor:
            db.set_state(session, db.STATE_CURSOR, page.cursor)
        if page.latest_ledger is not None:
            db.set_state(session, db.STATE_LAST_LEDGER, str(page.latest_ledger))
        db.set_state(session, db.STATE_LAST_POLL, datetime.now(UTC).isoformat())
        session.commit()
        return inserted, coverage_floor

    def poll_once(self, stop: threading.Event | None = None) -> PollResult:
        """Fetch pages until a short page is returned, storing each one.

        Takes the single-writer lock for the duration (and releases it if this
        call acquired it). If ``stop`` is set, returns after the current page
        (every page is committed, so the next run resumes exactly there).
        Raises :class:`WriterLockError` if another indexer is writing, and
        :class:`~soroban_indexer.rpc.RpcError` on RPC failure; whatever was
        committed before the failure is kept and resumes cleanly.
        """
        new_events = 0
        pages = 0
        pruned = 0
        latest: int | None = None
        acquired_here = self._ensure_locked()
        try:
            with self.session_factory() as session:
                cursor, start = self._resolve_position(session)
                coverage_floor = self._coverage_start(session, start, cursor)
                while True:
                    if not self._renew_writer(session):
                        raise WriterLockError(
                            "lost the writer lock to another process; stopping so the two "
                            "indexers cannot write out of order"
                        )
                    try:
                        page = self.rpc.get_events(
                            start_ledger=start,
                            cursor=cursor,
                            limit=self.config.page_limit,
                            contract_ids=self.config.contract_ids,
                        )
                    except RetentionWindowError as err:
                        err.args = (retention_help(err, cursor is not None, start),)
                        raise
                    pages += 1
                    inserted, coverage_floor = self._store_page(session, page, coverage_floor)
                    new_events += inserted
                    latest = page.latest_ledger if page.latest_ledger is not None else latest
                    short = len(page.events) < self.config.page_limit
                    stalled = page.cursor is None or page.cursor == cursor
                    if page.cursor:
                        cursor, start = page.cursor, None
                    if short or stalled or (stop is not None and stop.is_set()):
                        break
                if self.config.retention_ledgers > 0:
                    pruned = db.prune_events(session, self.config.retention_ledgers)
        finally:
            if acquired_here:
                self.release_writer()
        return PollResult(
            new_events=new_events,
            pages=pages,
            cursor=cursor,
            latest_ledger=latest,
            pruned_events=pruned,
        )

    # -- maintenance ------------------------------------------------------------

    def backfill(self, from_ledger: int, to_ledger: int, *, force: bool = False) -> BackfillResult:
        """Re-scan an explicit ledger range without moving the live cursor.

        Events are inserted idempotently and the range is recorded as covered.
        The single-writer lock is held for the whole run so a backfill cannot
        interleave with the live indexer. Raises :class:`WriterLockError` if
        another writer holds the lock, or :class:`~soroban_indexer.rpc.RpcError`
        on RPC failure (already-inserted pages are kept).
        """
        if from_ledger < 1:
            raise ValueError("from_ledger must be >= 1")
        if to_ledger < from_ledger:
            raise ValueError("to_ledger must be >= from_ledger")

        acquired_here = self._ensure_locked(force=force)
        new_events = 0
        pages = 0
        cursor: str | None = None
        start: int | None = from_ledger
        latest: int | None = None
        last_event_ledger: int | None = None
        saw_beyond = False
        try:
            with self.session_factory() as session:
                while True:
                    if not self._renew_writer(session):
                        raise WriterLockError("lost the writer lock during backfill")
                    try:
                        page = self.rpc.get_events(
                            start_ledger=start,
                            cursor=cursor,
                            limit=self.config.page_limit,
                            contract_ids=self.config.contract_ids,
                        )
                    except RetentionWindowError as err:
                        if err.latest_ledger is not None and from_ledger > err.latest_ledger:
                            msg = (
                                f"backfill --from {from_ledger} is newer than the node's "
                                f"latest ledger {err.latest_ledger}"
                            )
                        else:
                            window = (
                                f"{err.oldest_ledger}..{err.latest_ledger}"
                                if err.oldest_ledger is not None
                                else "an unknown range"
                            )
                            msg = (
                                f"backfill --from {from_ledger} is outside the node's "
                                f"retention window ({window}); choose --from inside it"
                            )
                        err.args = (msg,)
                        raise
                    pages += 1
                    if page.latest_ledger is not None:
                        latest = page.latest_ledger
                    if page.events:
                        last_event_ledger = page.events[-1].ledger
                        if page.events[-1].ledger > to_ledger:
                            saw_beyond = True
                    rows = [
                        event_to_row(e) for e in page.events if from_ledger <= e.ledger <= to_ledger
                    ]
                    new_events += db.insert_events_ignore_duplicates(session, rows)
                    session.commit()
                    short = len(page.events) < self.config.page_limit
                    stalled = page.cursor is None or page.cursor == cursor
                    if saw_beyond or short or stalled:
                        break
                    cursor = page.cursor
                    start = None

                coverage_to: int | None
                if saw_beyond:
                    coverage_to = to_ledger
                elif latest is not None:
                    coverage_to = min(to_ledger, latest)
                elif last_event_ledger is not None:
                    coverage_to = min(to_ledger, last_event_ledger)
                else:
                    coverage_to = None
                if coverage_to is not None and coverage_to >= from_ledger:
                    db.record_coverage(session, from_ledger, coverage_to)
                    session.commit()
                else:
                    coverage_to = None
        finally:
            if acquired_here:
                self.release_writer()

        log.info(
            "backfill %s..%s: inserted %d event(s) over %d page(s); covered through %s",
            from_ledger,
            to_ledger,
            new_events,
            pages,
            coverage_to,
        )
        return BackfillResult(
            from_ledger=from_ledger,
            to_ledger=to_ledger,
            coverage_to=coverage_to,
            new_events=new_events,
            pages=pages,
        )

    def audit(self, from_ledger: int | None = None, to_ledger: int | None = None) -> AuditResult:
        """Report scanned-ledger gaps between ``from_ledger`` and ``to_ledger``.

        Defaults come from the stored start ledger and the node's latest
        ledger. The RPC node's retention window is probed so ledgers it has
        already pruned are reported separately (they cannot be backfilled).
        Read-only; no writer lock needed.
        """
        with self.session_factory() as session:
            ranges = db.get_coverage_ranges(session)
            stored_start = db.get_state(session, db.STATE_START_LEDGER)

        latest = self.rpc.get_latest_ledger()
        audit_to = latest if to_ledger is None else min(to_ledger, latest)
        if from_ledger is None:
            if stored_start:
                audit_from = int(stored_start)
            elif ranges:
                audit_from = ranges[0][0]
            else:
                audit_from = audit_to
        else:
            audit_from = from_ledger

        if audit_from > audit_to:
            return AuditResult(
                from_ledger=audit_from,
                to_ledger=audit_to,
                latest_ledger=latest,
                oldest_retained=None,
                coverage=ranges,
                gaps=[],
                unrecoverable=[],
            )

        oldest: int | None = None
        try:
            probe = self.rpc.get_events(
                start_ledger=audit_from,
                limit=1,
                contract_ids=self.config.contract_ids,
            )
            oldest = probe.oldest_ledger
        except RetentionWindowError as err:
            oldest = err.oldest_ledger

        unrecoverable: list[tuple[int, int]] = []
        effective_from = audit_from
        if oldest is not None and audit_from < oldest:
            unrecoverable.append((audit_from, min(oldest - 1, audit_to)))
            effective_from = oldest

        gaps = (
            db.find_coverage_gaps(ranges, effective_from, audit_to)
            if effective_from <= audit_to
            else []
        )
        return AuditResult(
            from_ledger=audit_from,
            to_ledger=audit_to,
            latest_ledger=latest,
            oldest_retained=oldest,
            coverage=ranges,
            gaps=gaps,
            unrecoverable=unrecoverable,
        )

    # -- loop -------------------------------------------------------------------

    def run_forever(
        self,
        stop: threading.Event | None = None,
        max_polls: int | None = None,
        on_poll: Callable[[PollResult], None] | None = None,
        force_lock: bool = False,
    ) -> None:
        """Poll until ``stop`` is set (or ``max_polls`` successful polls happen).

        Takes the single-writer lock for the whole run and releases it on exit.
        If another indexer holds it and ``force_lock`` is false, logs and
        returns without polling. Once running it never raises: RPC errors and
        unexpected exceptions are logged and retried with exponential backoff
        capped at ``BACKOFF_MAX_SECONDS``. Each retry waits a random time
        between half and all of the current backoff (see :func:`jittered`).
        """
        stop = stop or threading.Event()
        try:
            self.acquire_writer(force=force_lock)
        except WriterLockError as err:
            log.error("cannot start indexer: %s", err)
            return
        try:
            backoff = self.config.backoff_initial_seconds
            polls = 0
            log.info(
                "indexer started: rpc=%s contracts=%s page_limit=%s interval=%ss",
                self.config.rpc_url,
                ",".join(self.config.contract_ids) or "<all>",
                self.config.page_limit,
                self.config.poll_interval_seconds,
            )
            while not stop.is_set():
                try:
                    result = self.poll_once(stop)
                except WriterLockError as err:
                    log.error("%s", err)
                    break
                except RetentionWindowError as err:
                    delay = jittered(backoff)
                    log.error("RPC retention window error (retrying in %.1fs): %s", delay, err)
                except RateLimitedError as err:
                    delay = jittered(backoff)
                    if err.retry_after is not None:
                        delay = max(delay, err.retry_after)
                    log.warning("RPC rate limited, retrying in %.1fs: %s", delay, err)
                except RpcError as err:
                    delay = jittered(backoff)
                    log.warning("RPC error, retrying in %.1fs: %s", delay, err)
                except Exception:  # noqa: BLE001 - the loop must never die
                    delay = jittered(backoff)
                    log.exception("unexpected error in indexer loop, retrying in %.1fs", delay)
                else:
                    if result.new_events or result.pages > 1 or result.pruned_events:
                        log.info(
                            "indexed %d new events in %d page(s), pruned %d; latest ledger %s",
                            result.new_events,
                            result.pages,
                            result.pruned_events,
                            result.latest_ledger,
                        )
                    if on_poll is not None:
                        on_poll(result)
                    polls += 1
                    backoff = self.config.backoff_initial_seconds
                    if max_polls is not None and polls >= max_polls:
                        break
                    stop.wait(self.config.poll_interval_seconds)
                    continue
                stop.wait(delay)
                backoff = min(max(backoff * 2, 0.1), self.config.backoff_max_seconds)
        finally:
            self.release_writer()
        log.info("indexer stopped")
