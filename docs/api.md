# REST API

The API is read-only and served by `soroban-indexer serve` (port `8000` by
default). Interactive documentation generated from the code is available at
`/docs` (Swagger UI) and `/redoc`; the raw schema is at `/openapi.json`.

All responses are JSON. Large integers inside decoded values are strings — see
[decoding.md](decoding.md).

## Errors

Every non-2xx response uses the same envelope:

```json
{"error": {"code": "not_found", "message": "event 'x' not found", "details": null}}
```

| Status | `code` | When |
| --- | --- | --- |
| 400 | `bad_request` | Logically invalid parameters (e.g. `from_ledger > to_ledger`). |
| 404 | `not_found` | Unknown event id or path. |
| 405 | `method_not_allowed` | Anything other than `GET`. |
| 422 | `validation_error` | Parameter has the wrong type or is out of range; `details` lists each problem. |
| 500 | `internal_error` | Unexpected server error (details are logged, not returned). |
| 503 | `unavailable` | `/health` could not reach the database. |
| 503 | `indexer_stale` | `/health` was asked to enforce `max_poll_age_seconds` and the indexer is too far behind. |

## Endpoints

### `GET /health`

`200` when the API and the database are up; `503` otherwise. Suitable for load
balancer and container health checks. It also reports how recently the indexer
completed a poll:

```json
{
  "status": "ok",
  "database": "ok",
  "version": "0.1.0",
  "indexer": {
    "last_poll_at": "2026-12-03T12:00:00+00:00",
    "last_poll_age_seconds": 12.5,
    "last_seen_ledger": 1049
  }
}
```

`last_poll_age_seconds` (and `last_poll_at`) are `null` when the indexer has
never polled, and `last_seen_ledger` is `null` until the first poll.

| Parameter | Type | Description |
| --- | --- | --- |
| `max_poll_age_seconds` | number > 0 | If set, return `503 indexer_stale` when the indexer has not completed a poll for longer than this (or never has). Omit it to report the age without failing. |

```sh
curl 'http://localhost:8000/health?max_poll_age_seconds=120'
```

### `GET /events`

Events, newest first (ledger descending, then id descending).

| Parameter | Type | Description |
| --- | --- | --- |
| `contract_id` | string | Exact contract address (`C...`). |
| `type` | `contract` \| `system` \| `diagnostic` | Event type. |
| `topic0` | string | Exact match on the first decoded topic (see [decoding.md](decoding.md#topic-filters-topic0--topic3)). |
| `topic1`, `topic2`, `topic3` | string | Exact match on the second, third and fourth topic, same rules as `topic0`. |
| `from_ledger` | integer ≥ 0 | Inclusive lower bound. |
| `to_ledger` | integer ≥ 0 | Inclusive upper bound. |
| `limit` | 1–500, default 50 | Page size. |
| `offset` | integer ≥ 0, default 0 | Rows to skip. Cannot be combined with `cursor`. |
| `cursor` | string | `next_cursor` from the previous response: continue after it. |
| `with_total` | boolean, default `true` | `false` skips counting the matching events; `total` is then `null`. |

```sh
curl 'http://localhost:8000/events?topic0=transfer&limit=2'
```

```json
{
  "items": [
    {
      "id": "0004299262267392000-0000000000",
      "ledger": 1001,
      "ledger_closed_at": "2026-10-29T12:00:05Z",
      "contract_id": "CDLZFC3SYJYDZT7K67VZ75HPJVIEUVNIXF47ZG2FB2RMQQVU2HHGCYSC",
      "type": "contract",
      "tx_hash": "00000000000000000000000000003e9…",
      "in_successful_contract_call": true,
      "topics": ["transfer", "GAAZI4TC…CWN7", "GBRPYHIL…OX2H"],
      "value": "97678730200000000",
      "topics_xdr": ["AAAADwAAAAh0cmFuc2Zlcg==", "…", "…"],
      "value_xdr": "AAAACgAAAAAAAAAAAVrLm1i+hAA=",
      "decode_ok": true
    }
  ],
  "total": 37,
  "limit": 2,
  "offset": 0,
  "next_cursor": "MTAwMTowMDA0Mjk5MjYyMjY3MzkyMDAwLTAwMDAwMDAwMDA"
}
```

`in_successful_contract_call` is `null` for events indexed from current RPC
versions, which no longer return that field (checked on testnet, protocol 30,
2026-11-30). Stellar RPC v23.0.0 deprecated it and announced its removal
(stellar-rpc release notes, #4590). `null` means "not reported", not "failed".

#### Paging

Two ways to page through results:

* **Cursor (recommended).** Each response has `next_cursor`. Pass it back as
  `cursor` (with the same filters) to get the next page. It is `null` on the
  last page. A cursor marks a position, not a row count, so it stays fast on
  deep pages, and events indexed between two requests do not shift the
  pages: you never see an event twice or skip one. Add `with_total=false` to
  skip the `COUNT(*)`, which reads every matching row on large tables.

  ```sh
  curl 'http://localhost:8000/events?topic0=transfer&limit=100&with_total=false'
  curl 'http://localhost:8000/events?topic0=transfer&limit=100&with_total=false&cursor=MTAwMTow…'
  ```

  Treat the cursor as opaque. A malformed cursor returns `400 bad_request`.

* **Offset.** `offset += limit` until `offset >= total`. Simple, but deep
  offsets get slower, and new events arriving at the top shift every page by
  one.

### `GET /events/stream`

Live events as [Server-Sent Events](https://html.spec.whatwg.org/multipage/server-sent-events.html),
oldest first. The same filters as `GET /events` apply, plus:

| Parameter | Type | Description |
| --- | --- | --- |
| `from_ledger`, `to_ledger` | integer ≥ 0 | Inclusive bounds. With `from_ledger`, matching history is replayed before following live. |
| `cursor` | string | Resume after a `next_cursor` from `/events` or an SSE `id`. The `Last-Event-ID` header is used when this is absent. |
| `limit` | integer ≥ 1 | Close after this many events. Omit to stream until the client disconnects. |
| `poll_interval` | 0.05–60, default 1 | Seconds between database polls. |

With no cursor and no `from_ledger`, only events indexed after the connection
opens are sent. Each message carries an `id` (the same opaque cursor shape as
`next_cursor`) and a `data` line with one event (same shape as `GET /events`
items):

```text
id: MTAwMTowMDA0Mjk5MjYyMjY3MzkyMDAwLTAwMDAwMDAwMDA
data: {"id":"0004299262267392000-0000000000","ledger":1001,...}

: keep-alive
```

Browsers reconnect automatically and send the last `id` as `Last-Event-ID`, so
no event is skipped. Idle connections receive a `: keep-alive` comment every
15 seconds to stop proxies closing them. The stream polls the database, so it
works with any number of API replicas and does not depend on the indexer
process. Responses set `Cache-Control: no-cache` and `X-Accel-Buffering: no`.

```sh
curl -N 'http://localhost:8000/events/stream?topic0=transfer&from_ledger=1000'
```

### `GET /events/{id}`

One event by its RPC id (same shape as an item above), or `404`.

### `GET /contracts`

Every contract that has at least one indexed event, busiest first:

```json
{"items": [{"contract_id": "CDLZ…", "event_count": 120, "first_ledger": 1000, "last_ledger": 1049}]}
```

### `GET /stats`

Database counters plus the indexer's progress, written by the indexer on every
poll:

```json
{
  "total_events": 120,
  "contracts": 2,
  "min_ledger": 1000,
  "max_ledger": 1049,
  "undecodable_events": 0,
  "events_by_type": {"contract": 120},
  "indexer": {
    "cursor": "0004514010834280448-0000000000",
    "start_ledger": 1000,
    "last_seen_ledger": 1049,
    "last_poll_at": "2026-10-29T16:20:01.123456+00:00"
  }
}
```

If `last_poll_at` stops advancing, the indexer process is down or stuck; check
its logs.

### `GET /metrics`

Prometheus text format (`text/plain; version=0.0.4`), all gauges, no labels
except where noted. Unknown values are omitted rather than reported as `0`:

| Metric | Meaning |
| --- | --- |
| `soroban_indexer_info{version="…"}` | Always `1`; carries the build version. |
| `soroban_indexer_events` | Events stored in the database. |
| `soroban_indexer_undecodable_events` | Stored events that failed to decode. |
| `soroban_indexer_contracts` | Distinct contracts with stored events. |
| `soroban_indexer_events_by_type{type="…"}` | Event count per type (`contract`, `system`, `diagnostic`). |
| `soroban_indexer_max_indexed_ledger` | Highest ledger among stored events. |
| `soroban_indexer_rpc_latest_ledger` | Latest ledger the RPC reported at the last poll. |
| `soroban_indexer_last_poll_timestamp_seconds` | Unix time of the last successful poll. |
| `soroban_indexer_last_poll_age_seconds` | Seconds since the last successful poll (indexer lag). |

```sh
curl http://localhost:8000/metrics
```
