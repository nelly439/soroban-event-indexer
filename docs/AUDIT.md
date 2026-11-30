# Repository audit

Date: 2026-11-30. Audited commit: `9e0c22e` (branch `main`, clean working tree).
Environment: Linux, Python 3.12.3, Node 25.6.1, Docker 28.1.1, Rust 1.98.1,
Stellar CLI 28.0.0. The public testnet RPC (`https://soroban-testnet.stellar.org`,
protocol 30) was reachable.

Everything below was run during this audit. Nothing was changed before this
file was written.

## 1. Layout

```
backend/                  Python package `soroban_indexer` (FastAPI, SQLAlchemy, stellar-sdk)
  soroban_indexer/
    config.py             env vars -> validated Config; ENV_VARS is the source of truth
    rpc.py                JSON-RPC client for getLatestLedger / getEvents, error classification
    decoder.py            SCVal XDR -> JSON (big ints as strings, addresses as strkeys)
    db.py                 SQLAlchemy models + queries (SQLite / PostgreSQL)
    indexer.py            polling loop: pagination, cursor committed with events, backoff
    api.py                read-only REST API: /health /events /events/{id} /contracts /stats
    cli.py                `soroban-indexer index|serve|init-db|reset-cursor|status`
  tests/                  147 unit tests (pytest)
  Dockerfile              one image for indexer and API
frontend/                 React 19 + TypeScript dashboard (Vite), nginx in Docker
  src/api.ts              typed fetch client used by the dashboard (not a published SDK)
  src/test/               21 unit tests (vitest)
tests-e2e/
  fake_rpc.py             fake Stellar RPC producing synthetic events
  test_e2e.py             7 tests that run the real CLI processes against the fake RPC
scripts/
  docs_check.py           checks env vars in docs/configuration.md and .env.example
  demo.sh                 runs the stack locally without Docker against the fake RPC
docs/                     configuration.md, api.md, decoding.md, operations.md
docker-compose*.yml       default (SQLite + testnet), postgres override, offline demo override
.github/workflows/ci.yml  lint, mypy, docs check, unit tests (SQLite + PostgreSQL), e2e,
                          frontend tests/build, Docker demo smoke test
Makefile                  install, test, lint, typecheck, docs-check, e2e, build, demo, up*, down
```

Note: there is **no TypeScript SDK** package. `frontend/src/api.ts` is the
dashboard's internal client. Any description of the project that mentions an SDK
is not accurate today.

## 2. Existing checks (working copy, existing venv)

| Command | Result |
| --- | --- |
| `make lint` | pass (`All checks passed!`, `22 files already formatted`) |
| `make typecheck` | pass (mypy strict: `no issues found in 9 source files`; `tsc -b` clean) |
| `make docs-check` | pass (`docs OK: 13 variables documented consistently`) |
| `make test-backend` | pass: `147 passed`, coverage **99%** (1 deprecation warning from starlette's TestClient) |
| `make test-frontend` | pass: `21 passed` |
| `make e2e` | pass: `7 passed in 22.75s` |
| `make build` | pass (JS bundle 231.65 kB, 72.08 kB gzip) |

GitHub Actions: the last two CI runs on `main` (2026-10-29) concluded `success`.

## 3. README quickstart from a clean clone

Cloned to `/tmp/sei-clean` and followed the README.

| Step | Result |
| --- | --- |
| `make install` | works |
| `export CONTRACT_IDS=CDLZ…CYSC; soroban-indexer index` | works against the **real testnet**: indexed 343 events from the native XLM contract, ledgers 6005730–6005738, in about 45 s |
| `soroban-indexer serve` | works when port 8000 is free. On this machine 8000 was taken by an existing `make up-demo` Docker stack, so uvicorn logged `address already in use`. **Trap:** a `curl localhost:8000` then silently answers from the *other* process. Repeated with `API_PORT=8011`: `/stats`, `/events`, `/contracts` returned the real testnet data. |
| `cp .env.example .env && docker compose up -d --build` | works (run with `API_PUBLISH_PORT=8021 FRONTEND_PUBLISH_PORT=8081` to avoid the same port clash). API healthy, 287 real testnet events from 32 contracts within about 25 s, dashboard HTTP 200. |
| `make help` | works, but **does not list `e2e`**: its regex `^[a-z-]+:` does not match target names with digits. |

## 4. Make targets mentioned in docs

Every `make` target named in Markdown (`help`, `up`, `up-postgres`, `up-demo`,
`down`, `install`, `demo`, `check`, `test`, `e2e`) exists in the Makefile.

About the earlier `No rule to make target 'up-demo'`: it reproduces exactly
when `make up-demo` is run from the parent folder
(`self-hostable_event_indexer/`), which has no Makefile. The Makefile has had
`up-demo` since commit `9e0c22e`. The docs and the Makefile were not out of sync;
the README just does not say to `cd` into the repo first.

The current `docs-check` only checks environment variables. It does not check
make targets, API routes or Markdown links.

## 5. Bugs found against the real testnet

1. **Retention-window detection is broken on the current RPC.** `rpc.py` looks
   for the message `must be between the oldest ledger: X and the latest ledger: Y`.
   Testnet (protocol 30) now answers
   `startLedger must be within the ledger range: 5884825 - 6005784`
   (code `-32600`) for a too-old `START_LEDGER`, a pruned cursor, **and** a
   `START_LEDGER` in the future. Result: the "How to fix" message promised in
   `docs/operations.md` never appears. A user whose indexer was stopped for more
   than about 7 days gets a generic `RPC error, retrying` warning forever.
   Reproduce with `START_LEDGER=100 soroban-indexer index --once`.
2. `inSuccessfulContractCall` is no longer returned by the current RPC, so the
   column is always `null` for new events. This is handled (it is nullable), but
   the docs do not say so.

## 6. Git and project facts

| Item | Status |
| --- | --- |
| Commits | 2 (`f5da079` scaffold, `9e0c22e` "complete …": 64 files, +7961 lines) |
| Date range | 2026-10-29 16:57 to 18:54 (+0100), one afternoon |
| Authors | 1 (`nelly439`) |
| Branches / tags / releases | `main` only / none / none |
| LICENSE | yes (MIT) |
| CI workflow | yes (`.github/workflows/ci.yml`), passing |
| Issue templates, PR template | no |
| CONTRIBUTING, CODE_OF_CONDUCT, SECURITY, CHANGELOG | no |
| GitHub stars / forks / issues | 0 / 0 / 0 (public API, 2026-11-30) |

## 7. Weakest areas, ranked

Ranked by impact on what reviewers said they look at: code substance,
documentation substance, and relevance to Stellar.

1. **No proof that it works on a real network.** Every test uses a fake RPC.
   Nothing in the repo shows a real testnet run, and there is no example
   contract. Bug 5.1 shows the cost: the code was never run against today's RPC.
   (Relevance to Stellar, code substance.)
2. **The history looks like a one-shot drop.** Nearly all the code landed in one
   commit on one afternoon, with no issues, releases or follow-up. Only real
   incremental work over time fixes this; it cannot be faked and must not be.
   (Maintainer activity.)
3. **The retention-window bug** (5.1) breaks the main recovery path in the
   operations guide. (Code substance.)
4. **Features Soroban developers need are missing.** Filtering by topic
   position (only `topic0` today), cursor pagination (offset plus `COUNT(*)` on
   every request gets slow on large tables), a `backfill` command for a fixed
   ledger range, `/metrics` and indexer lag in health, and jitter in the backoff.
   (Code substance.)
5. **No positioning.** Nothing explains how the project relates to existing
   Stellar indexing tools or when not to use it. (Relevance, documentation.)
6. **Missing community files**: CONTRIBUTING, CODE_OF_CONDUCT, SECURITY,
   CHANGELOG, issue and PR templates, roadmap. (Documentation substance.)
7. **Small issues**: `make help` hides `e2e`; `docs-check` covers env vars only;
   the README does not say to `cd` into the repo; `scripts/demo.sh` hard-codes
   ports 8000 and 5173 and still prints "Dashboard: …" when a port is busy
   (the failure only shows in `.demo-work/api.log`).

What is already strong: clean, typed, well-commented code; 99% backend
coverage; real end-to-end tests that run the CLI; correct cursor and transaction
handling; PostgreSQL tested in CI; accurate docs for the features that exist.
