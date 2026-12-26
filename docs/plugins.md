# Lua and WebAssembly plugins

Use a Lua folder plugin to share code with the configuration and other Lua
modules. Use a WebAssembly component for an independent instance with a
typed host interface, an optional import allowlist and a private persistent
store. The proxy, Lua interpreter and component runner all run Gyr code.
Install `rift-component` next to `rift` for WebAssembly. A Lua-only
deployment can omit the component runner.

## Guest SDKs

Each example builds against the [same WIT interface](../wit/rift-plugin.wit)
and runs in the Gyr component runner. These toolchains are optional.

| Language | Example | End-to-end test |
| --- | --- | --- |
| [C](plugins-c.md) | [Transform player text in a worker](../examples/plugins/c/upper.c) | `make sdk-c` |
| [Go](plugins-go.md) | [Commands and storage](../examples/plugins/go/main.go) and [login policy](../examples/plugins/go/policy/main.go) | `make sdk-go` |
| [Rust](plugins-rust.md) | [Admission, chat and a menu](../examples/plugins/rust/src/lib.rs) | `make sdk-rust` |

## Lua folder plugins

Rift resolves imports relative to the main configuration file. A minimal
directory can contain the following files.

```text
rift.lua
lua/
  settings.lua
plugins/
  welcome/
    init.lua
    lua/
      welcome/
        greeting.lua
```

In `rift.lua`, load only the plugins you want to run.

```lua
local rift = require("rift")
local settings = require("settings")
local welcome = rift.plugin("welcome")
welcome.enable(settings.greeting)

return {
    listeners = { public = "127.0.0.1:25565" },
    backends = { lobby = "127.0.0.1:25566" },
    routes = { public = "lobby" },
}
```

The settings module `lua/settings.lua` returns a table.

```lua
return { greeting = "Welcome" }
```

The plugin helper `plugins/welcome/lua/welcome/greeting.lua` returns a
function.

```lua
return function(prefix, name)
    return prefix .. ", " .. name .. "!"
end
```

The entry point `plugins/welcome/init.lua` can register callbacks directly
or return an API to the caller. This example registers a callback and a
command when the configuration calls `enable`.

```lua
local rift = require("rift")
local greeting = require("welcome.greeting")
local players = require("rift.players")

return {
    enable = function(prefix)
        rift.on("join", function(p)
            players.message(p.uuid, greeting(prefix, p.name))
        end)
        rift.command("online", function()
            return tostring(players.count()) .. " online"
        end)
    end,
}
```

`rift.plugin("welcome")` runs `plugins/welcome/init.lua` once per Lua
generation. A plugin name has 1 to 128 ASCII letters, digits, underscores
or hyphens. A dotted module name such as `welcome.greeting` maps to
`lua/welcome/greeting.lua` or `lua/welcome/greeting/init.lua`. The loader
tries the configuration directory first, then each loaded plugin's
`lua/` directory in registration order. A module or plugin receives its
name as `...`. Returning no value yields `true`. A returned `false` from
a regular module requests a fresh load on the next import.

Modules and plugins share globals and a module cache. Choose namespaced
module names to avoid collisions. Only already loaded modules are available
to running callbacks. The loader rejects cycles, paths that resolve outside
the configuration directory, more than 16 nested imports, more than 64
imported files and more than 1 MiB of imported source. The main file and
individual imports are limited to 256 KiB each.

Use [Lua configuration and callbacks](lua.md) for all hooks, command
metadata, player operations, permissions, timers, messages and reload
behavior. Install Lua plugins you trust with access to those APIs.

## Install a Wasm component

Build the companion from the repository root with the same Gyr compiler
as the proxy. The two executables must be siblings.

```sh
make OUT=build build
```

The runner uses [Rift's WIT contract](../wit/rift-plugin.wit), package
`rift:plugin@0.3.0`, and the Gyr WebAssembly Component Model implementation.
A guest exports the complete `handler` interface and imports only the
services it needs. Package the guest as a Wasm component. Rift embeds the
trusted WIT at build time.

Place the component below the configuration directory and declare it in
`rift.lua`. The following example loads the
[integration fixture](../components/tests/guard.wasm) when copied to
`plugins/guard.wasm`. The fixture deliberately denies seven-character
names and traps on nine-character names. Use it only on a test deployment.

```lua
return {
    listeners = { public = "127.0.0.1:25565" },
    backends = { lobby = "127.0.0.1:25566" },
    routes = { public = "lobby" },
    permissions = {
        users = { Steve = { permissions = { ["guard.use"] = true } } },
    },
    components = {
        guard = {
            path = "plugins/guard.wasm",
            config_json = "{}",
            http = true,
            allow = {
                "players.message", "players.get", "players.names", "players.action-bar",
                "players.menu", "players.dialog", "text.plain", "permissions.has", "timers.after", "log.log",
                "bus.subscribe", "store.increment", "store.list", "store.get",
                "store.set", "store.delete",
            },
        },
    },
}
```

Run `./rift check rift.lua` before starting. The check links and
initializes each component, validates its command registrations and shuts
down the candidate. It does not fire timers, publish store changes, send
player actions or open a listener. With this fixture, Steve can run
`/greet` or its alias `/wave` to receive a reply. Completing `/wave to gu`
offers `guard`. A ping to `guard.test` uses the guest's server-list reply.

The fixture checks the exact inputs used by the integration tests. To try
the screens, connect to `localhost` with a protocol 774 client. Run
`/greet menu` and press the number key 7 while hovering over the stone in
the third slot. For `/greet dialog`, check **Ready?** and click **Confirm**.
Other input can deliberately trap this test guest.

A string entry such as `guard = "plugins/guard.wasm"` uses the defaults.
A table accepts the following keys.

| Key | Meaning |
| --- | --- |
| `path` | Required relative path to a regular `.wasm` file of at most 16 MiB under the configuration directory |
| `config_json` | A UTF-8 JSON string passed to `init`, up to 16 KiB, default `"{}"` |
| `http` | Expose the guest’s explicitly registered HTTP hook to authorized operators. Defaults to `false` |
| `background` | Start a separate process to run this component’s background jobs. Defaults to `false` |
| `allow` | Optional list of exact `interface.function` import names. Omitting it enables the default set. An empty table permits none |

A component name uses 1 to 32 lowercase ASCII letters, digits, underscores
or hyphens and starts with a letter or digit. Install up to three components
and up to 32 total Lua and Wasm plugins. Lua and Wasm command names and
aliases must be unique. Unsupported imports, missing exports and unknown
or duplicate allowlist entries fail validation. Prefer an explicit allowlist
when installing third-party code.

The default set excludes permission edits (`permissions.set`,
`permissions.add-group`, `permissions.remove-group`, `permissions.set-meta`),
all `servers` calls, `bus.request` and `bus.stream-publish`. To enable any of
them, list every import the component uses, including its ordinary imports.
Grant these capabilities only to trusted components. The reserved path
imports `meta.data-dir` and `meta.config-dir` are unavailable. Use the private
store for persistence and `config_json` for component settings.

## Component lifecycle and services

Each component has one persistent primary process and can opt into a
second process for background jobs. Both run `rift-component` with a
cleared environment, private pipes and no WASI filesystem preopens.
The runner serializes calls to each instance. Each invocation has a fuel limit
of five million instructions, at most 128 host callbacks and a 500 ms
execution budget. The proxy limits initialization to five seconds and a
subsequent worker exchange to one second. A queue of 64 requests absorbs
bursts. Player events can wait up to one second to enter execution.
Status and completion queries use a shorter 250 ms queue deadline. The
proxy checks player, server and UI arguments before acting on them.

The guest's `init` returns the commands and hooks to register. Register
only events the guest needs. An empty hook list enables ordinary events.
Chat, kick, HTTP and generic events require explicit registration.

| Group | Exports |
| --- | --- |
| Routing and admission | `route`, `status`, `login`, `initial-server` |
| Session | `join`, `before-transfer`, `after-transfer`, `disconnect`, `kick` |
| Player input | `command`, `suggest`, `chat`, `menu`, `dialog` |
| Operator extensions | `command` with console enabled, `http` |
| Background notifications | `message`, `timer`, `event` |
| Background jobs | `work-init`, `work`, `job-done` |
| Lifecycle | `init`, `shutdown` |

A component command or alias starts with a lowercase ASCII letter or digit
and can also contain hyphens and underscores. Each name is at most 32 bytes.
A command may have up to 16 aliases. All plugins share the same 64-name
limit and the same reserved names as [Lua commands](lua.md#player-commands).
Rift checks permissions before calling `command` or `suggest`. Both callbacks
receive the canonical command name even for an alias.

Use `fixed`, `players` or `servers` for standard completion. A `dynamic`
registration requires the `suggest` hook. It receives the argument text,
the current word and the one-based argument position. Return up to 32
words of 1 to 64 UTF-8 bytes. Rift filters by prefix and renders optional
tooltips in the player's language. A tooltip may contain up to 1024 encoded
bytes. Rift omits tooltips beyond the 2048-byte budget for the full list
and still sends the matching words. A component that
registers `chat` receives messages and unhandled commands on their way to
the backend. Built-ins and registered commands bypass this hook.

The `status` hook receives a ping with the selected backend when available,
the public online count, capacity and maintenance state. Return `none` to
continue or supply a patch to answer locally. Missing fields inherit the
selected [server-list settings](server-list.md) or Rift defaults. The
[Lua status limits](lua.md#server-list-responses) apply to components too.

The `event` export receives a local notification on player join, switch
and leave. Its `subject` is `rift.events.players` and `payload-json` is the
same JSON object used by the local bus producer, with `event`, `name`,
`uuid` and `server`. It needs no subscription. Broker publications and
replayed or remote messages cannot create these events. Use `message` for
subscribed data. A bounded queue holds 128 notices of up to 512 bytes
each. A slow observer may miss notices. The operator inventory reports
`event_drops`. Events pending for a retired instance are discarded.

Lua decisions run before component hooks. A Lua login redirect still passes
through the component admission checks. A component returning `continue`
leaves the decision to the remaining handlers. Text decisions are limited
to 1024 encoded bytes. A command may reply, transfer, queue or leave a
queue. A registered command consumes the input even on `continue`. Client
UI responses return to the component that opened the screen.

| Import interface | Available functions |
| --- | --- |
| `players` | `get`, `list`, `names`, `lookup`, `search`, `set-language`, `message`, `kick`, `transfer`, `broadcast`, `action-bar`, `title`, `tab-list`, `boss-bar`, `menu`, `update-menu`, `close-menu`, `dialog`, `clear-dialog` |
| `permissions` | `has`, `meta`, `groups`, `list-groups`, `set`, `add-group`, `remove-group`, `set-meta` |
| `store` | `get`, `set`, `delete`, `increment`, `list` |
| `bus` | `publish`, `subscribe`, `unsubscribe`, `request`, `stream-publish` |
| `servers` | `create`, `remove`, `start`, `stop`, `download`, `control` |
| `timers` | `after`, `every`, `cancel` |
| `text` | `render`, `plain`, `to-legacy`, `to-mini` |
| `meta` | `name`, `version`, `api`, `clock`, `time` |
| `log` | `log` |
| `background` | `run`, `is-worker`, `defer`, `resolve` |

`meta.version()` returns the Rift release. `meta.api()` identifies the WIT
contract. See [text conversion](text.md) for MiniMessage output.

Only an active primary can edit permissions or manage servers. Permission
changes use the [configured permission store](permissions.md) and identify
the component in the audit log. Send edits to the leader when permissions
are replicated. In that mode, a successful write means the leader queued
the edit. Wait for the new revision before relying on its effects.
The JSON `servers.control` interface accepts specific
[operations and arguments](plugins-c.md#managed-servers). A write through
`control` also requires the corresponding direct action grant.

`bus.request` waits for the first binary reply from a separate responder.
Give it a positive timeout in milliseconds. Rift caps the wait at 400 ms
and reserves time for the rest of the callback. Requests to the component's
own subscriptions and built-in services are rejected. `bus.stream-publish`
requires exactly one matching [stream](messaging.md#retained-streams).
It returns the committed sequence. Check the stream before retrying a
timeout as a write may already have committed.

Call `bus.subscribe` from `init`. Components share 32 subscription slots.
Each component can register 64 timers with a minimum repeating interval
of 10 ms. The private pipe limits each encoded request or response to
65,535 bytes. Filter large player lists by server. The directory supplies
joined identities and connection details, including the `visible-to` node
for hidden players. Check that node before sharing a name with another
player. `players.get` and `players.list` include authenticated profile
properties with their optional signatures. Offline profiles have none.

Use `players.lookup` with a name or UUID for a remembered player, including
one who has left. `players.search` takes a case-insensitive name prefix
and a limit of 1 through 100. Results put the most recent records first.
Grant these imports only to components you trust with player history,
including last IP addresses. With tracking disabled, lookup returns
`none`, search returns no records and language changes return `false`.

`players.set-language` saves a preference by name or UUID. Tags support
up to 32 ASCII letters, digits, hyphens and underscores. Pass `none` to
use the client locale again. `player-info.locale` keeps the reported
client locale, while `player-info.language` and `context.language` carry
the effective choice. The [Rust example](plugins-rust.md) demonstrates
both settings. Only an active primary instance may change preferences.

The primary stores each component's data in `.rift-NAME.store` beside the
configuration. Protect that directory and include the store files in
backups. Writes replace a private snapshot atomically. A store holds up to
128 records and 65,535 encoded bytes. Namespace, key and value limits are
64, 128 and 4096 bytes respectively. Values are binary-safe. Increment uses
signed decimal integers and rejects overflow. A corrupt store fails startup
without overwriting its contents.

## Operator commands and HTTP

Set `command-spec.console` to allow a command and its aliases through
`rift admin plugins run COMMAND [args]`. The operator needs the `execute`
grant. The command context has `console = true`, the authenticated actor
in `name`, a zero connection ID and an empty UUID. The canonical command
and arguments are populated. Player permission nodes apply to in-game
invocations. Return `continue`, `message` or `deny` for a console call.

For HTTP, list the `http` hook in the guest registration and set
`components.NAME.http = true` in the configuration. The operator needs
the separate `http` grant. Use `GET` or `POST` on
`/api/plugins/NAME/path`. The guest receives the raw suffix `/path`, query
without the question mark, body, an empty header list and a `context-json`
object with `actor` and `plugin`. Returning `none` gives 404. The
[operator callback limits](lua.md#operator-callbacks) apply to Wasm.
The operator service only forwards plain text and JSON responses.

For the test guest, `rift admin plugins run wave hello` returns `hello`.
Use `rift admin plugins http GET guard /ctx` to see the caller context
and `rift admin plugins http GET guard /events` to see the latest local
player event. Restarting the instance resets its in-memory event record.

## Background jobs

Set `components.NAME.background = true` to launch a separate instance for
work that can finish after the current hook returns. Include
`"background.run"` in the import allowlist when the component uses it.
Rift runs `work-init` with the same configuration JSON during startup,
validation and component restart. A failed initialization rejects startup.

The primary calls `background.run(bytes)` to submit up to 16 KiB of binary
data. A successful submission returns a handle scoped to that component.
The background instance processes jobs in submission order with `work`.
The primary receives the handle and the result through `job-done`,
serialized with other callbacks. Output can be up to 16 KiB, including
an application error. Both instances have the same per-call limits.

The queue accepts up to eight outstanding jobs per component, including
results waiting for `job-done`. Jobs use the shared observer slots, leaving
at least half the request queue for commands, decisions and other calls
with a waiting client. A full queue or a disabled or stopped worker returns
an error to the submitter.

The worker can use the permitted log and metadata functions and check
`background.is-worker()`. It has its own memory. Player, store, bus and
timer operations belong in the primary. A worker cannot submit further
jobs. A trap or missed deadline stops the worker and returns errors for
outstanding work. The primary continues serving callbacks. Use
`plugins restart NAME` to recover both instances.

A Lua reload preserves the worker and its pending jobs. Restarting a
component or stopping Rift cancels work for the retiring instance. No
completion is delivered to its replacement.

The [job fixture](../components/tests/jobs.wasm) illustrates the callback
sequence. For a test deployment, give it `http = true`, `background = true`
and an allowlist containing `background.run`, `background.is-worker` and
`players.message`. The last import tests that worker code cannot send
player messages. POST a short text body to `/api/plugins/jobs/work`.
The response carries the handle. Read `/api/plugins/jobs/id` and
`/api/plugins/jobs/result` for the latest completion.

## Deferred decisions

The primary can call `background.defer()` once during `login`,
`initial-server`, `before-transfer`, `chat`, a player's `command`, or
`kick`. Keep the ticket and return a valid decision such as `continue`.
Rift ignores that return value while the ticket is outstanding. Each
component may hold eight tickets. Timers work with or without a job worker.

Call `background.resolve(ticket, decision)` on the same primary, for
example from `timer` or `job-done`. If submitting a job fails, resolve
immediately from the original hook. The decision must be valid for the
original event. A successful answer consumes the ticket. Duplicate, stale
or expired tickets return `false`. A guest trap, restart or missed
deadline fails the request closed. The one-second deadline includes time
spent in the request queue. The [Go example](plugins-go.md) demonstrates
how to pair job handles with decision tickets.

## Operations and recovery

A successful Lua reload preserves running components and their state.
Changing component definitions or replacing a component file requires
restarting Rift. A trap or missed deadline stops that worker. Other scripts,
connections and workers keep running. Decisions handled by the failed
worker fail closed until recovery. Failed status hooks fall back to the
ordinary status path, and failed completions return no suggestions.

The authenticated `GET /api/plugins` endpoint lists installed plugins and
commands, `console_commands`, `http` extension IDs, Lua timer counts,
callback totals and per-component running state, callback counts and
failures. Component entries also report `background`, `worker_running`,
`jobs`, `jobs_pending` and `job_errors`. The `plugins` operator grant permits
`plugins restart NAME` through the operator command API. Restart recovers a
stopped worker or replaces a running instance using the same file and
configuration. It checks the current file stamp, registered hooks, command
names, aliases, permissions and completions. A restart preserves the private
store and resets guest memory and timers. Rift closes the component's
screens and discards its pending screen actions when the instance stops.
Other owners retain their screens. Reload and restart requests are serialized.

## Test and regenerate the fixtures

Run the tests with the built executables together. Both checked-in
components are ready to use and need no SDK or external WebAssembly runtime.

```sh
python3 tests/script_gyr.py --binary ./rift
python3 tests/script_gyr_components.py --binary ./rift
```

For a quick check on any supported host, pass `--smoke` to the second
command. It starts the worker, checks a status response and login decisions,
runs a command and shuts the proxy down through the operator API.

After changing the [guard](../components/tests/guard.wat) or
[job](../components/tests/jobs.wat) fixture, regenerate both binaries with
`wasm-tools` from the repository root.

```sh
mkdir -p build
for guest in guard jobs
do
    wasm-tools component embed wit "components/tests/$guest.wat" -w core -o "build/$guest-core.wasm"
    wasm-tools component new "build/$guest-core.wasm" | wasm-tools strip -a -o "components/tests/$guest.wasm"
    wasm-tools validate "components/tests/$guest.wasm"
done
```
