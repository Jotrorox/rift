# C component SDK

The [C header](../sdk/c/rift.h) wraps the generated names, text builders,
decisions, hook registration, menu responses and configuration parsing.
[Weak defaults](../sdk/c/rift_plugin_defaults.c) handle unused exports.
The [example](../examples/plugins/c/upper.c) accepts `/upper some text`,
runs a job on a separate worker and sends the result to the player who
submitted it. It capitalizes ASCII and preserves other UTF-8 bytes.

## Build and run

Install [wasi-sdk](https://github.com/WebAssembly/wasi-sdk/releases/tag/wasi-sdk-27)
27 and Rust's Cargo. Run these commands from the Rift repository.

```sh
export WASI_SDK_PATH=/opt/wasi-sdk
cargo install wit-bindgen-cli --locked --version 0.63.0
python3 -m venv build/venv
build/venv/bin/python -m pip install -r tests/requirements-quic.txt
make sdk-c
```

This builds the Gyr proxy and component runner, compiles the C guest and
runs the [player tests](../tests/sdk_c.py). Additional guests test
permission replication, local and remote server management, broker calls,
authenticated profiles, command tooltips and deferred decisions. The
example itself needs no Python packages. To run it manually,
start a backend on loopback port 25566 and run the following commands.

```sh
cp examples/plugins/c/rift.lua build/sdk/c/
./rift check build/sdk/c/rift.lua
./rift --config build/sdk/c/rift.lua
```

The [example configuration](../examples/plugins/c/rift.lua) grants only
the imports used by the component. `background.run` submits jobs,
`players.message` sends results, and the SDK uses `log.log` to report
host errors. Enable `background = true` to start the worker.

## Write a guest

Include `rift.h`, implement `exports_rift_plugin_handler_init` and the
hooks you register. Build one or more C files as a component.

```sh
sdk/c/build.sh -o plugin.wasm plugin.c
```

The [build script](../sdk/c/build.sh) generates bindings from the bundled
[WIT contract](../wit/rift-plugin.wit) in a temporary directory. It links
a reactor with the WASI Preview 2 toolchain. A reactor has no `main`.
Use the [supported imports](plugins.md#component-lifecycle-and-services)
when calling generated functions directly. Reserved functions in the WIT
contract fail at link time if used.

- Free each incoming owned argument once, including on an error path.
  The example moves the worker's input buffer into the output instead.
- Returned strings and lists must be owned. Use `rift_string_dup`,
  `rift_decision_message` or the registration helpers. The bindings free
  results after the host copies them.
- Inputs to imports are borrowed for the call. A string view from
  `rift_str` or `rift_text_plain` is suitable. Free any owned result or
  error returned by an import.
- Keep primary and worker state separate. Match completions by handle.
  Restarting the instance discards its pending work.

## Host calls and ownership

`rift_version()` returns the Rift release as an owned `rift_string_t`.
The generated `rift_plugin_meta_api(&out)` returns the WIT API version.
Use `rift_text_to_mini(text, language, &out, &err)` to convert a borrowed
`rift_text_t` to [Rift mini markup](text.md). Pass `NULL` for the default
language.

The text, server and bus helpers take a required result pointer followed
by an optional `rift_string_t *err`. They return `true` for success. On
failure the output is empty or zero and the error belongs to the caller.
Pass `NULL` for `err` to log the failure instead. Include `log.log` in
the component's `allow` list when using helpers that log errors.

```c
rift_string_t out, err;
if (rift_server_control("servers", "{}", &out, &err)) {
    rift_log(RIFT_INFO, "Servers " RIFT_STR_FMT, RIFT_STR_ARG(out));
    rift_string_free(&out);
} else {
    rift_log(RIFT_WARN, "Lookup failed " RIFT_STR_FMT, RIFT_STR_ARG(err));
    rift_string_free(&err);
}
```

### Permissions

Pass `&ctx->uuid` as `id`. The proxy accepts compact and dashed UUIDs.
Grant each write import explicitly in `components.NAME.allow`. Only the
running primary instance can edit permissions. Edits use the [permission
engine](permissions.md) and are audited as `component:NAME`. Configured
nodes are read-only. In a replicated store, acceptance can precede commitment.

| Helper | Import | Result |
| --- | --- | --- |
| `rift_set_permission(id, node, &value)` | `permissions.set` | Success. Pass a pointer to a `bool` for an explicit grant or denial, or `NULL` to remove the global node |
| `rift_add_group(id, group, expiry)` | `permissions.add-group` | Whether membership or expiry changed |
| `rift_remove_group(id, group)` | `permissions.remove-group` | Whether membership changed |
| `rift_groups(id)` | `permissions.groups` | Effective memberships. Release with `rift_string_list_free(&groups)` |
| `rift_list_groups()` | `permissions.list-groups` | JSON group directory. Release with `rift_string_free(&out)` |
| `rift_set_meta(id, key, value, contexts, expiry)` | `permissions.set-meta` | Whether metadata changed. Pass `NULL` for `value` to remove it |

Use future Unix seconds for `expiry`, or zero for a permanent value. Supply
`contexts` as a JSON object such as `{"server":"lobby","world":"spawn"}`
or pass `NULL` for the global scope. Metadata values can use up to 1024 bytes.
The host accepts up to 256 context pairs within the component frame limit.
Writes log errors and return `false`. Use the generated imports directly
to distinguish an unchanged result from a host error.

### Managed servers

Each helper runs on the active primary and requires its own explicit
`servers.FUNCTION` grant. Free the returned receipt or JSON string with
`rift_string_free`. A receipt acknowledges the operation. Check the
[managed server state](managed-servers.md) to confirm completion.

| Helper | Grant |
| --- | --- |
| `rift_server_create(group, &out, &err)` | `servers.create` |
| `rift_server_remove(name, &out, &err)` | `servers.remove` |
| `rift_server_start(name, &out, &err)` | `servers.start` |
| `rift_server_stop(name, &out, &err)` | `servers.stop` |
| `rift_server_download(template_name, &out, &err)` | `servers.download` |
| `rift_server_control(operation, payload_json, &out, &err)` | `servers.control` and the corresponding action grant for a mutation |

The [server controls](plugins.md#server-controls) accept a JSON object of
up to 8 KiB, including status, nodes, player transfers and administrative
actions. Use `servers`, `groups`, `templates` or `nodes` with `{}` or
`NULL` to read a snapshot. For `nodes`, a console or HTTP operator also
needs the `servers` permission. For `create`, `group-start` and `group-stop`, provide
`group` and optionally `peer`. For `start`, `stop`, `remove` and `restart`,
provide `name`. Restart requires both start and stop grants. Use `download`
with `template` and an optional `refresh` boolean, or `sync` with `source`.
Both require the download grant.

### Requests and retained messages

Use an active primary or background worker and explicitly grant `bus.request` or
`bus.stream-publish`. Both helpers borrow a byte buffer and its length,
including any embedded zeros.

- `rift_bus_request(subject, data, len, timeout_ms, &reply, &err)` waits for
  the first binary reply. Free the `rift_bytes_t` with `rift_bytes_free(&reply)`.
  Set `timeout_ms` to 1 through 60000. Rift reserves at least 100 ms of
  the remaining hook or job deadline for returning to the guest.
  A primary cannot wait on its own subscription. For built-in
  subjects only the [network API](messaging-subjects.md#network-api) accepts
  requests, with additional player grants for lookup, listing and transfer.
- `rift_bus_stream_publish(subject, data, len, &sequence, &err)` writes to
  exactly one matching [retained stream](messaging.md#retained-streams).
  The result is a `uint64_t` sequence number. A timeout can occur after
  commitment. Check the stream before retrying.

For both calls the payload fits in 65,524 bytes minus the subject
length. Replies fit in 65,523 bytes. Broker limits can be lower.

## Deferred decisions

Call `rift_background_defer(&ticket)` from `login`, `initial-server`,
`before-transfer`, `chat`, a player's `command`, or `kick`. This reserves
one answer for the current hook. Its one-second deadline starts when the
hook enters the queue. A deferred hook still returns a well-formed
decision, usually `rift_decision_continue(ret)`.

To delegate work, enable `background = true` and include
`background.defer`, `background.run`, `background.resolve` and `log.log`
in the allowlist. Store the `uint64_t` ticket alongside the distinct job
handle from `rift_background_run`. In `job-done`, look up the ticket and
call `rift_background_resolve(ticket, &answer)` on the primary. If job
submission fails, resolve immediately with an appropriate fallback.
Use the same decision types that the original hook accepts.

Resolution consumes the decision even on error and resets it to
`continue`. It returns `false` for an expired, rejected or already answered
ticket. Free the job outcome separately with `rift_job_outcome_free`.
