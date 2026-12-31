# Persistent LuaJIT plugins

A persistent Lua plugin runs in a dedicated LuaJIT 2.1 process. It keeps
its globals and timers across unrelated configuration reloads. Each
background worker has its own process. For scripts that share
the configuration interpreter, see [Lua folder plugins](plugins.md#lua-folder-plugins).

## Install a plugin

Keep the bundled `rift-luajit` next to `rift`. When building from source,
`make build` includes the interpreter and `make luajit` builds it alone.
The build verifies a pinned LuaJIT source archive. Set `RIFT_LUAJIT_ARCHIVE`
to a cached copy for an offline build. Set `RIFT_LUAJIT` at runtime to
override the executable. If the bundled interpreter is missing, Rift
looks for `luajit` on the executable search path.

Write this file as `plugins/visits/init.lua` under the configuration directory.

```lua
local name, settings = ...
local store = require("rift.store")

rift.command("visits", {
    aliases = {"hello"},
    run = function(player)
        local n = store.increment("visits", player.uuid, 1)
        return settings.greeting .. " " .. player.name .. " #" .. n
    end,
})

rift.on("reload", function(next_settings)
    if type(next_settings.greeting) ~= "string" then
        return "greeting must be a string"
    end
    settings = next_settings
end)

rift.on("shutdown", function(reason)
    print(name, reason)
end)
```

Add the following entry to the `components` table returned by `rift.lua`.
Only that table selects which persistent processes Rift starts. Player
commands require [online mode](plugins.md#player-identity). On a local
test proxy with only loopback listeners, the example can use
`authentication = {allow_offline_hooks = true}`.

```lua
visits = {
    path = "plugins/visits/init.lua",
    version = "1.0",
    trusted = true,
    allow = {"store.increment", "log.log"},
    config_json = '{"greeting":"Welcome"}',
    hot_reload = true,
    restart = "on-failure",
    deadlines = {command = 500},
}
```

Run `rift check rift.lua`, start Rift and use `/visits` or `/hello` as a
player. Change the greeting and reload the configuration. The hook
receives the new settings before the configuration is accepted. A
returned error string, `false` or an exception rejects the edit. Validate
the new value before updating the state your callbacks use.

The two arguments to `init.lua` are the plugin name and the decoded
`config_json` value. Modules can live under the plugin directory or its
`lua/` subdirectory. For example, `require("visitor.rules")` can load
`lua/visitor/rules.lua` or `lua/visitor/rules/init.lua`. A changed module
causes a replacement when you reload `rift.lua`.

## Trust and capabilities

**Install only code you trust to run as the Rift service account.** This
includes modules loaded by the plugin. The supervisor separates process
state and enforces deadlines. Ordinary LuaJIT `io`, `os` and native code can
access resources available to the OS account. The grants below control
the exposed APIs. They do not form an OS sandbox. Configuration checks
and candidate initialization execute plugin code too.

| Setting | Default | Effect |
| --- | --- | --- |
| `trusted` | `false` | Must be `true` for a local `plugins/NAME/init.lua` entry. Symbolic links in the installed code tree are rejected |
| `jit` | `true` | Set to `false` to run the interpreter without compiling traces |
| `ffi` | `false` | Enables `require("ffi")` |
| `native_modules` | `false` | Enables the C loaders, `package.loadlib` and the native search path, including the plugin's own directory and `lua/` |
| `memory_limit_mb` | 256 | Lua heap threshold between callbacks and at interpreted instruction checks, from 1 to 65536 MiB. Set 0 to disable the check. Native allocations and compiled loops may exceed it |
| `env` | `{}` | Names available through `os.getenv`. The process starts with a cleared environment |
| `network` | `{}` | Exact routes for `rift.http.request` or `true` for arbitrary destinations |
| `allow` | Ordinary host operations | When supplied, list all permitted host operations. Use hyphens in grants, for example `players.action-bar` for `rift.players.action_bar` |

The [shared settings](plugins.md#filesystem-environment-and-network)
describe directory, environment and network grants. Given
`"meta.data-dir"` and `"meta.config-dir"`, the fields `rift.meta.data_dir`
and `rift.meta.config_dir` contain the plugin's actual local OS paths.
Use `rift.store` for data shared with its worker or cluster peers.

## Register callbacks

Use `rift.on(name, fn)` during initialization. The ordinary names are
`route`, `login`, `initial_server`, `join`, `disconnect`, `before_transfer`,
`after_transfer`, `chat`, `kick`, `message`, `menu`, `dialog`, `timer`, `status`,
`http` and `event`. Register a command with `rift.command(name, fn)` or a
table with `run`, optional `aliases`, `permission`, `console` and `suggest`.
A suggestion can name a built-in completion source, list fixed words or
be a function returning words or entries with `text` and `tooltip`.
Return up to 1,024 entries. Rift sends the first 100 distinct prefix
matches. See [completion and tooltip limits](lua.md#player-commands).

Player callbacks receive a table with the available identity, connection,
protocol, host, listener, server, target and language fields. Command
callbacks also receive `command`, `args` and `console`. An authorized
console call carries the operator's `actor` name. A player command
returning text sends that text to the player. A login callback can
return `{deny = "Server full"}`. Return `nil` to let a decision continue.

An `event` callback receives local notifications with `subject`,
`payload_json` and decoded `payload`. Filter on the subject first.

Register `rift.on("http", fn)` and enable `components.NAME.http = true` to
serve [operator requests](plugins.md#operator-commands-and-http). The
callback receives `actor`, `plugin`, `method`, `path`, `query` and `body`.
Named requests require the `http` grant. Web requests under `/ext` require
`extensions`, carry the full path and include filtered lowercase `headers`
and a `context` with the operator and network status. Check the context to
distinguish a web request from a similarly named API suffix.

```lua
rift.on("http", function(req)
    if not (req.context and req.context.operator) or req.path ~= "/ext/welcome" then
        return nil
    end
    if req.method ~= "GET" then return {status = 405, body = "Use GET."} end
    return {json = {operator = req.actor, players = req.context.players}}
end)
```

Return a string, a response table or a table containing `json`. Returning
`nil` passes a web request to the next plugin and gives a 404 for a named
request. Return an explicit response to stop dispatch.

## Host API

The global `rift` table is also available through `require("rift")`.
Use `require("rift.players")` and the corresponding submodule names for
individual services. See the [host operations](plugins.md#component-lifecycle-and-services)
for grants and size limits. A failed operation raises a Lua error.
Use `pcall` or `rift.try(fn, ...)` to handle it locally.

Player lookups, lists, actions and broadcasts include connected cluster
peers. A player record includes its `peer` when clustered. Pass
`player.connection_id` as a number to select that exact session.
`rift.players.broadcast(text, server)` accepts an optional backend or
service group. Use `players.visible(viewer, subject)` before displaying
another player's name. Pass `nil` for the viewer to check public visibility.

| Service | Calls and values |
| --- | --- |
| `players` | `get`, `list`, `names`, `count`, `visible`, `lookup`, `search`, `set_language`, `message`, `action_bar`, `title`, `tab_list`, `boss_bar`, `broadcast`, `transfer`, `kick`, `dialog`, `clear_dialog`, `menu`, `update_menu`, `close_menu` |
| `permissions` | `has`, `check`, `meta`, `in_group`, `groups`, `list_groups`, `set`, `set_meta`, `add_group`, `remove_group`. Edits require explicit grants. `check(player, node, contexts)` returns true, false or nil |
| `store` | `get(ns, key)`, `set(ns, key, bytes)`, `delete(ns, key)`, `increment(ns, key, delta)`, `list(ns, prefix)`. Increment defaults to 1. List returns entries with `key` and `value` |
| `bus` | `publish`, `request`, `stream_publish`, `subscribe`, `unsubscribe`. `rift.subscribe(subject, fn)` receives a message with `subject`, `payload`, `reply` and `handle`. Pass a queue name before the callback for queue delivery |
| `servers` | `create`, `remove`, `start`, `stop`, `download` and `control`, subject to [server grants](plugins.md#server-controls) |
| `text` | `render`, `plain`, `to_legacy`, `to_mini`, `mini`, `legacy`, `escape` and `message` |
| `timers` | `after(ms, fn)`, `every(ms, fn)`, `cancel(handle)`. Up to 1024 timers per primary. `rift.every(name, ms, {scope = "cluster"}, fn)` runs a named job on the leader. Use `scope = "peer"` on each peer |
| `meta` | `name`, `version` (Rift), `plugin_version`, `api`, `data_dir`, `config_dir`, `clock()` and `time()` |
| `cluster` | `is_leader()`, `peer()`, `lease(name, ttl_ms)`, `renew(name, token, ttl_ms)`, `release(name, token)`. Leases belong to the plugin name. Keep the token and check the result of renewal |
| `json` | `encode(value)`, `decode(text)`, `array()` for an empty JSON array and `null` for JSON null |
| `http` | `request(url, {method = "GET", headers = {}, body = ""})` returns `status`, `headers` and `body` for a granted outbound route |

`rift.servers.control("status")` returns the decoded inventory.
To list nodes, use `rift.servers.control("nodes")` with `servers.control`.
Console and HTTP operators also need the `servers` permission to list nodes.
Grant `servers.control` and `servers.drain` to use
`rift.servers.control("drain", {backend = "arena", enabled = true})`.
It returns `true` on acceptance. Direct lifecycle calls such as
`rift.servers.create("arena")` return a text receipt. Use `pcall` to
handle a refusal. `rift.enabled` indicates that the broker is present.
The plugin still needs grants for each bus operation.

`rift.request(subject, payload, timeout_ms)` accepts 1 through 60000 ms
and defaults to 5000 ms. The remaining callback or job deadline may
shorten the wait. Use a separate responder for requests from the primary.
Each plugin can hold 256 subscriptions. Call `rift.unsubscribe(handle)`
to release a slot. Use `pcall` to handle a timeout or a full subscription
or timer table.

Use `rift.log("warn", "text")` or `print(...)` for diagnostics. View
`rift admin plugins logs NAME` and `rift admin plugins status NAME` to
inspect a running plugin. A handler exception fails its current call and
is recorded in the log. A worker that exceeds its deadline is stopped.
See [operations and recovery](plugins.md#operations-and-recovery).

## Background jobs

Set `background = true`. With `hot_reload = true`, the primary receives
the new settings. Running workers keep their startup settings until they
restart. Pass changing values with each job if necessary. Define a worker in
`plugins/NAME/worker.lua`. When this file is absent, Rift loads
`init.lua` in the worker too. Branch on `rift.background.is_worker()` in
that case. Use `background = {workers = 4, capacity = 64, entry = "jobs/upper.lua"}`
to use a particular file relative to the plugin directory. Each worker
loads its own copy. Results may arrive out of order. Use the job callback
in the primary to resolve a pending player decision.

```lua
-- init.lua
rift.command("upper", function(player)
    local ticket = rift.background.defer()
    local handle = rift.try(rift.background.run, player.args, function(value, err)
        rift.background.resolve(ticket, err and "Job failed" or value)
    end)
    if not handle then
        rift.background.resolve(ticket, "Job queue full")
    end
end)
```

```lua
-- worker.lua
rift.on("work", function(input)
    return string.upper(input)
end)
```

A worker receives the name and settings independently. Only the input
and result strings cross between Lua states. The [job limits](plugins.md#background-jobs)
apply to both runtimes. If `run` is called without a callback, register
`rift.on("job_done", function(handle, result, err) ... end)` in the primary.
