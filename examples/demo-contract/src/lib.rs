//! A tiny contract whose only job is to emit events that
//! `soroban-event-indexer` can index. It is not a token: balances are not
//! tracked, `transfer` only checks auth and emits a SEP-41-shaped event.
#![no_std]

use soroban_sdk::{contract, contractevent, contractimpl, symbol_short, Address, Env, Symbol};

const COUNT: Symbol = symbol_short!("COUNT");

/// Emitted by `increment`. Topics: `["increment", caller]`, data: the new count (u32).
#[contractevent(data_format = "single-value")]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Increment {
    #[topic]
    pub caller: Address,
    pub count: u32,
}

/// Emitted by `transfer`. Same shape as a SEP-41 token transfer event:
/// topics `["transfer", from, to]`, data: the amount (i128).
#[contractevent(data_format = "single-value")]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct Transfer {
    #[topic]
    pub from: Address,
    #[topic]
    pub to: Address,
    pub amount: i128,
}

#[contract]
pub struct DemoContract;

#[contractimpl]
impl DemoContract {
    /// Add one to the stored counter, emit `increment` and return the new value.
    pub fn increment(env: Env, caller: Address) -> u32 {
        caller.require_auth();
        let count: u32 = env.storage().instance().get(&COUNT).unwrap_or(0) + 1;
        env.storage().instance().set(&COUNT, &count);
        env.storage().instance().extend_ttl(100, 100_000);
        Increment { caller, count }.publish(&env);
        count
    }

    /// Return the current counter value.
    pub fn count(env: Env) -> u32 {
        env.storage().instance().get(&COUNT).unwrap_or(0)
    }

    /// Emit a `transfer` event. `from` must authorize; `amount` must be positive.
    pub fn transfer(env: Env, from: Address, to: Address, amount: i128) {
        from.require_auth();
        if amount <= 0 {
            panic!("amount must be positive");
        }
        Transfer { from, to, amount }.publish(&env);
    }
}

#[cfg(test)]
mod test;
