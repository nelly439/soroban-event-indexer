extern crate std;

use super::{DemoContract, DemoContractClient};
use soroban_sdk::{
    testutils::{Address as _, Events as _},
    vec, Address, Env, IntoVal, Symbol, Val,
};

fn setup() -> (Env, DemoContractClient<'static>) {
    let env = Env::default();
    env.mock_all_auths();
    let id = env.register(DemoContract, ());
    let client = DemoContractClient::new(&env, &id);
    (env, client)
}

#[test]
fn increment_counts_and_emits_event() {
    let (env, client) = setup();
    let alice = Address::generate(&env);
    assert_eq!(client.increment(&alice), 1);
    assert_eq!(client.increment(&alice), 2);

    // events().all() holds the events of the last invocation only.
    assert_eq!(
        env.events().all(),
        vec![
            &env,
            (
                client.address.clone(),
                vec![
                    &env,
                    Symbol::new(&env, "increment").into_val(&env),
                    alice.into_val(&env)
                ],
                2u32.into_val(&env),
            ),
        ]
    );
    assert_eq!(client.count(), 2);
}

#[test]
fn transfer_emits_sep41_shaped_event() {
    let (env, client) = setup();
    let from = Address::generate(&env);
    let to = Address::generate(&env);
    client.transfer(&from, &to, &1_000_000_000_000_000_000_000i128);

    let topics: soroban_sdk::Vec<Val> = vec![
        &env,
        Symbol::new(&env, "transfer").into_val(&env),
        from.into_val(&env),
        to.into_val(&env),
    ];
    assert_eq!(
        env.events().all(),
        vec![
            &env,
            (
                client.address.clone(),
                topics,
                1_000_000_000_000_000_000_000i128.into_val(&env)
            ),
        ]
    );
}

#[test]
#[should_panic(expected = "amount must be positive")]
fn transfer_rejects_non_positive_amount() {
    let (env, client) = setup();
    let a = Address::generate(&env);
    client.transfer(&a, &a, &0);
}

#[test]
fn transfer_requires_auth_from_sender() {
    let (env, client) = setup();
    let from = Address::generate(&env);
    let to = Address::generate(&env);
    client.transfer(&from, &to, &5);
    let auths = env.auths();
    assert_eq!(auths.len(), 1);
    assert_eq!(auths[0].0, from);
}
