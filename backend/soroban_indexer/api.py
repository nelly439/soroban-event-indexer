"""Read-only REST API over the indexed events (FastAPI).

NOTE: this module intentionally does *not* use ``from __future__ import
annotations``. FastAPI resolves the ``Annotated[..., Depends(...)]`` aliases
below at runtime; with postponed evaluation it would mistake the session
dependency for a query parameter.
"""

import asyncio
import base64
import binascii
import json
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__, db
from .config import Config, load_config

log = logging.getLogger("soroban_indexer.api")

MAX_LIMIT = 500

#: Server-Sent Events tuning: rows fetched per query and idle keep-alive period.
SSE_BATCH_SIZE = 100
SSE_HEARTBEAT_SECONDS = 15.0

#: Clock used for poll-age calculations; tests replace it.
_now: Callable[[], datetime] = lambda: datetime.now(UTC)  # noqa: E731


# --- response models -----------------------------------------------------------


class ErrorBody(BaseModel):
    """Machine-readable error description."""

    code: str = Field(examples=["not_found"])
    message: str
    details: Any | None = None


class ErrorResponse(BaseModel):
    """Envelope used for every non-2xx response."""

    error: ErrorBody


class HealthIndexer(BaseModel):
    """How recently the indexer process completed a poll."""

    last_poll_at: str | None
    last_poll_age_seconds: float | None = Field(
        description="Seconds since the last successful poll; null if never polled."
    )
    last_seen_ledger: int | None = Field(description="Latest ledger reported by RPC.")


class HealthOut(BaseModel):
    """Liveness / readiness result."""

    status: Literal["ok"]
    database: Literal["ok"]
    version: str
    indexer: HealthIndexer


class EventOut(BaseModel):
    """A decoded contract event."""

    id: str = Field(description="RPC event id; unique and stable.")
    ledger: int
    ledger_closed_at: str | None
    contract_id: str | None
    type: str = Field(description="contract, system or diagnostic")
    tx_hash: str | None
    in_successful_contract_call: bool | None
    topics: list[Any] = Field(description="Decoded topics (see docs/decoding.md).")
    value: Any = Field(description="Decoded event value (see docs/decoding.md).")
    topics_xdr: list[str] = Field(description="Original base64 XDR of each topic.")
    value_xdr: str = Field(description="Original base64 XDR of the value.")
    decode_ok: bool = Field(description="False if any topic or the value failed to decode.")


class EventsPageOut(BaseModel):
    """A page of events, newest first."""

    items: list[EventOut]
    total: int | None = Field(
        description="Number of events matching the filters; null if `with_total=false`."
    )
    limit: int
    offset: int
    next_cursor: str | None = Field(
        description="Pass as `cursor` to get the next page; null on the last page."
    )


class ContractOut(BaseModel):
    """Aggregate information about one contract."""

    contract_id: str
    event_count: int
    first_ledger: int
    last_ledger: int


class ContractsOut(BaseModel):
    """All contracts that have emitted at least one indexed event."""

    items: list[ContractOut]


class IndexerStatus(BaseModel):
    """Progress information written by the indexer process."""

    cursor: str | None
    start_ledger: int | None
    last_seen_ledger: int | None = Field(description="Latest ledger reported by RPC.")
    last_poll_at: str | None


class StatsOut(BaseModel):
    """Database-wide counters plus indexer progress."""

    total_events: int
    contracts: int
    min_ledger: int | None
    max_ledger: int | None
    undecodable_events: int
    events_by_type: dict[str, int]
    indexer: IndexerStatus


# --- indexer progress / metrics -------------------------------------------------


def _parse_time(raw: str | None) -> datetime | None:
    """Parse an ISO timestamp written by the indexer; ``None`` if absent or bad."""
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _state_int(state: dict[str, str], key: str) -> int | None:
    raw = state.get(key)
    return int(raw) if raw else None


def _indexer_health(state: dict[str, str]) -> HealthIndexer:
    last_poll = _parse_time(state.get(db.STATE_LAST_POLL))
    age = (_now() - last_poll).total_seconds() if last_poll else None
    return HealthIndexer(
        last_poll_at=state.get(db.STATE_LAST_POLL),
        last_poll_age_seconds=age,
        last_seen_ledger=_state_int(state, db.STATE_LAST_LEDGER),
    )


def _prom_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _prom_number(value: float) -> str:
    """Exact sample value: integers without exponent, other floats via repr."""
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def render_metrics(stats: dict[str, Any], state: dict[str, str]) -> str:
    """Render Prometheus text format (0.0.4). Unknown values are omitted."""
    health = _indexer_health(state)
    last_poll = _parse_time(state.get(db.STATE_LAST_POLL))
    gauges: list[tuple[str, str, list[tuple[str, float | None]]]] = [
        ("info", "Build information.", [(f'{{version="{__version__}"}}', 1)]),
        ("events", "Events stored in the database.", [("", stats["total_events"])]),
        (
            "undecodable_events",
            "Stored events whose topics or value failed to decode.",
            [("", stats["undecodable_events"])],
        ),
        ("contracts", "Distinct contracts with stored events.", [("", stats["contracts"])]),
        (
            "events_by_type",
            "Stored events by event type.",
            [
                (f'{{type="{_prom_escape(t)}"}}', n)
                for t, n in sorted(stats["events_by_type"].items())
            ],
        ),
        (
            "max_indexed_ledger",
            "Highest ledger among stored events.",
            [("", stats["max_ledger"])],
        ),
        (
            "rpc_latest_ledger",
            "Latest ledger the RPC reported at the last poll.",
            [("", health.last_seen_ledger)],
        ),
        (
            "last_poll_timestamp_seconds",
            "Unix time of the last successful poll.",
            [("", last_poll.timestamp() if last_poll else None)],
        ),
        (
            "last_poll_age_seconds",
            "Seconds since the last successful poll (indexer lag).",
            [("", health.last_poll_age_seconds)],
        ),
    ]
    lines = []
    for name, help_text, samples in gauges:
        full = f"soroban_indexer_{name}"
        lines += [f"# HELP {full} {help_text}", f"# TYPE {full} gauge"]
        lines += [
            f"{full}{labels} {_prom_number(value)}"
            for labels, value in samples
            if value is not None
        ]
    return "\n".join(lines) + "\n"


# --- cursors -------------------------------------------------------------------


def encode_cursor(ledger: int, event_id: str) -> str:
    """Opaque cursor for the position just after ``(ledger, event_id)``."""
    return base64.urlsafe_b64encode(f"{ledger}:{event_id}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[int, str]:
    """Inverse of :func:`encode_cursor`. Raises :class:`ApiError` (400) if invalid."""
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        ledger, event_id = raw.split(":", 1)
        if not event_id:
            raise ValueError("empty id")
        return int(ledger), event_id
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ApiError(
            400, "bad_request", "invalid cursor: use a next_cursor value returned by this API"
        ) from exc


def _sse_event(row: dict[str, Any]) -> str:
    """Format one event as a Server-Sent Events message.

    ``id`` is the same opaque cursor shape as ``next_cursor``; EventSource sends
    it back as ``Last-Event-ID`` on reconnect, which resumes after this event.
    """
    event_id = encode_cursor(row["ledger"], row["id"])
    payload = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
    return f"id: {event_id}\ndata: {payload}\n\n"


# --- errors --------------------------------------------------------------------

_STATUS_CODES = {
    400: "bad_request",
    404: "not_found",
    405: "method_not_allowed",
    422: "validation_error",
    500: "internal_error",
    503: "unavailable",
}


class ApiError(Exception):
    """Raise from a handler to return the standard error envelope."""

    def __init__(self, status: int, code: str, message: str, details: Any | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def _error(status: int, code: str, message: str, details: Any | None = None) -> JSONResponse:
    """Build the standard ``{"error": {...}}`` response."""
    body = ErrorResponse(error=ErrorBody(code=code, message=message, details=details))
    return JSONResponse(status_code=status, content=body.model_dump())


def _install_error_handlers(app: FastAPI) -> None:
    """Make every error (ours, routing, validation, crashes) use one shape."""

    @app.exception_handler(ApiError)
    async def _api_error(_req: Request, exc: ApiError) -> JSONResponse:
        return _error(exc.status, exc.code, exc.message, exc.details)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_req: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _STATUS_CODES.get(exc.status_code, "error")
        return _error(exc.status_code, code, str(exc.detail))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_req: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {"loc": list(e.get("loc", [])), "msg": e.get("msg"), "type": e.get("type")}
            for e in exc.errors()
        ]
        return _error(422, "validation_error", "Invalid request parameters", details)

    @app.exception_handler(Exception)
    async def _unhandled(_req: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error", exc_info=exc)
        return _error(500, "internal_error", "Internal server error")


# --- app factory ---------------------------------------------------------------

_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    422: {"model": ErrorResponse, "description": "Invalid parameters"},
}


def create_app(config: Config | None = None, engine: Engine | None = None) -> FastAPI:
    """Create the FastAPI application.

    ``engine`` may be injected (tests); otherwise one is built from
    ``config.database_url``. Tables are created if missing.
    """
    config = config or load_config()
    engine = engine or db.make_engine(config.database_url)
    db.init_db(engine)
    session_factory = db.make_session_factory(engine)

    app = FastAPI(
        title="Soroban Event Indexer API",
        version=__version__,
        description=(
            "Read-only API over Soroban contract events indexed from Stellar RPC. "
            "Integers larger than 2^53-1 are returned as decimal strings."
        ),
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(config.cors_origins),
        allow_methods=["GET"],
        allow_headers=["*"],
    )
    _install_error_handlers(app)

    def get_session() -> Iterator[Session]:
        """Yield a database session for one request."""
        with session_factory() as session:
            yield session

    SessionDep = Annotated[Session, Depends(get_session)]  # noqa: N806

    @app.get("/health", response_model=HealthOut, responses={503: {"model": ErrorResponse}})
    def health(
        session: SessionDep,
        max_poll_age_seconds: Annotated[
            float | None,
            Query(
                gt=0,
                description=(
                    "If set, return 503 `indexer_stale` when the indexer has not completed "
                    "a poll for longer than this (or never has)."
                ),
            ),
        ] = None,
    ) -> HealthOut:
        """Return ``ok`` if the API is up and the database answers a query.

        Also reports how long ago the indexer last completed a poll.
        """
        try:
            session.execute(text("SELECT 1"))
            state = db.get_all_state(session)
        except Exception as exc:  # noqa: BLE001
            raise ApiError(503, "unavailable", f"database unavailable: {exc}") from exc
        indexer = _indexer_health(state)
        age = indexer.last_poll_age_seconds
        if max_poll_age_seconds is not None and (age is None or age > max_poll_age_seconds):
            seen = "never" if age is None else f"{age:.0f}s ago"
            raise ApiError(
                503,
                "indexer_stale",
                f"indexer last completed a poll {seen} (limit {max_poll_age_seconds:g}s)",
            )
        return HealthOut(status="ok", database="ok", version=__version__, indexer=indexer)

    @app.get(
        "/metrics",
        response_class=PlainTextResponse,
        responses={200: {"content": {"text/plain": {}}, "description": "Prometheus text"}},
    )
    def metrics(session: SessionDep) -> PlainTextResponse:
        """Prometheus metrics: event counters and indexer progress (all gauges)."""
        body = render_metrics(db.event_stats(session), db.get_all_state(session))
        return PlainTextResponse(body, media_type="text/plain; version=0.0.4; charset=utf-8")

    @app.get(
        "/events",
        response_model=EventsPageOut,
        responses={400: {"model": ErrorResponse}, **_ERROR_RESPONSES},
    )
    def list_events(
        session: SessionDep,
        contract_id: Annotated[
            str | None, Query(max_length=64, description="Exact contract strkey (C...).")
        ] = None,
        type: Annotated[  # noqa: A002 - public query parameter name
            Literal["contract", "system", "diagnostic"] | None,
            Query(description="Event type."),
        ] = None,
        topic0: Annotated[
            str | None,
            Query(
                description=(
                    "Exact match on the first decoded topic. Strings/symbols/addresses match "
                    "verbatim (e.g. `transfer`); other values match their compact JSON."
                )
            ),
        ] = None,
        topic1: Annotated[
            str | None, Query(description="Exact match on the second topic (as topic0).")
        ] = None,
        topic2: Annotated[
            str | None, Query(description="Exact match on the third topic (as topic0).")
        ] = None,
        topic3: Annotated[
            str | None, Query(description="Exact match on the fourth topic (as topic0).")
        ] = None,
        from_ledger: Annotated[int | None, Query(ge=0, description="Inclusive.")] = None,
        to_ledger: Annotated[int | None, Query(ge=0, description="Inclusive.")] = None,
        limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
        cursor: Annotated[
            str | None,
            Query(
                max_length=200,
                description="`next_cursor` from the previous page. Cannot be used with offset.",
            ),
        ] = None,
        with_total: Annotated[
            bool, Query(description="Count matching events (`total`). Set false to skip it.")
        ] = True,
    ) -> EventsPageOut:
        """List events, newest first (ledger desc, then id desc).

        Page with `cursor` (recommended: stable and fast on deep pages) or with
        `offset`.
        """
        if from_ledger is not None and to_ledger is not None and from_ledger > to_ledger:
            raise ApiError(
                400, "bad_request", "from_ledger must be less than or equal to to_ledger"
            )
        if cursor is not None and offset:
            raise ApiError(400, "bad_request", "use either cursor or offset, not both")
        after = decode_cursor(cursor) if cursor is not None else None
        page = db.query_events(
            session,
            db.EventQuery(
                contract_id=contract_id,
                type=type,
                topic0=topic0,
                topic1=topic1,
                topic2=topic2,
                topic3=topic3,
                from_ledger=from_ledger,
                to_ledger=to_ledger,
                limit=limit,
                offset=offset,
                after=after,
                with_total=with_total,
            ),
        )
        last = page.rows[-1] if page.rows else None
        return EventsPageOut(
            items=[EventOut(**r.to_dict()) for r in page.rows],
            total=page.total,
            limit=limit,
            offset=offset,
            next_cursor=encode_cursor(last.ledger, last.id) if page.has_more and last else None,
        )

    @app.get(
        "/events/stream",
        responses={
            200: {
                "content": {"text/event-stream": {}},
                "description": "Server-Sent Events; each message is one event",
            },
            400: {"model": ErrorResponse},
            **_ERROR_RESPONSES,
        },
    )
    async def stream_events(
        request: Request,
        contract_id: Annotated[
            str | None, Query(max_length=64, description="Exact contract strkey (C...).")
        ] = None,
        type: Annotated[  # noqa: A002 - public query parameter name
            Literal["contract", "system", "diagnostic"] | None,
            Query(description="Event type."),
        ] = None,
        topic0: Annotated[str | None, Query(description="Exact match on topic 0.")] = None,
        topic1: Annotated[str | None, Query(description="Exact match on topic 1.")] = None,
        topic2: Annotated[str | None, Query(description="Exact match on topic 2.")] = None,
        topic3: Annotated[str | None, Query(description="Exact match on topic 3.")] = None,
        from_ledger: Annotated[int | None, Query(ge=0, description="Inclusive.")] = None,
        to_ledger: Annotated[int | None, Query(ge=0, description="Inclusive.")] = None,
        cursor: Annotated[
            str | None,
            Query(
                max_length=200,
                description=(
                    "Resume after this position: a `next_cursor` from `/events` or an SSE `id`. "
                    "Falls back to the `Last-Event-ID` request header."
                ),
            ),
        ] = None,
        limit: Annotated[
            int | None,
            Query(
                ge=1,
                le=1_000_000,
                description="Close after this many events. Omit to stream until disconnect.",
            ),
        ] = None,
        poll_interval: Annotated[
            float,
            Query(ge=0.05, le=60, description="Seconds between database polls."),
        ] = 1.0,
    ) -> StreamingResponse:
        """Stream events as Server-Sent Events, oldest first.

        With no cursor and no `from_ledger`, only events indexed after the
        connection opens are sent. With `from_ledger`, matching history is
        replayed and then followed live. Reconnects resume after the last
        received `id` via `Last-Event-ID`, so no event is skipped. Filters are
        the same as `GET /events`. `limit` is useful for scripts and tests.
        """
        if from_ledger is not None and to_ledger is not None and from_ledger > to_ledger:
            raise ApiError(
                400, "bad_request", "from_ledger must be less than or equal to to_ledger"
            )
        query = db.EventQuery(
            contract_id=contract_id,
            type=type,
            topic0=topic0,
            topic1=topic1,
            topic2=topic2,
            topic3=topic3,
            from_ledger=from_ledger,
            to_ledger=to_ledger,
            with_total=False,
        )

        def latest_position() -> tuple[int, str] | None:
            with session_factory() as session:
                return db.latest_event_position(session)

        def fetch(position: tuple[int, str] | None) -> list[dict[str, Any]]:
            with session_factory() as session:
                rows = db.query_events_after(session, query, position, SSE_BATCH_SIZE)
                return [r.to_dict() for r in rows]

        after: tuple[int, str] | None
        resume = cursor or request.headers.get("last-event-id")
        if resume is not None:
            after = decode_cursor(resume)
        elif from_ledger is not None:
            after = (from_ledger - 1, "")
        else:
            after = await run_in_threadpool(latest_position)

        async def generate() -> AsyncIterator[str]:
            nonlocal after
            sent = 0
            idle = 0.0
            while True:
                if await request.is_disconnected():
                    return
                rows = await run_in_threadpool(fetch, after)
                if rows:
                    idle = 0.0
                    for row in rows:
                        yield _sse_event(row)
                        after = (row["ledger"], row["id"])
                        sent += 1
                        if limit is not None and sent >= limit:
                            return
                    continue
                if limit is not None and sent >= limit:
                    return
                idle += poll_interval
                if idle >= SSE_HEARTBEAT_SECONDS:
                    yield ": keep-alive\n\n"
                    idle = 0.0
                await asyncio.sleep(poll_interval)

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    @app.get(
        "/events/{event_id}",
        response_model=EventOut,
        responses={404: {"model": ErrorResponse}},
    )
    def get_event(
        session: SessionDep,
        event_id: Annotated[str, Path(max_length=64, description="Event id.")],
    ) -> EventOut:
        """Return one event by id."""
        row = session.get(db.Event, event_id)
        if row is None:
            raise ApiError(404, "not_found", f"event {event_id!r} not found")
        return EventOut(**row.to_dict())

    @app.get("/contracts", response_model=ContractsOut)
    def contracts(session: SessionDep) -> ContractsOut:
        """List contracts with their event counts, busiest first."""
        return ContractsOut(items=[ContractOut(**c) for c in db.list_contracts(session)])

    @app.get("/stats", response_model=StatsOut)
    def stats(session: SessionDep) -> StatsOut:
        """Return global counters and the indexer's progress."""
        state = db.get_all_state(session)
        return StatsOut(
            **db.event_stats(session),
            indexer=IndexerStatus(
                cursor=state.get(db.STATE_CURSOR),
                start_ledger=_state_int(state, db.STATE_START_LEDGER),
                last_seen_ledger=_state_int(state, db.STATE_LAST_LEDGER),
                last_poll_at=state.get(db.STATE_LAST_POLL),
            ),
        )

    return app
