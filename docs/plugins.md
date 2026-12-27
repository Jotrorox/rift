# Lua and WebAssembly plugins

Choose how each plugin runs in `rift.lua`.

* A [Lua folder plugin](#lua-folder-plugins) shares the configuration
  interpreter and its modules. The interpreter is part of Rift.
* A WebAssembly component runs in a separate `rift-component` process.
  Install the runner next to `rift` when using WebAssembly.
* A [trusted LuaJIT plugin](plugins-lua.md) runs in its own LuaJIT 2.1
  process. Releases include the `rift-luajit` executable.
  Trusted plugins can perform ordinary OS and file operations.

The two persistent runtimes share the same supervisor, per-plugin store,
operator commands, [recovery policies](#operations-and-recovery) and
[capability settings](#filesystem-environment-and-network).

## Player identity

Player commands and the hooks `login`, `initial-server`, `before-transfer`,
`command`, `suggest`, `join`, `after-transfer`, `disconnect`, `chat` and
`kick` require `authentication.online_mode = true`. Configure forwarding
as in the [online example](../examples/online.lua). A persistent plugin
with an empty hook list also requires online mode. Rift rejects an invalid
registration without retrying it. A rejected reload leaves the previous
plugin running.

Without online mode, register non-player hooks explicitly. Route, status,
HTTP, timers, messages and events remain available. Both `rift check`
and `rift check --strict` warn when persistent plugins are configured
offline. Changing online mode requires a proxy restart, which also
reinitializes every persistent plugin.

For local tests only, set `authentication = {allow_offline_hooks = true}`.
All game listeners must be on loopback. This allows unverified identities
to reach player hooks and commands. The local examples below use this
setting. Changing it on reload replaces persistent plugin processes.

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
    authentication = { allow_offline_hooks = true },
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
    authentication = { allow_offline_hooks = true },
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
| `path` | Relative path to a regular `.wasm` file under the configuration directory, or `plugins/NAME/init.lua` with `trusted = true`. Entry files can be up to 16 MiB |
| `version` | Optional label of up to 64 ASCII letters, digits or `-._+` used in inventory and events |
| `config_json` | A UTF-8 JSON string passed to `init`, up to 16 KiB, default `"{}"` |
| `http` | Expose the guest's registered HTTP hook on `/ext` and `/api/plugins/NAME` to authorized operators. Defaults to `false` |
| `background` | `false` by default. Set `true` for one worker or choose [worker count and queue capacity](#background-jobs) in a table |
| `cluster` | Set `true` or `"aware"` when the plugin supports a separate instance on each peer. The default is `false` |
| `allow` | Optional list of exact `interface.function` import names. Omitting it enables the default set. An empty table permits none |
| `env` | Array of up to 16 environment variable names to pass through the plugin API |
| `network` | Up to 16 exact HTTP method and URL pairs, or `true` for unrestricted host access |
| `filesystem` | Up to 16 live [WASI directory grants](#filesystem-environment-and-network). Empty by default |
| `hot_reload` | With `true`, send settings-only changes to `reload` on a running primary. Incompatible with `background` |
| `restart` | `"never"` (default), `"on-failure"` or `"always"` |
| `restart_ms`, `restart_max_ms`, `restart_reset_ms` | Initial delay, maximum delay and stable run duration before resetting the delay. Defaults are 1000, 60000 and 60000 ms. Each accepts 1–600000 ms |
| `timeout_ms` | Default runtime exchange limit of 1000 ms, configurable from 1 through 30000 ms |
| `deadlines` | Table of individual deadlines in milliseconds, described below |
| `on_failure`, `on_timeout` | `"deny"` by default. Choose `"continue"` to pass a failed or timed out decision to the remaining handlers |
| `trusted`, `ffi`, `native_modules`, `jit`, `memory_limit_mb` | [LuaJIT-specific settings](plugins-lua.md#trust-and-capabilities) |

A component name uses 1 to 32 lowercase ASCII letters, digits, underscores
or hyphens and starts with a letter or digit. Install up to 32 persistent plugins
and up to 64 plugins total, including Lua folder plugins. Lua and Wasm command names and
aliases must be unique. Unsupported imports, missing exports and unknown
or duplicate allowlist entries fail validation. Prefer an explicit allowlist
when installing third-party code.

The default set excludes permission edits (`permissions.set`,
`permissions.add-group`, `permissions.remove-group`, `permissions.set-meta`),
all `servers` calls, `bus.request` and `bus.stream-publish`. To enable any of
them, list every import the component uses, including its ordinary imports.
The two directory imports also require explicit grants. Grant only the
capabilities the installed plugin needs.

When clustering is enabled, Rift warns about each persistent plugin
that has no cluster awareness declaration. The inventory includes
`cluster_warning`. Declaring awareness clears the warning. It does
not change placement. Use leader timers or leases when only one peer
should perform an action.

## Filesystem, environment and network

Run `rift check` to review each persistent plugin's runtime and grants.
The report omits local paths, route URLs and environment values.
The default Wasm environment is empty and has no filesystem preopens.
To expose files, create a regular `plugins/NAME` directory under the
configuration directory. Put settings in its `config` subdirectory.
Rift creates `data` on demand. A component using just the directory
imports and logging can declare the following entry in `components`.

```lua
files = {
    path = "plugins/files/plugin.wasm",
    allow = {"meta.data-dir", "meta.config-dir", "log.log"},
    env = {"RIFT_FIXTURE_LABEL"},
    network = {"GET https://example.org/rules.json"},
}
```

* `meta.config-dir` grants a read-only WASI snapshot at `/config`.
* `meta.data-dir` grants `/data`. The primary publishes file changes on
  activation and after successful requests. A background process has a
  read-only snapshot. `rift check` validates the initializer's output
  paths and sizes without publishing its writes.
* Each snapshot holds up to 256 entries and 4 MiB total, with a 1 MiB
  per-file limit. Names must be portable UTF-8. Symbolic links and special
  files are rejected. Keep data local to the plugin. Avoid editing a file
  while it is running. Rift checks the full set of changed files before
  publishing, then checks each destination again before modifying it.
  A conflict stops the worker. Each file replacement is atomic. An I/O
  error during publication can leave earlier files in the batch updated.
* `env` names may use up to 63 ASCII letters, digits or underscores. Rift
  sends selected values over the private pipe after starting the runtime.
  The combined settings, imports, routes and environment must fit the
  65,535-byte startup frame. Avoid granting access to administrative tokens.
* `network` authorizes exact outbound requests from WASI HTTP and
  `rift.http.request` in LuaJIT. Include the method, path and any query.
  Use HTTPS, or HTTP to loopback for local services. Rift checks the
  method and URL for every request. It does not follow redirects.
  Requests and responses allow up to 32 KiB of body data and 32 headers.
  Host, connection and framing headers are controlled by Rift. Only an
  active instance can send a request. The caller's deadline still applies.

### Live host access

A Wasm component can opt into live WASI preopens. For example,
`filesystem = {"data", "/srv/rift/uploads"}` makes both directories
available to the primary and every worker. Choose each grant carefully.

| Grant | WASI path | Access |
| --- | --- | --- |
| `"data"` | `/data` | Read and write the plugin's own data directory directly, replacing its snapshot |
| `"host"` | `/host` | Read the entire Rift configuration directory, including any secrets and other plugins' files |
| An existing absolute directory | The supplied path | Read and write this directory and its descendants. It must stay outside the plugin installation and cannot contain the configuration root |

Live preopens reflect concurrent changes. They permit reads during
initialization and writes only after activation. Writes are immediately
visible and cannot be rolled back if a later call fails. Avoid sharing a
writable directory with untrusted processes. Rift rejects parent traversal
and symbolic links under a preopen.

`network = true` allows arbitrary HTTP and HTTPS destinations through
the request API. For Wasm it also enables real WASI DNS, TCP and UDP
sockets, including listening for incoming connections. This exposes
private services reachable from the proxy. Use exact routes when a
plugin needs only a few HTTP operations. The default WASI socket
environment stays isolated from the host network.

Files and environment variables stay local to each peer. Use the private
store for small values that need replication.

## Component lifecycle and services

Each component has one persistent primary process and can opt into a
pool of background processes. Each runs `rift-component` with a cleared
environment and private pipes. The runner serializes calls to each
instance. A Wasm invocation has at most five million instructions and 128
host callbacks. Its default execution budget is 500 ms. The proxy allows
five seconds for initialization and one second per subsequent exchange
by default. A deployment with distributed configuration or durable cluster
storage allows at least 5.5 seconds by default for replicated operations.

Each persistent plugin can queue 1024 calls in addition to its active
callback and deferred decisions. A full queue drops observers and applies
`on_timeout` immediately to player decisions. Other plugins continue
accepting work. Each plugin reserves additional space for menu close
notifications from up to 256 open screens. Player calls wait up to one
second by default. Status and completion queries have a 250 ms deadline.
A call's deadline includes the time spent waiting in its queue. Set
`deadlines = {login = 1500, command = 500, work = 3000}` to override
individual limits. The keys `route`, `login`, `initial_server`,
`before_transfer`, `chat`, `command`, `kick`, `status`, `suggest`, `reload`
and `shutdown` accept 1–10000 ms. The keys `http` and `init` accept
1–60000 ms. The `work` deadline accepts 1–300000 ms and defaults to
30000 ms. The proxy checks player, server and UI arguments before acting
on them.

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
| Lifecycle | `init`, `reload`, `shutdown` |

Join, after-transfer and disconnect callbacks receive a snapshot of the
session in their plugin's queue. The player's session can continue or
close while a plugin handles the notification.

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

The `event` export receives local producer notifications. Filter on the
`subject` field before parsing `payload-json`. For example,
`rift.events.players` carries a player's join, switch and leave events,
and `rift.events.plugins` carries plugin lifecycle changes. These callbacks
need no subscription. Broker publications, remote deliveries and replay
cannot inject local events. Use `message` for subscribed data. The queue
holds 128 notices of up to 20 KiB of payload each. A slow observer may
miss notices. The operator inventory reports `event_drops`. Rift discards
pending events for retired observers.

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
| `meta` | `name`, `version`, `api`, `clock`, `time`, `data-dir`, `config-dir` |
| `log` | `log` |
| `background` | `run`, `is-worker`, `defer`, `resolve` |

`meta.version()` returns the Rift release. `meta.api()` identifies the WIT
contract. See [text conversion](text.md) for MiniMessage output.

Only an active primary can edit permissions or manage servers. Permission
changes use the [configured permission store](permissions.md) and identify
the component in the audit log. Any serving proxy can submit a replicated
edit. The component receives a successful result after local application.
Check the change log before retrying a request with an uncertain outcome.
The JSON `servers.control` interface accepts specific
[operations and arguments](plugins-c.md#managed-servers). A write through
`control` also requires the corresponding direct action grant.

`bus.request` waits for the first binary reply from a separate responder.
Give it a positive timeout in milliseconds. Rift caps the wait at 400 ms
and reserves time for the rest of the callback. A component cannot wait
on its own subscription. The [network API](messaging-subjects.md#network-api)
is the only built-in service available through this import. For both
`bus.request` and `bus.publish`, a restricted import list must also grant
`players.get` for `rift.network.player`, `players.list` for
`rift.network.players` or `players.transfer` for `rift.network.connect`.

An active component with `bus.publish` can report
[server state](messaging-subjects.md#server-state) for any registered
local backend. Include the backend name in the JSON `server` field. This
can change the game's own drain flag. The default imports include
`bus.publish`, so use an explicit allowlist that omits it if the plugin
should have no such authority.

`bus.stream-publish` requires exactly one matching [stream](messaging.md#retained-streams).
It returns the committed sequence. Check the stream before retrying a
timeout as a write may already have committed.

Call `bus.subscribe` from `init` or from a running plugin that registered
the `message` hook. Components share 32 subscription slots.
Each component can register 64 timers with a minimum repeating interval
of 10 ms. The private pipe limits each encoded request or response to
65,535 bytes. Filter large player lists by server. The directory supplies
joined identities and connection details, including the `visible-to` node
for hidden players. Check that node before sharing a name with another
player. `players.get` and `players.list` include authenticated profile
properties with their optional signatures. Offline profiles have none.

The directory includes online players on connected peers. The session
owner renders messages, titles, bars, tab headers, menus and dialogs in
the client's protocol. Menu and dialog events return to the component
that opened the screen, even if the session owner has no copy of that
component. Restarting a component retires the screens it opened.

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

The proxy mediates private store calls from primary and background
processes. In a single deployment it writes `.rift-NAME.store` beside the
configuration. Protect these files and include them in backups. A
[persistent cluster](shared-data.md) shares up to 128 named stores across
peers. Initialization stages writes and checks the original state before
activation. A private store holds up to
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
`components.NAME.http = true` in the configuration. Two routes can call
that hook. Both pass the method, path, raw query without `?`, UTF-8 body
and a `context-json` object with the operator's `actor` name and the
installed `plugin` ID.

| Route | Grant | Path and headers | Request and response limits |
| --- | --- | --- | --- |
| `/api/plugins/NAME/path` on admin or web | `http` | Suffix `/path`, empty header list | GET or POST, 32 KiB each, plain text or JSON response |
| `/ext` and `/ext/...` on web | `extensions` | Full path, filtered lowercase header pairs | Any method, 256 KiB each, UTF-8 response with a valid MIME type |

Only [web extensions](http.md#web-extensions) receive an `operator` object
and network status in `context-json`. Check for that object when deciding
which routes to serve. A named request can have a suffix starting with
`/ext`. Return `none` for unrecognized paths. This gives a 404 for a named
request and passes a web extension request to the next registered plugin.
Rift tries the configuration's `on_http` first, then enabled plugins in list
order. Returning a response, even a 404, stops the chain.

For the test guest, `rift admin plugins run wave hello` returns `hello`.
Use `rift admin plugins http GET guard /ctx` to see the caller context
and `rift admin plugins http GET guard /events` to see the latest local
player event. Restarting the instance resets its in-memory event record.
With a web listener, `GET /ext/wasm/context` shows the additional web
context when earlier handlers decline.

## Background jobs

Set `components.NAME.background = true` to launch a separate instance for
work that can finish after the current hook returns. Include
`"background.run"` in the import allowlist when the component uses it.
Rift runs `work-init` with the same configuration JSON during startup,
validation and component restart. A failed initialization rejects startup.

Set `background = {workers = 4, capacity = 128}` to run a pool. Choose
1–16 processes and 1–1024 waiting jobs. The defaults are one process
and 1024 waiting jobs. Each worker may run one additional job. Completed
results wait separately for the primary to process them. A backlog of
1024 results pauses workers until the primary catches up. A full
queue, a disabled pool or a pool with no running workers returns an
error to the submitter. Each outstanding payload consumes memory, so
choose a lower capacity for large jobs.

The primary calls `background.run(bytes)` with up to 4 MiB of binary
data. A successful submission returns a handle scoped to that component.
Workers pick up queued jobs in submission order and call `work`. Jobs
can finish out of order when several workers run. The primary receives
the handle and the result through `job-done`, serialized with other
callbacks. Output can be up to 4 MiB, including an application error.

Workers have separate memory. A worker can check `background.is-worker()`
and use permitted logging, metadata, text conversion and permission
queries. Active jobs can use the owner's private store and authorized
network and bus requests. Player actions, permission edits, subscriptions,
timers and further job submissions belong to the primary.

A trap or missed deadline stops the affected worker and reports an error
for its current job. Other workers continue. Accepted jobs keep their
place in the queue while a worker is restarting. If every worker stops
and no retries remain, the primary receives errors for the queued jobs
and continues serving other callbacks. With `restart = "never"`,
use `plugins restart NAME` to restart the primary and pool. An unchanged
plugin keeps its workers and pending jobs on reload. A replacement discards
pending work and cannot receive old completions.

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
component may hold up to 4096 tickets. Timers work with or without a job
worker. A timeout, restart, replacement or shutdown invalidates the ticket.
Reloads that keep the same plugin instance preserve its pending decisions.

Call `background.resolve(ticket, decision)` on the same primary, for
example from `timer` or `job-done`. If submitting a job fails, resolve
immediately from the original hook. The decision must be valid for the
original event. A successful answer consumes the ticket. Duplicate, stale
or expired tickets return `false`. A guest trap, restart or missed
deadline fails the request closed by default. The hook deadline includes
time spent in the request queue. The [Go example](plugins-go.md) demonstrates
how to pair job handles with decision tickets.

## Operations and recovery

Reload `rift.lua` to add or remove a persistent plugin or replace its
executable. On reload, Rift reserves changed HTTP and metrics listeners
before starting replacement plugins. A busy port leaves the old plugins
and their stores untouched. The proxy validates registrations and aliases
before switching dispatch. Existing players can use the new commands. A
failed candidate leaves the previous registrations available. Unchanged
instances keep their state, subscriptions, timers and pending jobs.

A settings change normally starts a fresh process. With `hot_reload = true`
only a change to `config_json` calls the current instance's `reload` hook.
Validate settings before mutating live state. Rift can reject a reload but
cannot undo an external effect performed by trusted code. An executable
change, a changed import grant or changed worker options starts a new
process. Rift fingerprints files by content. For a plugin directory it
includes required modules and configuration files, excluding `data/`,
`messages.toml` and dot files. Request a configuration reload after
changing files that the configuration watcher does not track.

A trap, missed worker deadline or unexpected child exit affects only that
plugin. Failure handling applies to its registered decisions. Status
requests fall back to the ordinary response and completions return no
suggestions. Set `restart` to control automatic recovery.

| Policy | Runtime failure | Restart initialization fails |
| --- | --- | --- |
| `never` | Wait for an operator | Wait for an operator |
| `on-failure` | Restart automatically | Stop retrying |
| `always` | Restart automatically | Retry with backoff |

A new or replacement worker must initialize successfully before it can
join the live set. Invalid registrations and changed executables require a
configuration reload. Automatic retry starts after `restart_ms`, doubles to
`restart_max_ms`, and resets after a run of `restart_reset_ms`. Manual
restart bypasses the delay. The supervisor checks file fingerprints and
the existing hooks, aliases, permissions and completions on restart. It
preserves the private store, resets guest memory and timers, closes that
plugin's screens and drops its pending screen actions. The operator service
serializes restarts with configuration changes.

```sh
rift admin plugins
rift admin plugins status guard
rift admin plugins logs guard
rift admin plugins restart guard
```

The authenticated `GET /api/plugins` endpoint lists registrations, timers
and worker status. Use `POST /api/command` with `plugins status NAME` to see
hooks, commands and grants, `plugins logs NAME` for the latest 200 diagnostic
lines and `plugins restart NAME` to restart a process. Log lines include
Wasm stdout and stderr plus explicit plugin logs. Rift keeps up to 300
encoded bytes per line in memory. Treat log access as sensitive.
The lifecycle feed `rift.events.plugins` reports `started`, `reloaded`,
`restart_requested`, `restarting`, `failed` and `stopped`. Each message
carries `plugin`, `version` and `restarts`. A request includes the actor and
a failure includes the reason.

The Prometheus endpoint reports `rift_plugin_up` and
`rift_plugin_restarts_total` by plugin. Inspect `rift_plugin_calls_total`
by plugin, hook and outcome. Waited calls report `ok`, `error` or
`timeout`. Observer admission reports `queued` or `dropped`. The
`rift_plugin_call_seconds` histogram includes queue and deferred decision
time for waited calls and measures `work` and `job-done` separately.

## Test and regenerate the fixtures

Run the tests with the built executables together. All checked-in
components are ready to use and need no SDK or external WebAssembly runtime.

```sh
python3 tests/script_gyr.py --binary ./rift
python3 tests/script_gyr_components.py --binary ./rift
python3 tests/plugins_persistent.py --binary ./rift
```

For a quick check on any supported host, pass `--smoke` to the second
command. It starts the worker, checks a status response and login decisions,
runs a command and shuts the proxy down through the operator API.

After changing the [guard](../components/tests/guard.wat),
[job](../components/tests/jobs.wat) or [host](../components/tests/host.wat)
fixture, regenerate the binaries with
`wasm-tools` from the repository root.

```sh
mkdir -p build/jobs-wit
cp -R wit/. build/jobs-wit/
cp components/tests/http.wit build/jobs-wit/deps/
cat >> build/jobs-wit/rift-plugin.wit <<'WIT'
world networked {
  include core;
  import wasi:http/types@0.2.12;
  import wasi:http/outgoing-handler@0.2.12;
}
WIT
wasm-tools component embed wit components/tests/guard.wat -w core -o build/guard-core.wasm
wasm-tools component embed build/jobs-wit components/tests/jobs.wat -w networked -o build/jobs-core.wasm
wasm-tools component embed wit components/tests/host.wat -w plugin -o build/host-core.wasm
for guest in guard jobs host
do
    wasm-tools component new "build/$guest-core.wasm" | wasm-tools strip -a -o "components/tests/$guest.wasm"
    wasm-tools validate "components/tests/$guest.wasm"
done
```
