# Operating the indexer

## Processes

The service is two processes sharing one database:

* **indexer** (`soroban-indexer index`) polls Stellar RPC `getEvents` and writes
  events. Run exactly **one** per database; the indexer enforces this with a
  single-writer lock (see below).
* **api** (`soroban-indexer serve`) answers HTTP requests and streams live
  events over SSE (`GET /events/stream`). It only reads (the stream polls the
  database), so you can run as many replicas as you like.

## Guarantees

* **No gaps.** The RPC cursor is committed in the same database transaction as
  the events it follows. If the indexer is killed at any point it resumes from
  the last committed page.
* **No duplicates.** The RPC event id is the primary key and inserts ignore
  conflicts, so re-reading a page is harmless.
* **Never crashes on bad data.** Values that fail to decode are stored with a
  marker (see [decoding.md](decoding.md)).
* **Survives RPC outages.** Network errors, HTTP errors and rate limits (HTTP
  429) are retried with exponential backoff up to `BACKOFF_MAX_SECONDS`.
  Each wait is randomised between half and all of the current backoff, so
  several indexers hitting the same outage do not retry in lockstep. When the
  RPC node sends a `Retry-After` header on a 429, the indexer waits at least
  that long (if it is longer than the backoff). Set `RPC_MAX_RPS` to cap
  requests per second proactively instead of only reacting to 429s.
* **One writer at a time.** Before polling, the indexer claims a row in the
  `indexer_lock` table and renews a heartbeat as it works. A second indexer on
  the same database refuses to start: it logs which owner holds the lock and
  exits, so two processes cannot interleave pages and skip events. If a
  process is killed without cleaning up, its lease (`WRITER_LEASE_SECONDS`)
  expires and the next start takes over. `soroban-indexer index --force`
  takes over immediately (use only when you are sure the old process is gone).
* **Graceful shutdown.** `SIGINT`/`SIGTERM` stop the loop after the current
  page and release the writer lock, so a restart needs no wait; Docker's
  default 10 s stop timeout is plenty.
* **Scanned ledgers are recorded.** Each page commits its covered ledger span
  (see [Backfilling and auditing](#backfilling-and-auditing)), so you can prove
  completeness with `audit` and repair holes with `backfill`.

## The retention window

RPC nodes keep only recent history. If the indexer is stopped for longer than
the node's window, the stored cursor points at pruned ledgers and the indexer
logs an error like:

```
RPC retention window error: The stored cursor points at ledgers the RPC node has
already pruned ...; the node currently serves ledgers 51230000..51350000.
How to fix: Run `soroban-indexer reset-cursor` and set START_LEDGER ...
```

The indexer keeps retrying (so it recovers if you swap `RPC_URL` to a node with
longer retention), but it will not skip ahead on its own: losing events must be
your decision. Follow the printed instructions.

The same check covers `START_LEDGER` on a first run. Current RPC nodes answer
both a too-old and a future start ledger with
`startLedger must be within the ledger range: <oldest> - <latest>`; the indexer
tells the two apart and prints the matching fix, for example (real output from
testnet, 2026-12-03):

```
START_LEDGER=100 is older than the oldest ledger the RPC node keeps; the node
currently serves ledgers 5934462..6055421. How to fix: Set START_LEDGER to
5934462 or later, ...
START_LEDGER=999999999 is newer than the latest ledger the RPC node has seen; ...
How to fix: Set START_LEDGER to 6055422 or earlier (check the network: ...
```

## Backfilling and auditing

The indexer records every ledger span it scans in the `ledger_coverage` table.
Unlike a run of event ledger numbers, this can tell "no events here" apart from
"never looked here". Use it to fill or find holes:

```bash
# Re-scan an explicit range (idempotent; does not move the live cursor)
soroban-indexer backfill --from 5934462 --to 5940000

# Report gaps between the stored start ledger and the node head
soroban-indexer audit
soroban-indexer audit --from 5934462 --to 5950000   # explicit range
```

`backfill` takes the writer lock (so it cannot interleave with the live
indexer; `--force` overrides), inserts any missing events, and then marks the
range as covered. It never changes the cursor or `last_seen_ledger`. If `--to`
is newer than the node head, it covers up to the head and prints
`"complete": false`.

`audit` is read-only and prints JSON: `gaps` are ranges inside RPC retention
that you can fix with `backfill`; `unrecoverable` is the part older than
`oldest_retained` that this node can no longer serve. It exits `0` when there
are no gaps and `1` when there are, so it can be used as a health check.

Coverage tracking starts with the version that introduced it: on an older
database the first run assumes everything up to the current cursor was covered.
Run `backfill` for older ranges if you need to prove them.

## Retention and pruning

Storage grows with every indexed event. Set `RETENTION_LEDGERS=N` to keep only
events from the newest N ledgers, measured against the highest ledger the
indexer has scanned (not the node head), and delete older events after each
poll. `0` (the default) keeps everything.

```sh
RETENTION_LEDGERS=100000 soroban-indexer index
soroban-indexer prune --keep 100000     # apply a window immediately
```

Pruning deletes `events` rows only. The cursor, `last_seen_ledger`, the
single-writer lock and `ledger_coverage` are kept, so the indexer never rewinds
or loses its position. `audit` still reports what was scanned, but pruned
events cannot be served by the API; `backfill` can re-fetch a range that is
still inside the RPC node's retention window, though the next prune will delete
it again if it is older than your configured window. This window is unrelated
to the RPC node's own history window described above.

## CLI

```text
soroban-indexer index [--once] [--force]
                                 run the indexer (--once: one poll, print JSON summary;
                                 --force: take the writer lock even if another indexer holds it)
soroban-indexer backfill --from L --to L [--force]
                                 re-index a ledger range (idempotent; keeps the cursor)
soroban-indexer audit [--from L] [--to L]
                                 print scanned-ledger gaps as JSON; exit 1 if any
soroban-indexer prune [--keep N] delete events older than the retention window;
                                 N defaults to RETENTION_LEDGERS
soroban-indexer serve            run the REST API
soroban-indexer init-db          create or migrate tables (all commands do this automatically)
soroban-indexer reset-cursor     forget the cursor/start ledger; keeps events
soroban-indexer status           print counters and indexer state as JSON
```

Exit codes: `0` success, `1` RPC failure during `index --once`, a blocked
`backfill`, or `audit` gaps, `2` invalid configuration, a bad backfill range, or
`prune` without a positive window.

## SQLite or PostgreSQL

SQLite (the default) is fine for a few contracts and a single host; WAL mode is
enabled so the API can read while the indexer writes. Use PostgreSQL when you
index all contracts on mainnet, need several API hosts, or want managed
backups. `docker compose -f docker-compose.yml -f docker-compose.postgres.yml up -d`
runs the stack on PostgreSQL.

Switching databases does not migrate data: point `DATABASE_URL` at the new
database and the indexer starts again from `START_LEDGER`.

## Upgrading

The schema is managed by [Alembic](https://alembic.sqlalchemy.org/). Both
`index` and `serve` (and `init-db`) migrate the database to the latest revision
on start and record it in the `alembic_version` table. A fresh database is
created by the initial migration.

Databases created before Alembic are upgraded in place and then stamped at the
current revision, so no data is lost and future migrations apply normally. That
includes 0.1.0, where the upgrade adds `topic1`, `topic2` and `topic3` and
fills them from the stored decoded topics in batches of 1000 rows:

```
INFO soroban_indexer.db: schema upgrade: added events columns topic1, topic2, topic3
INFO soroban_indexer.db: schema upgrade: filled topic1..topic3 for 64 existing events
```

To run migrations explicitly (for example before starting a new image), use
`make db-migrate` or `backend/.venv/bin/alembic -c backend/alembic.ini upgrade
head`. After changing a model, generate a revision with
`make db-revision M="add index"` and review the generated file. Take a backup
first on large databases. The upgrade is safe to run from several processes at
once.

## Backups

* SQLite: `sqlite3 soroban_events.db ".backup backup.db"` (safe while running).
* PostgreSQL: `pg_dump`.

Because the cursor lives in the same database as the events, restoring a backup
also restores the matching cursor and the indexer resumes from there (provided
that ledger is still inside the RPC retention window).

## Monitoring

* `GET /health` — API and database reachable, plus `indexer.last_poll_age_seconds`.
  Pass `?max_poll_age_seconds=N` to make the endpoint itself return
  `503 indexer_stale` when the indexer is behind, so a plain HTTP check can
  page you.
* `GET /metrics` — Prometheus metrics: event counters, per-type breakdown,
  indexer lag and last-seen ledger. Scrape it directly; no exporter needed.
* `GET /stats` → `indexer.last_poll_at` — should advance every
  `POLL_INTERVAL_SECONDS`; alert if it is older than a few minutes.
* `indexer.last_seen_ledger - max_ledger` is not a reliable lag measure when
  you filter by contract (quiet contracts emit nothing for long periods); use
  `last_poll_at` instead.
