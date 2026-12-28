# Lua configuration and callbacks

Rift reads a UTF-8 Lua file with the interpreter included in Gyr. No system
Lua installation is required. Start with a local backend on port 25566.

```sh
rift init
rift check rift.lua
rift --config rift.lua --watch
```

The starter listens on loopback and accepts offline identities. Before opening
a public listener, configure online authentication and keep backend ports
private. Use the same configuration directory for development and validation
so imports, data files and plugin paths resolve consistently.

## Routing

A configuration can return a table, fill in `rift.config`, or call
`rift.setup(table)`. Setup copies top-level fields. The returned table is
applied last. Assign individual fields of `rift.config` to extend an existing
section without replacing it.

This loopback example lets unverified players run `/here`. For a public
listener, replace `allow_offline_hooks` with [online authentication and
forwarding](authentication.md).

```lua
local rift = require("rift")

rift.config.listeners.public = "127.0.0.1:25565"
rift.config.backends.lobby = "127.0.0.1:25566"
rift.config.backends.games = { address = "127.0.0.1:25567", version = 772 }

return {
    authentication = { allow_offline_hooks = true },
    routes = {
        public = {
            ["*"] = "lobby",
            ["*.games.example"] = "games",
            ["staff.games.example"] = "lobby",
        },
    },
    commands = {
        here = function(p)
            return "Playing on " .. p.server
        end,
    },
}
```

A listener can also map directly to one backend, as in
`routes = { public = "lobby" }`. Names are case-sensitive and use 1 to 32 ASCII
letters, digits, underscores, dots or hyphens, beginning with a letter or
digit. Addresses need an explicit port. Use brackets around IPv6 addresses.
Port zero lets the operating system choose a listening port. Backends need
a nonzero port.

Host matching ignores ASCII case, a final dot and handshake data after the
first NUL. Exact names take priority, then the longest matching `*.suffix`,
then `*`. A wildcard requires a label before the suffix. A listener without
a matching route rejects the connection unless a callback picks a backend.
A decision in `on_route` overrides the configured match. A later
`on_handshake` decision takes precedence over either source.

On login, `default_server` is the proposed backend or `nil` for an
unmatched hostname. A login or initial-server hook can select a destination
even without a match. If neither does, Rift rejects an unmatched login.
An explicit hook destination must pass the usual access, availability and
capacity checks. Rift never substitutes another destination for it.

On a listener with a direct route such as `public = "lobby"`, use
`network = { initial = { "lobby", "overflow" } }` to try an ordered list
of initial servers. The list is complete. A hostname table, including
one with only a `*` entry, or a routing hook that selects a backend takes
precedence over that list. Ordinary routes can use [fallbacks](operations.md#recover-from-a-backend-failure).

Rift validates references, duplicate addresses, host patterns, handler types
and unknown configuration keys before activating a configuration. The limits
are 256 listeners, 1,024 backend slots including managed targets and 4,096 explicit
host patterns. A listener's default route uses no pattern slot.

## Hooks

Use `on_login = function(p) ... end` in the configuration, or register
`rift.on("login", callback)` from a module. A `plugins` table can group named
callbacks such as `plugins = { login = fn, commands = { ping = reply } }`.
Top-level callbacks run first, then callbacks from that table, then
registrations in call order. Returning nothing or `nil` continues the chain.
Player hooks and commands require [authenticated identities](authentication.md).
For [local testing](authentication.md#offline-mode-and-testing) with the
starter configuration, add `authentication = { allow_offline_hooks = true },`
to the returned table.

The first decision ends it. Each event accepts up to 32 callbacks.

| Event | When it runs | Callback result |
| --- | --- | --- |
| `route` | After connection admission, before reading the Minecraft handshake | A backend name, `{backend = name}` or `{deny = text}` |
| `handshake` | After parsing the hostname, protocol and intent | A backend name, `{backend = name}` or `{deny = text}` |
| `status` | Before answering a server-list ping | A table of fields to replace for this ping, or `nil` for the next handler |
| `login` | After the player identity is known | Text or `{deny = text}` to refuse, or `{server = name}` to choose a backend |
| `initial_server` | After login callbacks return no decision | A backend name, `{server = name}` or `{deny = text}` |
| `join` | Once, after the first usable Join Game reaches the player | No result |
| `transfer` | Before switching to a candidate backend | Denial text or `{server = name}` to redirect |
| `switch` | When an admitted transfer succeeds or fails | No result |
| `kick` | A backend kicks a player in play | Denial text or `{server = name}` |
| `leave` | An identified session closes, including a login that never joined | No result |
| `chat` | Before forwarding a chat message | Text or `{deny = text}` to drop the message and tell the player |
| `command` | For commands without a built-in or registered handler | `true` to consume, text to reply, `{server = name}` to transfer, or `nil` to pass through |
| `message` | A subscribed bus message arrives | No result |
| `event` | A local player joins, switches backend or leaves | No result |
| `menu`, `dialog` | A player interacts with a Lua screen | No result |

`before_transfer`, `after_transfer` and `disconnect` are also accepted as
event names for `transfer`, `switch` and `leave`. Prefix the event name with
`on_` when setting it directly on the configuration.

A route context provides `listener`, `peer_ip`, `peer_port`, `peer_addr`,
`local_ip`, `local_port`, `local_addr` and the listener's `default_backend`.
A trusted PROXY header supplies the client endpoint. A route denial closes
the connection immediately. For routing by name, use the `handshake`
event. It adds `host`, `hostname`, `protocol` and the matching default backend.
The normalized `hostname` excludes the trailing dot and extra handshake data.

Login adds `name`, a dashed `uuid`, `authenticated`, `connection_id` and
`default_server`. Joined players have `server`, `language`, `since` and
`connection_id`. Both transfer hooks report the source as `server`, the
destination as `target` and a `reason` of `command`, `admin`, `extension`,
`queue`, `bungeecord`, `kick` or `recovery`. For a service group, the
before hook sees the selected game. A redirect can change the final
destination. A request to stay on the same game skips both hooks.
Once a seat is reserved, the
attempt produces one `after_transfer` with `previous_server` and a boolean
`success`. A refused login or failed world handover reports `false`.
A denial before reservation produces no after event. During recovery
Rift skips a denied target and tries the next eligible hub. A kick carries
the backend's `reason`.
Chat and command callbacks have `text` and `kind`. A command also has
`command` and the trimmed argument string `args`.

```lua
rift.on("login", function(p)
    if p.hostname == "members.example" and not p.has_permission("members.join") then
        return { deny = "This server is for members." }
    end
end)

rift.on("switch", function(p)
    if p.success then
        rift.message(p.uuid, "Moved from " .. p.server .. " to " .. p.target)
    end
end)
```

`p.has_permission(node)` checks the current player during that callback.
For stored references or delayed work, use the explicit permissions API with
a name or UUID. Treat player text and screen input as untrusted. Use
`rift.plain(text)` to display a literal string that might otherwise begin
with a formatting prefix.

Screen callbacks receive a snapshot of the player who interacted with the
screen, including `connection_id`, `server`, `hostname` and `language`. If
you defer an action, compare the ID with the current player before acting.
See [menus](menus.md) and [dialogs](dialogs.md) for action and payload fields.

The `event` observer receives `subject = "rift.events.players"` and
`payload_json` containing the fields `event`, `name`, `uuid` and `server`.
The event name is `join`, `switch` or `leave`. Only the local session owner
produces these notifications. Publishing a message with the same subject
cannot trigger the observer. Use the specific session hooks for a richer
player context.

## Server-list responses

Use `status` for a response that depends on the individual ping. For a
fixed MOTD or different responses by hostname,
[server-list settings](server-list.md) avoid a callback.

```lua
rift.on("status", function(p)
    if p.hostname == "members.example" and not p.maintenance then
        return {
            motd = { mini = "<green>Welcome back!" },
            sample = { tostring(p.online) .. " members online" },
        }
    end
end)
```

The callback receives `listener`, raw `host`, normalized `hostname`,
`peer_ip`, `protocol`, routed `backend` when present, `maintenance`, the
public `online` count and `max_players`. The online count excludes hidden
players. A supplied `online` value is displayed as given.

Return any combination of `motd`, `version`, `protocol`, `online`,
`max_players`, `sample` and `favicon`. Text fields accept plain or styled
text. An empty sample list clears inherited sample lines. A favicon must
be a PNG data URL for a 64 by 64 image up to 16 KiB. Encoded text limits
are 4096 bytes for the MOTD and 512 bytes for the version and each of up
to 32 sample lines. Counts are integers in 0 to 2147483647. Protocol also
accepts -1. The final JSON response can contain at most 32767 bytes.

The first nonempty table selects a local reply. Missing fields inherit
the selected server-list settings or Rift defaults. A `nil` response
passes the ping to later Lua and component handlers. Invalid replies
are discarded. With no override, Rift follows its ordinary server-list
policy. Dynamic replies bypass the status cache.

## Player commands

Command names use the same length and character limits as backend names.
Rift matches commands without regard to ASCII case. Built-in names
`server` and `hub` are reserved for the proxy and backend.
Use [`network.commands`](network-protocol.md#proxy-commands) to choose which
ones Rift handles. A registered `lobby`, `queue`, `perms` or `rp` command
overrides the corresponding built-in. Lua and Wasm
share a total of 64 command names including aliases. A registered command
always consumes the input, even when the handler returns nothing.

```lua
rift.command("where", function(p)
    return { message = "You are on " .. p.server }
end)

rift.command("travel", {
    permission = "network.travel",
    suggest = "servers",
    run = function(p)
        if p.args == "games" or p.args == "lobby" then
            return { server = p.args }
        end
        return "Choose games or lobby."
    end,
})
```

Use a function or a table with `run` and optional `permission`, `console`
and `suggest`. A returned message or denial may contain up to 1024 encoded
UTF-8 bytes. A command decision table must have exactly one field.

For clients on protocol 761 or newer, `suggest` accepts `"players"`,
`"servers"`, `"none"`, a list such as `{"easy", "hard"}`, or a function.
Use `"players"` or `"servers"` for names filtered by the viewer's access.

```lua
rift.command("choose", {
    permission = "network.choose",
    run = function(p) return "Selection " .. p.args end,
    suggest = function(p)
        if p.position == 1 then return {"color", "size"} end
        if p.position == 2 and p.args:sub(1, 6) == "color " then
            return {"green", "red"}
        end
    end,
})
```

The callback sees the current argument `word`, its one-based `position`
and `args` including trailing spaces. For `/choose color gr` these are
`"gr"`, `2` and `"color gr"`. After a space, `word` is empty.

Fixed lists and callbacks accept up to 1,024 entries of 1 to 256 UTF-8
bytes each. Spaces are allowed. Control characters are invalid. Rift
matches prefixes without regard to ASCII case, removes exact duplicates
and sends up to 100 matches. Fixed choices are sorted by name. Callbacks
control the order of dynamic choices. To attach a tooltip, return an
entry such as `{text="green", tooltip={text="Grass", color="green"}}`.
Tooltip strings are literal and follow the same limits as entry text.
Text components can use up to 32 KiB of serialized JSON.

Returning `nil` yields no suggestions. Rift checks the registered
permission before calling either handler and again before sending
completions. A failed completion produces an empty result.

## Operator callbacks

A command can opt into operator invocation by setting `console = true`.
The authenticated operator needs the `execute` grant. The permission node
on the command still controls player access.

```lua
rift.command("population", {
    console = true,
    permission = "network.population",
    run = function(p)
        if p.console then print("Requested by", p.actor) end
        return tostring(rift.players.count()) .. " connected"
    end,
})
```

Run it with `rift admin plugins run population`. Console callbacks receive
`actor`, `console = true`, `command`, `args`, `kind` and `text`. There is no
player identity, backend or callback-local permission check. Player command
callbacks receive `console = false`. A console callback may return text,
`{message = text}`, `{deny = text}`, `true` or nothing. A denial becomes a
403 error. Player transfer and queue decisions are invalid for this caller.
The command line can contain up to 1024 UTF-8 bytes.

For web requests under `/ext`, use the [web extension chain](http.md#web-extensions).
The configuration's `on_http` hook runs first. If it returns `nil`, Rift asks
the enabled persistent HTTP plugins in order.

Use `rift.http(id, callback)` during configuration to register a named
extension under `/api/plugins`. The authenticated operator needs the separate `http` grant.
Choose a unique ID of 1 to 32 lowercase ASCII letters, digits, underscores
or hyphens, beginning with a letter or digit. Component names are reserved.
Lua and Wasm share a limit of 32 HTTP extensions.

```lua
rift.http("reports", function(req)
    if req.method == "GET" and req.path == "/online" then
        return {
            status = 200,
            content_type = "application/json",
            body = '{"online":' .. tostring(rift.players.count()) .. '}',
        }
    end
end)
```

Use `rift admin plugins http GET reports /online` or send an authenticated
request to `/api/plugins/reports/online`. The callback receives `actor`,
`plugin`, `method`, `path`, `query` and `body`. The method is `GET` or
`POST`. The path starts at the slash after the extension ID and defaults
to `/`. The raw query excludes the question mark. Both keep percent escapes.
Headers, cookies and credentials stay with the operator service.

Return a string for a 200 plain-text reply, a response table for explicit
fields, or `nil` for 404. Defaults are 200, `text/plain` and an empty body.
Rift accepts final 2xx, 4xx or 5xx statuses. A 204 or 205 reply must be
empty. The only other content type is `application/json`, which requires
valid JSON when a body is allowed. The path and query together are limited
to 2048 bytes. Request and response bodies must each fit in 32 KiB of
UTF-8. Invalid replies and callback errors produce 502. An unavailable
plugin or a full queue returns 503.

A rejected configuration edit leaves registrations and closures intact.
A successful edit replaces Lua registrations. Operator calls waiting for
the retired interpreter are cancelled before the new handlers run.

## Runtime API

The global `rift` and `require("rift")` refer to the same API. The modules
`rift.players`, `rift.permissions`, `rift.servers`, `rift.config`, `rift.store`, `rift.cluster`
and `rift.http` can also be required directly. Calls use dot syntax.

Online player operations cover the connected cluster. Address a player by
case-insensitive name, UUID, numeric connection ID or `#ID`. Use a connection
ID when a delayed action should apply only to that login. Snapshots include
the owning `peer` on a cluster, `ip`, `authenticated` and an array of login
`properties` with `name`, `value` and optional `signature`. A hidden player
can appear in a lookup or list. Call `rift.players.visible(viewer, target)`
before sharing names with a player. A successful action queues work on the
session's peer. [Menus](menus.md#events) and [dialogs](dialogs.md#which-clicks-come-back)
send their events back to the callback that opened them.

For counts, lists and broadcasts, a group alias such as `arena` includes
every current instance. A numbered name such as `arena-5` selects that
game alone, even if it replaced the first game in the group.

| Call | Result |
| --- | --- |
| `rift.players()`, `rift.players.count(server)` | Joined player count, optionally limited to a backend or service group |
| `rift.players.get(target)` | A joined player snapshot, or `nil`. `locale` is the client setting and `language` includes the preferred language override |
| `rift.players.lookup(target)` | A [directory record](database.md#player-directory) for an online or offline player, or `nil` |
| `rift.players.search(prefix, limit)` | Recent directory records with a case-insensitive name prefix. Both arguments are optional. The limit defaults to 20 and ranges from 1 to 100 |
| `rift.players.set_language(target, tag)` | Whether the preference was saved. Use `nil` to follow the client's locale |
| `rift.players.visible(viewer, target)` | Whether the viewer may see that joined player. Pass `nil` for the public view |
| `rift.players.names(filter, offset)` | Sorted names after an optional zero-based offset. A filter naming a configured backend or group selects its players. Other filters match a case-insensitive name prefix |
| `rift.players.list(server, offset)` | Up to 256 snapshots after the zero-based offset, optionally limited to a backend or service group |
| `rift.message(target, text)`, `rift.kick(target, text)` | Whether the player action was queued |
| `rift.broadcast(text, server)` | Number of matching players queued for delivery. Omit the server or group to reach the network |
| `rift.transfer(target, server)` | Whether the transfer request was queued |
| `rift.queue(target, server)`, `rift.position(target)` | A one-based queue position, or zero |
| `rift.unqueue(target)` | Whether the player left a queue |
| `rift.waiting(server)` | Number of players waiting |
| `rift.permissions.check(target, node, server)` | `true`, explicit `false`, or `nil` if undefined |
| `rift.permissions.has(target, node, server)` | A boolean, also available as `rift.has_permission` |
| `rift.permissions.in_group(target, group, server)` | Membership including inheritance |
| `rift.permissions.meta(target, key, server)` | A string, empty when absent |
| `rift.permissions.groups()`, `track(name)`, `nodes(kind, name)` | Group, track and direct node [reports](permissions.md#read-the-live-store) |
| `rift.permissions.compiled(target)`, `compiled_group(name)`, `profile(target, server)` | Resolved permission and metadata tables |
| `rift.permissions.apply(arguments)`, `revision()` | [Edit permissions with the caller's authority](permissions.md#edit-permissions-from-lua), or read the current revision |
| `rift.clock()` | Monotonic seconds from a fixed point in this process, with microsecond resolution |
| `rift.time()` | Unix time in whole seconds |
| `rift.try(fn, ...)` | Like `pcall`, returns a success flag followed by the results or error |
| `rift.enabled` | True when the local message broker is available to callbacks |
| `rift.servers.create(group, reply)` | Queue a new instance and return its reply subject |
| `rift.servers.start(name, reply)`, `stop(name, reply)`, `remove(name, reply)` | Queue a [managed server operation](#managed-server-replies) and return its reply subject |
| `rift.servers.sync(source)` | Whether a [Git template sync](templates.md) was queued on this host |
| `rift.servers.download(template, refresh)` | Whether a software check or download was queued. Pass optional `true` for a fresh download |
| `rift.publish(subject, payload, reply)` | Delivery count, with an optional reply subject |
| `rift.store.get(namespace, key)` | A stored string, or `nil` |
| `rift.store.set(namespace, key, value)` | Stores a binary-safe string |
| `rift.store.delete(namespace, key)` | Whether an entry was removed |
| `rift.store.increment(namespace, key, delta)` | The new integer after an atomic addition |
| `rift.http.request(name, options, callback)` | An asynchronous outbound request ID |
| `rift.cluster.peer()`, `rift.cluster.is_leader()` | The local peer name or `nil`, and whether this proxy may run leader jobs |
| `rift.cluster.lease(name, ttl_ms, callback)` | Request a [named lease and fencing token](host-services.md#named-leases) |
| `rift.cluster.renew(name, token, ttl_ms, callback)` | Request a new duration for a live grant |
| `rift.cluster.release(name, token, callback)` | Request release of a live grant |
| `rift.cluster_get(key)` | Committed cluster value, or `nil` |
| `rift.cluster_set(key, value)` | Whether the change was queued for replication |

Read [Lua host services](host-services.md) to configure persistent
`storage`, named outbound HTTP `integrations` and leader-scoped `jobs`.
Use `storage = { database = true }` with an [instance database](database.md)
to retain Lua values through a standby takeover.

Omit the server on directory calls to include every backend. Directory
results include hidden players. Their snapshot can have a `visible_to`
permission node. Use `visible` before displaying a name to another player.
An omitted server on permission calls uses the current callback's backend when
available. Message, broadcast, kick and transfer also exist under
`rift.players`. Direct messages, kicks and broadcasts allow up to 2048 encoded
bytes. A successful queueing result does not guarantee client delivery.

Use `rift.mini`, `rift.legacy`, `rift.localize` and `rift.plain` to build
text. The `rift.text` table offers `mini`, `legacy`, `message`, `literal`,
`render`, `plain` and `to_legacy`. The presentation functions
`action_bar`, `title`, `tab_list`, `boss_bar`, `menu`, `update_menu`,
`close_menu`, `dialog` and `clear_dialog` exist on both `rift` and
`rift.players`. They take the target first.

Bus events contain `subject`, binary-safe `payload`, optional `reply` and
`principal`, plus `subscription` and `queue_group`. Cluster writes require
configured cluster storage and an available leader. An empty value deletes
the key. Changes commit asynchronously. The `control.` prefix is reserved.

## Managed server replies

In a running callback, `create`, `start`, `stop` and `remove` return a
unique `_INBOX.rift.lua.*` subject. You can instead supply a literal
`_INBOX.` subject up to 256 bytes. The `_INBOX.decision.` prefix is
reserved. To receive a reply, configure a matching subscription ahead
of time, even on a proxy with no network broker listener.

```lua
local waiting = {}
rift.on("message", function(m)
    if waiting[m.subject] then
        waiting[m.subject] = nil
        print(m.payload)
    end
end)
rift.command("provision", {console = true, run = function()
    local inbox = rift.servers.create("arena")
    waiting[inbox] = true
    return inbox
end})
rift.setup({
    messaging = {subscriptions = {{subject = "_INBOX.rift.lua.*", scope = "local"}}},
})
```

The JSON payload contains `ok` and either `data` with the operator receipt
or `error` with the refusal reason. A receipt acknowledges a request.
Check [server state](managed-servers.md#operate-a-running-server) before
depending on a child process being ready or stopped. Replies are ephemeral.
The queue accepts 64 pending operations. Invalid arguments and a full
queue raise a Lua error. Console and HTTP callers need `servers` permission.

`rift.servers.download(template, "_INBOX.install")` uses the same reply
mechanism. With a boolean refresh flag or no second argument, `download`
continues to return a boolean immediately.

## Timers and reloads

```lua
rift.after(500, function()
    print("Proxy callbacks are running")
end)

local ticks = 0
rift.every(1000, function(id)
    ticks = ticks + 1
    if ticks == 10 then rift.cancel(id) end
end)
```

`after` and `every` return a timer ID. A callback receives its own ID.
`cancel(id)` returns whether the timer was active. Delays are integer
milliseconds up to one day, with a minimum of 1 for a one-shot timer and
10 for a repeating timer. Missed intervals collapse into one callback.
A configuration generation can hold 64 active timers.
These unnamed timers run on each serving proxy. To schedule a task once
across a cluster, register a [named job](host-services.md#scheduled-jobs)
with `rift.every("heartbeat", 30000, callback)`.

The sandbox permits text modules and [folder plugins](plugins.md) below
the configuration directory. It removes the file, process, package, debug
and arbitrary code-loading interfaces. Setup and registration run before
activation. Player actions, publishing, store access and outbound HTTP
requests raise Lua errors during setup. Validation runs setup code, including `print`, without
starting the listeners or firing timers.

Rift gives setup two million interpreter steps, a callback chain 150,000
steps and an individual invocation up to 1024 host calls. The VM bounds
string storage at 8 MiB. Keep callbacks short. A failed decision is logged
and rejected. A failing observer is logged without tearing down the proxy.

`--watch` observes the main configuration file. After changing an imported
file, save the main file too or request an operator reload. Rift evaluates
the replacement in a fresh VM and validates every subsystem. Failed edits
preserve the live callbacks, closures, timers, command metadata and routes.
Successful edits replace the Lua state and timers together. Rift closes
screens owned by the retired Lua VM and discards its pending screen events.
See [worker reload](plugins.md) for the lifetime of component screens.
Rift can rebind admin, web, status and metrics listeners, replace workers and
update compatible [launch definitions](managed-servers.md). A gameplay
listener change requires a process restart.

Remove a static backend and its route, fallback and policy references in the
same edit. Reload takes it out of destination lists immediately. Players
already there keep their connections and can transfer out. Rift reserves
their slot until it is no longer referenced, even if the table is reordered.
See [shared queue changes](clustering.md#queue-reservations) for the
agreement needed across cluster members and [managed servers](managed-servers.md)
for launch identity requirements.
