# demo-contract

A tiny Soroban contract whose only job is to emit events, so you can watch
`soroban-event-indexer` pick them up on a real network. It was used for
[docs/TESTNET_VERIFICATION.md](../../docs/TESTNET_VERIFICATION.md).

| Function | Auth | Event emitted (topics → data) |
| --- | --- | --- |
| `increment(caller: Address) -> u32` | `caller` | `["increment", caller]` → new count (`u32`) |
| `count() -> u32` | none | none |
| `transfer(from: Address, to: Address, amount: i128)` | `from` | `["transfer", from, to]` → `amount` (`i128`) |

`transfer` has the same event shape as a SEP-41 token transfer, but this is
**not a token**: no balances are stored. It only checks `from`'s authorization
and that `amount > 0`, then emits the event. Events are declared with
`#[contractevent]` (soroban-sdk 29).

## Requirements

* Rust with the `wasm32v1-none` target: `rustup target add wasm32v1-none`
* [Stellar CLI](https://developers.stellar.org/docs/tools/cli) (tested with 28.0.0)

## Test and build

Run these in this folder (`examples/demo-contract`):

```sh
cargo test                 # 4 unit tests: events, auth, input check
stellar contract build     # -> target/wasm32v1-none/release/demo_contract.wasm
```

## Deploy to testnet and emit events

The key is stored by the Stellar CLI in `~/.config/stellar/identity/`, outside
this repository. Use a testnet-only key; never commit it.

```sh
stellar keys generate demo --network testnet --fund     # friendbot funds it
stellar contract deploy --network testnet --source-account demo \
  --wasm target/wasm32v1-none/release/demo_contract.wasm
# prints the contract ID (C...)

C=<contract id printed above>
ME=$(stellar keys address demo)
stellar contract invoke --id $C --source-account demo --network testnet -- increment --caller $ME
stellar contract invoke --id $C --source-account demo --network testnet -- \
  transfer --from $ME --to GDOHL6RMNHZ5MUIUUWYMAICQWB3YUCFM2Q4DVM5TVAXDQ6YHNSXY3SPH --amount 100
```

## Index the events

From the repository root, start a little before the deploy ledger (the CLI
prints transaction links; or use `getLatestLedger` before you start):

```sh
CONTRACT_IDS=$C START_LEDGER=<a ledger before your invokes> \
  backend/.venv/bin/soroban-indexer index --once
backend/.venv/bin/soroban-indexer serve        # then: curl 'localhost:8000/events?topic0=transfer'
```

A copy deployed on 2026-12-03 lives at
`CCGQKUATG2HGTAU5VMJDGWO77LMBWQ5CFSWN34NAHGQZCWMBE7RAI7HU` on testnet. Its
events fall out of the public RPC's retention window after about 7 days, so
deploy your own to reproduce the run.
