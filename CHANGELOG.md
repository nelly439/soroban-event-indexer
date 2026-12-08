# Changelog

All notable changes to this project are documented here. The format is based
on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
aims to follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Single-writer lock: the indexer claims a row in the new `indexer_lock` table
  and renews a heartbeat while it works. A second indexer on the same database
  refuses to start instead of interleaving pages, and a lock left by a killed
  process expires after `WRITER_LEASE_SECONDS` (default 120). `index --force`
  takes over immediately. The lock is released on graceful shutdown.
- `RPC_MAX_RPS` caps client-side RPC requests per second (default `0` = no cap).
  HTTP 429 responses now honour the `Retry-After` header: the indexer waits at
  least the requested delay.
- Scanned ledger ranges are recorded in the new `ledger_coverage` table
  (merged into disjoint spans) as the indexer works, so "no events" can be
  told apart from "never scanned".
- `soroban-indexer backfill --from L --to L`: idempotently re-index an explicit
  ledger range under the writer lock without moving the live cursor. Reports
  `complete: false` when `--to` is past the node head.
- `soroban-indexer audit [--from L] [--to L]`: print scanned-ledger gaps and
  the part older than RPC retention as JSON; exits `1` when actionable gaps
  exist.
- `GET /events/stream`: Server-Sent Events that follow new events (oldest
  first) with the same filters as `GET /events`. Supports a `from_ledger`
  replay, `limit`, a `cursor` query parameter and resumable `Last-Event-ID`;
  idle streams send keep-alive comments. It polls the database, so it works
  with multiple API replicas.
- Schema migrations are now managed by Alembic and recorded in
  `alembic_version`; `index`, `serve` and `init-db` migrate on start. Fresh
  databases are created by the initial revision, and pre-Alembic databases
  (including 0.1.0) are upgraded and stamped without losing data. Added
  `make db-migrate` and `make db-revision`.
- `RETENTION_LEDGERS`: keep only events from the newest N scanned ledgers and
  prune older ones after each poll (`0` = keep everything). The new
  `soroban-indexer prune [--keep N]` command applies the window immediately.
  Cursor, lock and scanned-ledger coverage are left untouched.
- `GET /metrics`: Prometheus text-format gauges for event counters, per-type
  breakdown, indexer lag and last-seen ledger. Unknown values are omitted.
- `GET /health` now reports `indexer.last_poll_at`, `last_poll_age_seconds`
  and `last_seen_ledger`; pass `max_poll_age_seconds` to get `503
  indexer_stale` when the indexer falls behind.
- Cursor pagination for `GET /events`: every response has `next_cursor`; pass
  it back as `cursor` to continue. Stable when new events arrive and fast on
  deep pages. `with_total=false` skips the `COUNT(*)`. Offset paging still
  works.
- `GET /events` filters `topic1`, `topic2` and `topic3` (exact match, same rules
  as `topic0`), e.g. `?topic0=transfer&topic1=G…` for the transfers sent by one
  account. Existing databases are upgraded on start: the columns are added and
  filled from the stored decoded topics.
- Retry delays after RPC errors are jittered: each wait is random between half
  and all of the current backoff.
- `examples/demo-contract`: a small Soroban contract (soroban-sdk 29) that
  emits `increment` and SEP-41-shaped `transfer` events, with tests and deploy
  instructions. CI runs its format, lint and tests.
- `make testnet-smoke` (needs network): indexes recent native-XLM events from
  the public testnet and checks the API.
- `docs/TESTNET_VERIFICATION.md`: a recorded run against the real testnet.
- `make docs-check` also checks that every `make` target in the docs exists,
  every API route is documented in `docs/api.md`, and every relative Markdown
  link resolves.
- `docs/AUDIT.md`: repository audit.

### Fixed

- The retention-window error from current Stellar RPC versions
  (`startLedger must be within the ledger range: X - Y`) is recognised again,
  so the actionable "How to fix" message is shown. A `START_LEDGER` in the
  future gets its own message.
- `make help` lists targets whose names contain digits (`e2e`).
- `scripts/demo.sh` stops with an error when one of its ports is in use,
  instead of printing the dashboard URL while a process has failed.

### Documentation

- README: clone and `cd` steps; note about port 8000 being in use.
- `in_successful_contract_call` is `null` for events from current RPC versions.

## [0.1.0] - 2026-10-29

First version: polling indexer with an atomic cursor, SCVal decoder, SQLite
and PostgreSQL storage, REST API, CLI, React dashboard, Docker setup,
end-to-end tests against a fake RPC, and documentation.
