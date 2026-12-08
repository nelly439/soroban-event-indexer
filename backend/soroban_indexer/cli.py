"""Command-line entry point: ``soroban-indexer <command>``.

Commands:

* ``index``         run the polling indexer (``--once`` for a single poll)
* ``backfill``      re-index an explicit ledger range without moving the cursor
* ``audit``         report scanned-ledger gaps (and anything past RPC retention)
* ``prune``         delete events older than the retention window
* ``serve``         run the REST API with uvicorn
* ``init-db``       create tables and exit
* ``reset-cursor``  forget the stored cursor / start ledger
* ``status``        print database stats and indexer progress as JSON
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
from collections.abc import Sequence
from types import FrameType

from sqlalchemy import delete

from . import __version__, db
from .config import Config, ConfigError, load_config
from .indexer import Indexer, WriterLockError
from .rpc import RpcClient, RpcError

log = logging.getLogger("soroban_indexer")


def setup_logging(level: str) -> None:
    """Configure root logging with a compact, greppable format."""
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


def cmd_index(config: Config, once: bool, force: bool = False) -> int:
    """Run the indexer until SIGINT/SIGTERM (or a single poll with ``once``)."""
    engine = db.make_engine(config.database_url)
    db.init_db(engine)
    stop = threading.Event()

    def _handle(signum: int, _frame: FrameType | None) -> None:
        log.info("received signal %s, shutting down", signum)
        stop.set()

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

    with RpcClient(
        config.rpc_url, timeout=config.rpc_timeout_seconds, max_rps=config.rpc_max_rps
    ) as rpc:
        indexer = Indexer(config, rpc, db.make_session_factory(engine))
        if once:
            try:
                result = indexer.poll_once()
            except WriterLockError as err:
                log.error("poll failed: %s", err)
                return 1
            except RpcError as err:
                log.error("poll failed: %s", err)
                return 1
            print(
                json.dumps(
                    {
                        "new_events": result.new_events,
                        "pages": result.pages,
                        "cursor": result.cursor,
                        "latest_ledger": result.latest_ledger,
                        "pruned_events": result.pruned_events,
                    }
                )
            )
            return 0
        indexer.run_forever(stop, force_lock=force)
    return 0


def cmd_backfill(config: Config, from_ledger: int, to_ledger: int, force: bool) -> int:
    """Re-index an explicit ledger range without touching the live cursor."""
    if from_ledger < 1 or to_ledger < from_ledger:
        print("backfill needs 1 <= --from <= --to", file=sys.stderr)
        return 2
    engine = db.make_engine(config.database_url)
    db.init_db(engine)
    with RpcClient(
        config.rpc_url, timeout=config.rpc_timeout_seconds, max_rps=config.rpc_max_rps
    ) as rpc:
        indexer = Indexer(config, rpc, db.make_session_factory(engine))
        try:
            result = indexer.backfill(from_ledger, to_ledger, force=force)
        except (WriterLockError, RpcError) as err:
            log.error("backfill failed: %s", err)
            return 1
    print(
        json.dumps(
            {
                "from_ledger": result.from_ledger,
                "to_ledger": result.to_ledger,
                "coverage_to": result.coverage_to,
                "new_events": result.new_events,
                "pages": result.pages,
                "complete": result.complete,
            }
        )
    )
    return 0


def cmd_audit(config: Config, from_ledger: int | None, to_ledger: int | None) -> int:
    """Print scanned-ledger gaps as JSON. Exits 1 when actionable gaps exist."""
    engine = db.make_engine(config.database_url)
    db.init_db(engine)
    with RpcClient(
        config.rpc_url, timeout=config.rpc_timeout_seconds, max_rps=config.rpc_max_rps
    ) as rpc:
        indexer = Indexer(config, rpc, db.make_session_factory(engine))
        try:
            result = indexer.audit(from_ledger, to_ledger)
        except RpcError as err:
            log.error("audit failed: %s", err)
            return 1
    print(json.dumps(result.to_dict(), indent=2))
    return 0 if result.ok else 1


def cmd_prune(config: Config, keep_ledgers: int | None) -> int:
    """Delete events older than the retention window and print the count."""
    keep = config.retention_ledgers if keep_ledgers is None else keep_ledgers
    if keep <= 0:
        print("prune needs RETENTION_LEDGERS > 0 or --keep N", file=sys.stderr)
        return 2
    engine = db.make_engine(config.database_url)
    db.init_db(engine)
    with db.make_session_factory(engine)() as session:
        deleted = db.prune_events(session, keep)
    print(json.dumps({"keep_ledgers": keep, "pruned_events": deleted}))
    return 0


def cmd_serve(config: Config) -> int:
    """Serve the API on ``API_HOST:API_PORT``."""
    import uvicorn

    from .api import create_app

    uvicorn.run(
        create_app(config),
        host=config.api_host,
        port=config.api_port,
        log_level=config.log_level.lower(),
    )
    return 0


def cmd_init_db(config: Config) -> int:
    """Create database tables."""
    db.init_db(db.make_engine(config.database_url))
    print("database initialised")
    return 0


def cmd_reset_cursor(config: Config) -> int:
    """Delete the stored cursor and start ledger; indexed events are kept."""
    engine = db.make_engine(config.database_url)
    db.init_db(engine)
    with db.make_session_factory(engine)() as session:
        session.execute(
            delete(db.IndexerState).where(
                db.IndexerState.key.in_([db.STATE_CURSOR, db.STATE_START_LEDGER])
            )
        )
        session.commit()
    print("cursor reset; the next run starts at START_LEDGER or the latest ledger")
    return 0


def cmd_status(config: Config) -> int:
    """Print stats and indexer state as JSON."""
    engine = db.make_engine(config.database_url)
    db.init_db(engine)
    with db.make_session_factory(engine)() as session:
        out = {**db.event_stats(session), "state": db.get_all_state(session)}
    print(json.dumps(out, indent=2, default=str))
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser."""
    parser = argparse.ArgumentParser(
        prog="soroban-indexer",
        description="Index Soroban contract events from Stellar RPC and serve them over HTTP. "
        "Configuration comes from environment variables (see docs/configuration.md).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    p_index = sub.add_parser("index", help="run the polling indexer")
    p_index.add_argument("--once", action="store_true", help="poll once, print a summary, exit")
    p_index.add_argument(
        "--force",
        action="store_true",
        help="start even if another indexer holds the single-writer lock (unsafe)",
    )
    p_backfill = sub.add_parser(
        "backfill", help="re-index an explicit ledger range without moving the cursor"
    )
    p_backfill.add_argument("--from", dest="from_ledger", type=int, required=True)
    p_backfill.add_argument("--to", dest="to_ledger", type=int, required=True)
    p_backfill.add_argument(
        "--force",
        action="store_true",
        help="take the writer lock even if another indexer holds it (unsafe)",
    )
    p_audit = sub.add_parser("audit", help="report scanned-ledger gaps as JSON")
    p_audit.add_argument("--from", dest="from_ledger", type=int, default=None)
    p_audit.add_argument("--to", dest="to_ledger", type=int, default=None)
    p_prune = sub.add_parser("prune", help="delete events older than the retention window")
    p_prune.add_argument(
        "--keep",
        dest="keep_ledgers",
        type=int,
        default=None,
        help="ledgers to keep (default: RETENTION_LEDGERS)",
    )
    sub.add_parser("serve", help="run the REST API")
    sub.add_parser("init-db", help="create database tables")
    sub.add_parser("reset-cursor", help="forget the stored cursor and start ledger")
    sub.add_parser("status", help="print stats and indexer state as JSON")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Returns a process exit code."""
    args = build_parser().parse_args(argv)
    try:
        config = load_config()
    except ConfigError as err:
        print(f"configuration error: {err}", file=sys.stderr)
        return 2
    setup_logging(config.log_level)
    if args.command == "index":
        return cmd_index(config, once=args.once, force=args.force)
    if args.command == "backfill":
        return cmd_backfill(config, args.from_ledger, args.to_ledger, args.force)
    if args.command == "audit":
        return cmd_audit(config, args.from_ledger, args.to_ledger)
    if args.command == "prune":
        return cmd_prune(config, args.keep_ledgers)
    if args.command == "serve":
        return cmd_serve(config)
    if args.command == "init-db":
        return cmd_init_db(config)
    if args.command == "reset-cursor":
        return cmd_reset_cursor(config)
    return cmd_status(config)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
