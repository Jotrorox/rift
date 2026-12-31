# Rift Rust component SDK

Implement [`rift_plugin::Plugin`](src/lib.rs) in a Rust `cdylib` and
export the type with `rift_plugin::export!`. The SDK uses `wit-bindgen`
to generate the `core` bindings from the repository's
[WIT contract](../../wit/rift-plugin.wit). Rust links the component when
targeting `wasm32-wasip2`.

Follow the [Rust guide](../../docs/plugins-rust.md) to run the
[localized welcome plugin](../../examples/plugins/rust/src/lib.rs). From
the repository root, run the tests and generate local API documentation.

```sh
make -C sdk/rust test docs
make -C examples/plugins/rust
```

By default, the generated API documentation starts at
`build/sdk/rust/target/doc/rift_plugin/index.html`. Set `CARGO_TARGET_DIR`
to share a different Cargo target directory across these commands.
Run `make sdk-rust` at the repository root for the live guest test.
The host mounts no guest paths. Use the private store for persistence
and check the [grant examples](../../docs/plugins-rust.md#permission-bus-and-server-grants)
before using permission edits, management calls, bus requests or streams.
