# Testnet verification

This page records a real run of the indexer against the public Stellar testnet.
Everything below is copied from the terminal. Long outputs are shortened, and
every cut is marked with `…`.

* **Date:** 2026-12-03, 12:35–12:39 UTC
* **Network:** Stellar testnet, RPC `https://soroban-testnet.stellar.org`, protocol 30
* **Tools:** Stellar CLI 28.0.0, rustc 1.98.1, soroban-sdk 29.0.1, Python 3.12.3
* **Indexer commit:** branch `phase3-testnet` (on top of `2276aaa`)
* **Contract:** [`examples/demo-contract`](../examples/demo-contract), deployed as
  `CCGQKUATG2HGTAU5VMJDGWO77LMBWQ5CFSWN34NAHGQZCWMBE7RAI7HU`
* **Ledger range indexed:** start 6055540; events in ledgers 6055545–6055550

Testnet RPC nodes keep about 7 days of history, so these exact events cannot
be re-indexed from the public RPC after about 2026-12-10. To reproduce, deploy
your own copy (see the contract's README) or run `make testnet-smoke`.

## 1. Build and test the contract

```
$ cd examples/demo-contract
$ cargo test
test test::transfer_requires_auth_from_sender ... ok
test test::transfer_rejects_non_positive_amount - should panic ... ok
test test::transfer_emits_sep41_shaped_event ... ok
test test::increment_counts_and_emits_event ... ok
test result: ok. 4 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.02s
$ stellar contract build
…
✅ Build Complete
```

## 2. Deploy to testnet

```
$ stellar keys generate sei-demo --network testnet --fund
✅ Key saved with alias sei-demo in "~/.config/stellar/identity/sei-demo.toml"
✅ Account sei-demo funded on "Test SDF Network ; September 2015"
$ stellar contract deploy --wasm target/wasm32v1-none/release/demo_contract.wasm \
    --source-account sei-demo --network testnet --alias sei-demo
…
🔗 https://stellar.expert/explorer/testnet/tx/4542f1c727200f06dfea4cb665e488140dab26cd69a7a84e8b6e8ebff271d0bd
ℹ️  Deploying contract using wasm hash 2560890396ce28e2216debafa308ab1297f01e0f67052dd7821afa53b24e4e96
…
🔗 https://stellar.expert/explorer/testnet/tx/010b17419379b28e55fd70abee63cdb49fd7421f3d6bb19a59e604080cf53373
🔗 https://lab.stellar.org/r/testnet/contract/CCGQKUATG2HGTAU5VMJDGWO77LMBWQ5CFSWN34NAHGQZCWMBE7RAI7HU
✅ Deployed!
❌ error: Contract alias sei-demo, cannot overlap with key
```

The contract was deployed. Only the optional `--alias` failed, because the alias
had the same name as the key. The rest of the run uses the contract ID directly.

Deployer account: `GB5KX6SFMGW4STAVKT4KQKQWYRYFYMQWUXUIDF5I7ZC3K4XFCU5HYHYL`.
Transfer recipient: `GDOHL6RMNHZ5MUIUUWYMAICQWB3YUCFM2Q4DVM5TVAXDQ6YHNSXY3SPH`.

## 3. Emit events

Latest ledger before the first invoke: **6055543**. After the last: **6055550**.

```
$ stellar contract invoke --id CCGQ…I7HU --source-account sei-demo --network testnet -- increment --caller GB5K…HYHYL
🔗 https://stellar.expert/explorer/testnet/tx/91f4c7b8be0a499eb359ab2d48399a23f455591c704c1efbd8516993c2eb3293
📅 CCGQ…I7HU - Success - Event: Increment (increment), caller: "GB5K…HYHYL", count: 1
1
  … (two more increments: tx 0bf4b2a6…aec68b -> 2, tx 215fce9a…adaf10 -> 3)
$ stellar contract invoke … -- transfer --from GB5K…HYHYL --to GDOH…3SPH --amount 100
🔗 https://stellar.expert/explorer/testnet/tx/1997d2f723d8e37b069a30399cfc7957a0e3c1ac6af98cf43fcb9782831c656b
$ stellar contract invoke … -- transfer … --amount 2500000000
🔗 https://stellar.expert/explorer/testnet/tx/eeaf1e9c545836bc0821e5eb6295ed007176ebb2a87da211c69dc6135ea44037
$ stellar contract invoke … -- transfer … --amount 170141183460469231731687303715884105727
🔗 https://stellar.expert/explorer/testnet/tx/bd0ce50bbe69ea956445b6fc69733e04b0caa8556da0d682891f0341199c0c8f
$ stellar contract invoke … -- count
3
```

The last amount is the largest `i128` (2^127 − 1). It checks that big integers
reach the API as exact strings.

## 4. Index them

Fresh SQLite database, filtered to the demo contract:

```
$ DATABASE_URL=sqlite:////tmp/sei-testnet/tn.db \
  CONTRACT_IDS=CCGQKUATG2HGTAU5VMJDGWO77LMBWQ5CFSWN34NAHGQZCWMBE7RAI7HU \
  START_LEDGER=6055540 backend/.venv/bin/soroban-indexer index --once
2026-12-03 13:36:46,396 INFO soroban_indexer.indexer: first run: starting at START_LEDGER=6055540
{"new_events": 6, "pages": 1, "cursor": "0026008397799227391-4294967295", "latest_ledger": 6055551}
```

(Log times are local time, UTC+1.)

## 5. Query the API

```
$ API_PORT=8011 backend/.venv/bin/soroban-indexer serve &
$ curl -s 'localhost:8011/stats'
{
    "total_events": 6,
    "contracts": 1,
    "min_ledger": 6055545,
    "max_ledger": 6055550,
    "undecodable_events": 0,
    "events_by_type": {"contract": 6},
    "indexer": {
        "cursor": "0026008397799227391-4294967295",
        "start_ledger": 6055540,
        "last_seen_ledger": 6055551,
        "last_poll_at": "2026-12-03T12:36:47.022264+00:00"
    }
}
$ curl -s 'localhost:8011/events?topic0=transfer&limit=10'
{
    "items": [
        {
            "id": "0026008389209370624-0000000000",
            "ledger": 6055550,
            "ledger_closed_at": "2026-12-03T12:36:37Z",
            "contract_id": "CCGQKUATG2HGTAU5VMJDGWO77LMBWQ5CFSWN34NAHGQZCWMBE7RAI7HU",
            "type": "contract",
            "tx_hash": "bd0ce50bbe69ea956445b6fc69733e04b0caa8556da0d682891f0341199c0c8f",
            "in_successful_contract_call": null,
            "topics": [
                "transfer",
                "GB5KX6SFMGW4STAVKT4KQKQWYRYFYMQWUXUIDF5I7ZC3K4XFCU5HYHYL",
                "GDOHL6RMNHZ5MUIUUWYMAICQWB3YUCFM2Q4DVM5TVAXDQ6YHNSXY3SPH"
            ],
            "value": "170141183460469231731687303715884105727",
            "topics_xdr": [
                "AAAADwAAAAh0cmFuc2Zlcg==",
                "AAAAEgAAAAAAAAAAeqv6RWGtyUwVVPioKhbEcFwyFqXogZeo/kW1cuUVOnw=",
                "AAAAEgAAAAAAAAAA3HX6LGnz1lEUpbDAIFCwd4oIrNQ4OrOzqC44ewdsr40="
            ],
            "value_xdr": "AAAACn////////////////////8=",
            "decode_ok": true
        },
        {
            "id": "0026008384914411520-0000000000",
            "ledger": 6055549,
            …
            "tx_hash": "eeaf1e9c545836bc0821e5eb6295ed007176ebb2a87da211c69dc6135ea44037",
            …
            "value": 2500000000,
            …
        },
        {
            "id": "0026008380619423744-0000000000",
            "ledger": 6055548,
            …
            "tx_hash": "1997d2f723d8e37b069a30399cfc7957a0e3c1ac6af98cf43fcb9782831c656b",
            …
            "value": 100,
            …
        }
    ],
    "total": 3,
    "limit": 10,
    "offset": 0
}
$ curl -s 'localhost:8011/events?topic0=increment&limit=1'
{
    "items": [
        {
            "id": "0026008376324485120-0000000000",
            "ledger": 6055547,
            …
            "tx_hash": "215fce9a9857940ee5e6a2c91c9525c41caffb0b862eee7b91b9096760adaf10",
            "topics": ["increment", "GB5KX6SFMGW4STAVKT4KQKQWYRYFYMQWUXUIDF5I7ZC3K4XFCU5HYHYL"],
            "value": 3,
            "value_xdr": "AAAAAwAAAAM=",
            "decode_ok": true
        }
    ],
    "total": 3,
    "limit": 1,
    "offset": 0
}
```

What this shows:

* All 6 events were indexed, 0 failed to decode. Each `tx_hash` matches the
  transaction the Stellar CLI printed in step 3.
* Topics are decoded: symbols as text, addresses as `G…` strkeys.
* `2500000000` and `100` fit in a JavaScript number and are returned as numbers.
  `2^127 − 1` does not and is returned as an exact string.
* `in_successful_contract_call` is `null`, because the current RPC no longer
  sends that field (see [api.md](api.md)).

## 6. Dashboard

The dashboard (`npx vite`, proxying to the API above) was captured with Playwright
driving Chrome:

![Overview](img/testnet-overview.png)

![Events list](img/testnet-events.png)

![Event detail: the i128 transfer](img/testnet-event-detail.png)

## 7. Recovery messages against the live RPC

After the Phase 2 fix (commit `cc34f92`), a bad `START_LEDGER` produces an
actionable message from the real RPC:

```
$ START_LEDGER=100 soroban-indexer index --once
… ERROR soroban_indexer: poll failed: START_LEDGER=100 is older than the oldest ledger the RPC node keeps; the node currently serves ledgers 5934462..6055421. How to fix: Set START_LEDGER to 5934462 or later, …
exit 1
$ START_LEDGER=999999999 soroban-indexer index --once
… ERROR soroban_indexer: poll failed: START_LEDGER=999999999 is newer than the latest ledger the RPC node has seen; the node currently serves ledgers 5934463..6055422. How to fix: Set START_LEDGER to 6055422 or earlier …
exit 1
```

## 8. Repeatable check: `make testnet-smoke`

`make testnet-smoke` (in [scripts/testnet_smoke.py](../scripts/testnet_smoke.py))
**needs network access**. It sends no transactions and needs no keys. It indexes
the last 100 ledgers of the native XLM contract (always busy on testnet) into a
temporary database, starts the API and checks the results. Output from
2026-12-03 12:40 UTC:

```
$ make testnet-smoke
testnet smoke test: rpc=https://soroban-testnet.stellar.org contract=CDLZFC3SYJYDZT7K67VZ75HPJVIEUVNIXF47ZG2FB2RMQQVU2HHGCYSC
latest ledger 6055589; indexing from 6055489
index --once finished in 18.7s
  ok   index --once exit code 0
  summary: {'new_events': 4330, 'pages': 44, 'cursor': '0026008578187853823-4294967295', 'latest_ledger': 6055593}
  ok   indexed 4330 events
  ok   /health -> {'status': 'ok', 'database': 'ok', 'version': '0.1.0'}
  ok   /stats total_events=4330
  ok   no undecodable events
  ok   /events returned 500 of 4330 events
  ok   all from the contract
  ok   all decoded
  ok   ledgers in range
  newest event: ledger 6055593 topics=['fee', 'GBLXL4RHYNA35EJDQL6QJLPNPFS7EQLSREWZ5TP2SITAUUA5BBY6HBMQ']
                value=-197307 tx=2362a809ee6c33d53cad20cc630de822011e6c114d5cedf8b8b7e37391d8de8f
testnet smoke test passed
```

Set `SMOKE_CONTRACT_ID` to check your own contract, `RPC_URL` for another
network, or `SMOKE_LEDGERS` to look further back.

## Earlier runs

The audit ([AUDIT.md](AUDIT.md), 2026-11-30) also ran the README quickstart
from a clean clone against testnet. Without Docker it indexed 343 native-XLM
events; with `docker compose` it indexed 287 events from 32 contracts.
