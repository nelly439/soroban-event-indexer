#!/usr/bin/env python3
"""Smoke test against the REAL Stellar testnet. Needs network access.

Runs the real ``soroban-indexer`` CLI against a public RPC and checks the
result through the real REST API:

1. ask the RPC for the latest ledger;
2. ``soroban-indexer index --once`` from ``latest - SMOKE_LEDGERS`` into a fresh
   SQLite database, filtered to one contract (default: the native XLM asset
   contract on testnet, which has transfers in nearly every ledger);
3. ``soroban-indexer serve`` on a free local port, then check ``/health``,
   ``/stats`` and ``/events`` (at least one event, every event decoded, every
   event from the requested contract, ledgers inside the requested range).

Read-only: it sends no transactions and needs no keys. Exit 0 on success.

Environment (all optional):
    RPC_URL             default https://soroban-testnet.stellar.org
    SMOKE_CONTRACT_ID   default the testnet native XLM contract
    SMOKE_LEDGERS       how far back to start, default 100

Run: ``make testnet-smoke`` or ``backend/.venv/bin/python scripts/testnet_smoke.py``.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "backend" / ".venv" / "bin" / "soroban-indexer"
TESTNET_RPC = "https://soroban-testnet.stellar.org"
#: Stellar Asset Contract for native XLM on testnet.
TESTNET_XLM = "CDLZFC3SYJYDZT7K67VZ75HPJVIEUVNIXF47ZG2FB2RMQQVU2HHGCYSC"


def rpc_latest_ledger(url: str) -> int:
    """Return ``getLatestLedger.sequence`` from the RPC."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getLatestLedger"}).encode()
    # Public RPC endpoints reject urllib's default User-Agent with HTTP 403.
    headers = {"Content-Type": "application/json", "User-Agent": "soroban-event-indexer-smoke/0.1"}
    req = urllib.request.Request(url, body, headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return int(json.load(resp)["result"]["sequence"])


def get_json(url: str) -> Any:
    """GET a URL and decode the JSON body."""
    with urllib.request.urlopen(url, timeout=10) as resp:
        return json.load(resp)


def free_port() -> int:
    """Return a TCP port that is free right now."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def check(ok: bool, message: str) -> None:
    """Print a check result; exit 1 on failure."""
    print(f"  {'ok  ' if ok else 'FAIL'} {message}")
    if not ok:
        sys.exit(1)


def main() -> int:
    """Run the smoke test."""
    rpc_url = os.environ.get("RPC_URL", TESTNET_RPC)
    contract = os.environ.get("SMOKE_CONTRACT_ID", TESTNET_XLM)
    back = int(os.environ.get("SMOKE_LEDGERS", "100"))
    if not CLI.exists():
        print("backend venv missing: run 'make install' first", file=sys.stderr)
        return 1

    print(f"testnet smoke test: rpc={rpc_url} contract={contract}")
    try:
        latest = rpc_latest_ledger(rpc_url)
    except OSError as exc:
        print(f"cannot reach {rpc_url} (this test needs network access): {exc}", file=sys.stderr)
        return 1
    start = latest - back
    print(f"latest ledger {latest}; indexing from {start}")

    with tempfile.TemporaryDirectory(prefix="sei-smoke-") as work:
        port = free_port()
        env = {
            **os.environ,
            "RPC_URL": rpc_url,
            "DATABASE_URL": f"sqlite:///{work}/smoke.db",
            "CONTRACT_IDS": contract,
            "START_LEDGER": str(start),
            "API_HOST": "127.0.0.1",
            "API_PORT": str(port),
        }
        t0 = time.monotonic()
        run = subprocess.run(
            [str(CLI), "index", "--once"], env=env, capture_output=True, text=True, timeout=300
        )
        print(f"index --once finished in {time.monotonic() - t0:.1f}s")
        if run.returncode != 0:
            print(run.stderr[-2000:], file=sys.stderr)
        check(run.returncode == 0, f"index --once exit code {run.returncode}")
        summary = json.loads(run.stdout.strip().splitlines()[-1])
        print(f"  summary: {summary}")
        check(summary["new_events"] > 0, f"indexed {summary['new_events']} events")

        api = subprocess.Popen(
            [str(CLI), "serve"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            base = f"http://127.0.0.1:{port}"
            for _ in range(50):
                try:
                    health = get_json(f"{base}/health")
                    break
                except OSError:
                    time.sleep(0.2)
            else:
                check(False, "API did not start")
            check(health.get("status") == "ok", f"/health -> {health}")

            stats = get_json(f"{base}/stats")
            check(
                stats["total_events"] == summary["new_events"],
                f"/stats total_events={stats['total_events']}",
            )
            check(stats["undecodable_events"] == 0, "no undecodable events")

            page = get_json(f"{base}/events?limit=500")
            items = page["items"]
            check(len(items) > 0, f"/events returned {len(items)} of {page['total']} events")
            check(all(e["contract_id"] == contract for e in items), "all from the contract")
            check(all(e["decode_ok"] for e in items), "all decoded")
            check(all(start <= e["ledger"] <= latest + 50 for e in items), "ledgers in range")
            first = items[0]
            print(f"  newest event: ledger {first['ledger']} topics={first['topics']}")
            print(f"                value={first['value']!r} tx={first['tx_hash']}")
        finally:
            api.terminate()
            api.wait(timeout=10)
    print("testnet smoke test passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
