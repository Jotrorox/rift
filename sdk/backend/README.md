# Rift backend SDKs

These libraries run in backend applications and native server plugins. The
Gyr proxy has its own build and does not link this Cargo workspace.

| Package | Purpose |
| --- | --- |
| [rift-messaging](messaging/src/lib.rs) | Tokio QUIC connection, subscriptions, request/reply, ordered publishing and durable consumers |
| [rift-permissions](permissions/src/lib.rs) | Typed permission model, wire codecs, local resolver, fallback compiler, replica and LuckPerms conversion |
| [rift-permissions-client](permissions-client/src/lib.rs) | Tracked player snapshots, typed writes, notifications and offline policies |
| [rift-permissions-testing](testing/src/lib.rs) | In-memory implementation of the same Rust service trait |
| [rift-permissions-ffi](ffi/src/lib.rs) | Shared library and [C header](ffi/include/rift_perms.h) |

Build and test from this directory with a Rust 2024 toolchain and C compiler.

```sh
cargo test --locked --workspace
cargo build --locked --release -p rift-permissions-ffi
cargo doc --locked --workspace --no-deps
```

See the [integration guide](../../docs/permissions-clients.md) for backend
configuration, Rust examples, C ownership rules and the live tests.
The [Pumpkin adapter](../../adapters/pumpkin/src/lib.rs) uses these same client crates.
