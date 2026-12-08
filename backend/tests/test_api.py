import json
import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from stellar_sdk import scval

from soroban_indexer import api as api_mod
from soroban_indexer import db
from soroban_indexer.api import create_app
from soroban_indexer.config import Config
from soroban_indexer.indexer import event_to_row
from soroban_indexer.rpc import RawEvent

from .helpers import ALICE, BOB, OTHER, TOKEN, rpc_event

SEED = [
    rpc_event(100, tx=1, contract=TOKEN),
    rpc_event(101, tx=1, contract=TOKEN, value=scval.to_int128(2**64)),
    rpc_event(102, tx=1, contract=OTHER, topics=[scval.to_symbol("mint"), scval.to_address(ALICE)]),
    rpc_event(103, tx=1, contract=OTHER, topics=[scval.to_uint32(7)], value=scval.to_void()),
    rpc_event(103, tx=2, contract=None, type="system", topics=[scval.to_symbol("core")]),
    rpc_event(104, tx=1, contract=TOKEN, topic_xdr=["garbage"], value_xdr="garbage"),
]


@pytest.fixture
def client(engine, session_factory):
    with session_factory() as s:
        db.insert_events_ignore_duplicates(s, [event_to_row(RawEvent.from_rpc(e)) for e in SEED])
        db.set_state(s, db.STATE_CURSOR, "cursor-1")
        db.set_state(s, db.STATE_START_LEDGER, "100")
        db.set_state(s, db.STATE_LAST_LEDGER, "110")
        s.commit()
    app = create_app(Config(cors_origins=("http://dash.test",)), engine=engine)
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def ids_of(resp):
    return [e["id"] for e in resp.json()["items"]]


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "database": "ok",
        "version": "0.1.0",
        "indexer": {"last_poll_at": None, "last_poll_age_seconds": None, "last_seen_ledger": 110},
    }


def set_last_poll(session_factory, when: str) -> None:
    with session_factory() as s:
        db.set_state(s, db.STATE_LAST_POLL, when)
        s.commit()


NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def frozen_now(monkeypatch):
    monkeypatch.setattr(api_mod, "_now", lambda: NOW)


def test_health_reports_poll_age(client, session_factory, frozen_now):
    set_last_poll(session_factory, (NOW - timedelta(seconds=42.5)).isoformat())
    body = client.get("/health").json()
    assert body["indexer"]["last_poll_age_seconds"] == 42.5


@pytest.mark.parametrize("age, expected", [(10, 200), (61, 503)])
def test_health_max_poll_age(client, session_factory, frozen_now, age, expected):
    set_last_poll(session_factory, (NOW - timedelta(seconds=age)).isoformat())
    r = client.get("/health", params={"max_poll_age_seconds": 60})
    assert r.status_code == expected
    if expected == 503:
        assert r.json()["error"]["code"] == "indexer_stale"
        assert "61" in r.json()["error"]["message"]


def test_health_max_poll_age_when_never_polled(client):
    r = client.get("/health", params={"max_poll_age_seconds": 60})
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "indexer_stale"


def test_health_ignores_unparseable_poll_time(client, session_factory):
    set_last_poll(session_factory, "not-a-date")
    assert client.get("/health").json()["indexer"]["last_poll_age_seconds"] is None


# Prometheus text format 0.0.4: metric{labels} value
SAMPLE_RE = re.compile(
    r'^[a-zA-Z_:][a-zA-Z0-9_:]*(\{[a-z_]+="[^"\\]*"(,[a-z_]+="[^"\\]*")*\})? -?[0-9.e+-]+$'
)


def parse_metrics(text: str) -> dict[str, float]:
    samples = {}
    for line in text.splitlines():
        if line.startswith("#"):
            assert re.match(r"^# (HELP|TYPE) [a-z_]+ .+$", line), line
            continue
        assert SAMPLE_RE.match(line), line
        name, value = line.rsplit(" ", 1)
        samples[name] = float(value)
    return samples


def test_metrics(client, session_factory, frozen_now):
    set_last_poll(session_factory, (NOW - timedelta(seconds=5)).isoformat())
    r = client.get("/metrics")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain; version=0.0.4")
    m = parse_metrics(r.text)
    assert m['soroban_indexer_info{version="0.1.0"}'] == 1
    assert m["soroban_indexer_events"] == len(SEED)
    assert m["soroban_indexer_undecodable_events"] == 1
    assert m["soroban_indexer_contracts"] == 2
    assert m['soroban_indexer_events_by_type{type="contract"}'] == 5
    assert m['soroban_indexer_events_by_type{type="system"}'] == 1
    assert m["soroban_indexer_max_indexed_ledger"] == 104
    assert m["soroban_indexer_rpc_latest_ledger"] == 110
    assert m["soroban_indexer_last_poll_timestamp_seconds"] == NOW.timestamp() - 5
    assert m["soroban_indexer_last_poll_age_seconds"] == 5
    assert "# TYPE soroban_indexer_events gauge" in r.text


def test_metrics_empty_db_omits_unknown_values(engine):
    with TestClient(create_app(Config(), engine=engine)) as c:
        m = parse_metrics(c.get("/metrics").text)
    assert m["soroban_indexer_events"] == 0
    assert "soroban_indexer_max_indexed_ledger" not in m
    assert "soroban_indexer_last_poll_age_seconds" not in m


def test_health_reports_db_failure(engine):
    app = create_app(Config(), engine=engine)
    with TestClient(app) as c:
        engine.dispose()
        import sqlalchemy

        original = sqlalchemy.orm.Session.execute

        def boom(self, *a, **k):
            raise RuntimeError("db down")

        sqlalchemy.orm.Session.execute = boom
        try:
            r = c.get("/health")
        finally:
            sqlalchemy.orm.Session.execute = original
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "unavailable"


def test_events_newest_first_and_total(client):
    r = client.get("/events")
    body = r.json()
    assert r.status_code == 200
    assert body["total"] == len(SEED)
    assert body["limit"] == 50 and body["offset"] == 0
    ledgers = [e["ledger"] for e in body["items"]]
    assert ledgers == sorted(ledgers, reverse=True)
    # Same ledger: higher id first.
    same = [e["id"] for e in body["items"] if e["ledger"] == 103]
    assert same == sorted(same, reverse=True)


def test_event_shape_and_decoding(client):
    ev = client.get(f"/events/{SEED[1]['id']}").json()
    assert ev["topics"] == ["transfer", ALICE, BOB]
    assert ev["value"] == "18446744073709551616"
    assert ev["contract_id"] == TOKEN
    assert ev["type"] == "contract"
    assert ev["decode_ok"] is True
    assert ev["value_xdr"] == SEED[1]["value"]
    assert ev["topics_xdr"] == SEED[1]["topic"]
    assert ev["tx_hash"] == SEED[1]["txHash"]
    assert ev["ledger_closed_at"] == "2026-10-29T12:00:00Z"
    assert ev["in_successful_contract_call"] is True


def test_undecodable_event_is_served_with_marker(client):
    ev = client.get(f"/events/{SEED[5]['id']}").json()
    assert ev["decode_ok"] is False
    assert ev["value"]["$undecodable"] is True
    assert ev["value"]["xdr"] == "garbage"


def test_get_event_404(client):
    r = client.get("/events/does-not-exist")
    assert r.status_code == 404
    assert r.json() == {
        "error": {
            "code": "not_found",
            "message": "event 'does-not-exist' not found",
            "details": None,
        }
    }


def test_filter_contract_id(client):
    r = client.get("/events", params={"contract_id": OTHER})
    assert set(ids_of(r)) == {SEED[2]["id"], SEED[3]["id"]}
    assert r.json()["total"] == 2


def test_filter_type(client):
    r = client.get("/events", params={"type": "system"})
    assert ids_of(r) == [SEED[4]["id"]]


def test_filter_type_invalid(client):
    r = client.get("/events", params={"type": "bogus"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "validation_error"


def test_filter_topic0_symbol(client):
    r = client.get("/events", params={"topic0": "transfer"})
    assert set(ids_of(r)) == {SEED[0]["id"], SEED[1]["id"]}


def test_filter_topic0_non_string(client):
    r = client.get("/events", params={"topic0": "7"})
    assert ids_of(r) == [SEED[3]["id"]]


def test_filter_topic1_address(client):
    r = client.get("/events", params={"topic1": ALICE})
    assert set(ids_of(r)) == {SEED[0]["id"], SEED[1]["id"], SEED[2]["id"]}


def test_filter_topic2_and_topic0_combined(client):
    r = client.get("/events", params={"topic0": "transfer", "topic2": BOB})
    assert set(ids_of(r)) == {SEED[0]["id"], SEED[1]["id"]}
    assert client.get("/events", params={"topic0": "mint", "topic2": BOB}).json()["total"] == 0


def test_filter_topic3_matches_nothing_in_seed(client):
    assert client.get("/events", params={"topic3": ALICE}).json()["total"] == 0


def test_filter_ledger_range(client):
    r = client.get("/events", params={"from_ledger": 101, "to_ledger": 103})
    assert sorted(e["ledger"] for e in r.json()["items"]) == [101, 102, 103, 103]
    r = client.get("/events", params={"from_ledger": 104})
    assert ids_of(r) == [SEED[5]["id"]]
    r = client.get("/events", params={"to_ledger": 100})
    assert ids_of(r) == [SEED[0]["id"]]


def test_combined_filters(client):
    r = client.get(
        "/events", params={"contract_id": TOKEN, "topic0": "transfer", "from_ledger": 101}
    )
    assert ids_of(r) == [SEED[1]["id"]]


def test_invalid_range(client):
    r = client.get("/events", params={"from_ledger": 10, "to_ledger": 5})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "bad_request"


def test_pagination(client):
    page1 = client.get("/events", params={"limit": 2}).json()
    page2 = client.get("/events", params={"limit": 2, "offset": 2}).json()
    page4 = client.get("/events", params={"limit": 2, "offset": 6}).json()
    assert len(page1["items"]) == 2 and len(page2["items"]) == 2
    assert not set(ids_of_json(page1)) & set(ids_of_json(page2))
    assert page4["items"] == [] and page4["total"] == len(SEED)


def ids_of_json(body):
    return [e["id"] for e in body["items"]]


def walk_with_cursor(client, **params):
    """Follow next_cursor to the end; return (ids, number of requests)."""
    ids, cursor, requests = [], None, 0
    while True:
        q = dict(params, **({"cursor": cursor} if cursor else {}))
        body = client.get("/events", params=q).json()
        requests += 1
        ids += ids_of_json(body)
        cursor = body["next_cursor"]
        if cursor is None:
            return ids, requests


@pytest.mark.parametrize("limit", [1, 2, 4, 6, 7])
def test_cursor_pagination_visits_every_event_once_in_order(client, limit):
    everything = ids_of_json(client.get("/events", params={"limit": 500}).json())
    ids, requests = walk_with_cursor(client, limit=limit)
    assert ids == everything
    assert requests == -(-len(SEED) // limit)  # no empty trailing page


def test_cursor_pagination_with_filters(client):
    ids, _ = walk_with_cursor(client, limit=1, contract_id=TOKEN)
    assert ids == ids_of_json(client.get("/events", params={"contract_id": TOKEN}).json())


def test_next_cursor_null_on_last_page(client):
    body = client.get("/events", params={"limit": 500}).json()
    assert body["next_cursor"] is None


def test_cursor_is_stable_when_new_events_arrive(client, session_factory):
    first = client.get("/events", params={"limit": 2}).json()
    with session_factory() as s:  # a newer event lands between two page requests
        db.insert_events_ignore_duplicates(s, [event_to_row(RawEvent.from_rpc(rpc_event(999)))])
        s.commit()
    second = client.get("/events", params={"limit": 2, "cursor": first["next_cursor"]}).json()
    by_offset = client.get("/events", params={"limit": 2, "offset": 2}).json()
    expected = ids_of_json(client.get("/events", params={"limit": 500}).json())[3:5]
    assert ids_of_json(second) == expected  # continues right after page one
    assert ids_of_json(by_offset) != expected  # offset paging shifted by the new event


def test_with_total_false_skips_count(client):
    body = client.get("/events", params={"limit": 2, "with_total": "false"}).json()
    assert body["total"] is None
    assert len(body["items"]) == 2 and body["next_cursor"]


@pytest.mark.parametrize("cursor", ["!!!", "bm90LWEtY3Vyc29y", "MTA6", "eDp5"])
def test_invalid_cursor_is_400(client, cursor):
    r = client.get("/events", params={"cursor": cursor})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "bad_request"
    assert "cursor" in r.json()["error"]["message"]


def test_cursor_and_offset_together_is_400(client):
    cursor = client.get("/events", params={"limit": 1}).json()["next_cursor"]
    r = client.get("/events", params={"cursor": cursor, "offset": 1})
    assert r.status_code == 400


@pytest.mark.parametrize(
    "params", [{"limit": 0}, {"limit": 501}, {"offset": -1}, {"from_ledger": "x"}]
)
def test_limit_bounds(client, params):
    r = client.get("/events", params=params)
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "validation_error"
    assert isinstance(err["details"], list) and err["details"][0]["loc"][0] == "query"


def test_limit_max_ok(client):
    assert client.get("/events", params={"limit": 500}).status_code == 200


def test_contracts(client):
    body = client.get("/contracts").json()
    assert body["items"] == [
        {"contract_id": TOKEN, "event_count": 3, "first_ledger": 100, "last_ledger": 104},
        {"contract_id": OTHER, "event_count": 2, "first_ledger": 102, "last_ledger": 103},
    ]


def test_stats(client):
    body = client.get("/stats").json()
    assert body["total_events"] == 6
    assert body["contracts"] == 2
    assert body["min_ledger"] == 100 and body["max_ledger"] == 104
    assert body["undecodable_events"] == 1
    assert body["events_by_type"] == {"contract": 5, "system": 1}
    assert body["indexer"] == {
        "cursor": "cursor-1",
        "start_ledger": 100,
        "last_seen_ledger": 110,
        "last_poll_at": None,
    }


def test_stats_empty_db(engine):
    with TestClient(create_app(Config(), engine=engine)) as c:
        body = c.get("/stats").json()
    assert body["total_events"] == 0 and body["min_ledger"] is None
    assert body["indexer"]["cursor"] is None


def test_unknown_route_uses_error_envelope(client):
    r = client.get("/nope")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"


def test_method_not_allowed(client):
    r = client.post("/events")
    assert r.status_code == 405
    assert r.json()["error"]["code"] == "method_not_allowed"


def test_internal_error_envelope(engine, session_factory):
    app = create_app(Config(), engine=engine)
    with session_factory() as s:
        s.execute(text("DROP TABLE events"))
        s.commit()
    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get("/contracts")
    assert r.status_code == 500
    assert r.json() == {
        "error": {"code": "internal_error", "message": "Internal server error", "details": None}
    }


def test_cors_header(client):
    r = client.get("/health", headers={"Origin": "http://dash.test"})
    assert r.headers["access-control-allow-origin"] == "http://dash.test"


def test_openapi_lists_all_routes(client):
    paths = client.get("/openapi.json").json()["paths"]
    assert set(paths) == {
        "/health",
        "/events",
        "/events/stream",
        "/events/{event_id}",
        "/contracts",
        "/stats",
        "/metrics",
    }
    assert client.get("/docs").status_code == 200


def test_session_is_not_a_query_parameter(client):
    # Regression guard for the `from __future__ import annotations` pitfall.
    params = client.get("/openapi.json").json()["paths"]["/health"]["get"].get("parameters", [])
    assert [p["name"] for p in params] == ["max_poll_age_seconds"]


def test_create_app_from_config_url(tmp_path):
    app = create_app(Config(database_url=f"sqlite:///{tmp_path / 'x.db'}"))
    with TestClient(app) as c:
        assert c.get("/health").status_code == 200


def parse_sse(lines):
    """Collect ``(id, payload)`` pairs from an SSE line iterator."""
    events = []
    current_id = None
    for line in lines:
        if line.startswith("id: "):
            current_id = line[4:]
        elif line.startswith("data: "):
            events.append((current_id, json.loads(line[6:])))
        elif line == "":
            current_id = None
    return events


def stream_params(**kw):
    params = {"poll_interval": 0.05, **kw}
    return params


def test_stream_replays_from_ledger_oldest_first_and_stops_at_limit(client):
    with client.stream(
        "GET", "/events/stream", params=stream_params(from_ledger=102, limit=3)
    ) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        events = parse_sse(r.iter_lines())
    assert [e["ledger"] for _, e in events] == [102, 103, 103]
    assert {e["id"] for _, e in events} == {e["id"] for e in SEED if e["ledger"] in (102, 103)}
    assert all(event_id for event_id, _ in events)  # every message has an SSE id


def test_stream_resumes_from_last_event_id(client):
    with client.stream(
        "GET", "/events/stream", params=stream_params(from_ledger=100, limit=2)
    ) as r:
        first = parse_sse(r.iter_lines())
    last_id = first[-1][0]
    assert [e["ledger"] for _, e in first] == [100, 101]

    with client.stream(
        "GET",
        "/events/stream",
        params=stream_params(limit=1),
        headers={"Last-Event-ID": last_id},
    ) as r:
        second = parse_sse(r.iter_lines())
    assert [e["ledger"] for _, e in second] == [102]


def test_stream_accepts_cursor_query_parameter(client):
    from soroban_indexer.api import encode_cursor

    cursor = encode_cursor(101, SEED[1]["id"])  # after the ledger-101 event
    with client.stream("GET", "/events/stream", params=stream_params(cursor=cursor, limit=1)) as r:
        events = parse_sse(r.iter_lines())
    assert [e["ledger"] for _, e in events] == [102]


def test_stream_filters_by_contract(client):
    with client.stream(
        "GET",
        "/events/stream",
        params=stream_params(from_ledger=100, contract_id=OTHER, limit=2),
    ) as r:
        events = parse_sse(r.iter_lines())
    assert [e["contract_id"] for _, e in events] == [OTHER, OTHER]
    assert [e["ledger"] for _, e in events] == [102, 103]


def test_stream_rejects_bad_cursor(client):
    r = client.get("/events/stream", params={"cursor": "!!not-base64!!"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "bad_request"


def test_stream_rejects_inverted_ledger_range(client):
    r = client.get("/events/stream", params={"from_ledger": 10, "to_ledger": 5})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "bad_request"


def test_latest_event_position(session_factory):
    with session_factory() as s:
        assert db.latest_event_position(s) is None
        rows = [event_to_row(RawEvent.from_rpc(e)) for e in SEED]
        db.insert_events_ignore_duplicates(s, rows)
        s.commit()
        position = db.latest_event_position(s)
    assert position is not None and position[0] == 104


def test_render_metrics_keeps_large_numbers_exact():
    stats = {
        "total_events": 123_456_789,
        "undecodable_events": 0,
        "contracts": 1,
        "events_by_type": {'we"ird\\': 2},
        "max_ledger": 60_555_501,
    }
    text = api_mod.render_metrics(stats, {})
    assert "soroban_indexer_events 123456789\n" in text
    assert "soroban_indexer_max_indexed_ledger 60555501\n" in text
    assert 'soroban_indexer_events_by_type{type="we\\"ird\\\\"} 2' in text
