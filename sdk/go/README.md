# Rift Go component SDK

The [public Go package](rift/doc.go) wraps
[rift:plugin@0.3.0](../../wit/rift-plugin.wit) for the Gyr component host.
Start with the [Go guide](../../docs/plugins-go.md) and
[working command example](../../examples/plugins/go/main.go).

From the repository root, run the Go tests and check the generated code.

```sh
make -C sdk/go test
make -C sdk/go check-bindings
```

The SDK includes the bindings in `internal/gen`. Normal builds need only
the Go module dependency recorded in [go.mod](go.mod). To refresh the
bindings after a contract change, run `make -C sdk/go generate`. The
[generator script](regenerate.sh) uses `wit-bindgen-go` v0.7.0 from
`PATH` when available and fetches that version with `go run` otherwise.

Bindings target the `core` world. The public package exposes the
[services implemented by Rift](../../docs/plugins.md#component-lifecycle-and-services).
TinyGo supplies the WASI interfaces when it builds the `plugin` world.
Use the component store for persistence. The host mounts no guest paths.
See the [grant examples](../../docs/plugins-go.md#permission-bus-and-server-grants)
before using permission edits, management calls, bus requests or streams.
Run `make sdk-go` at the repository root to check the bindings and exercise
both the [deferred command](../../examples/plugins/go/main.go) and the
[policy subscriber](../../examples/plugins/go/policy/main.go) on Rift.
