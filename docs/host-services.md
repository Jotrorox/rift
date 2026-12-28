# Lua host services

The Lua interpreter can keep counters, run scheduled work and send HTTP
requests through Rift. A callback has access to these services without direct
file or socket access. Load a module during setup, then call its methods from
a hook, a timer, a job or another running callback.

This configuration records visits, reports the network player count once a
minute and stores the status of the latest delivery. The loopback example
allows unverified test players. In production, configure [online authentication
and forwarding](authentication.md) and use an HTTPS endpoint you control.

```lua
local store = require("rift.store")
local http = require("rift.http")

return {
    authentication = { allow_offline_hooks = true },
    listeners = { entry = "127.0.0.1:25565" },
    backends = { lobby = "127.0.0.1:25566" },
    routes = { entry = "lobby" },
    storage = { path = "visits.state" },
    on_join = function(player)
        local visits = store.increment("visits", player.uuid, 1)
        rift.message(player.uuid, "Welcome! Visit " .. visits)
    end,
    integrations = {
        reports = {
            url = "http://127.0.0.1:8080/api/",
            timeout_ms = 1500,
            headers = { ["Content-Type"] = "text/plain" },
            headers_env = { Authorization = "RIFT_REPORTS_AUTH" },
        },
    },
    jobs = {
        population = {
            scope = "peer",
            every_ms = 60000,
            run = function(ctx)
                http.request("reports", {
                    method = "POST",
                    path = "population",
                    body = tostring(rift.players.count()),
                }, function(reply)
                    store.set("reports", "last", reply.error or tostring(reply.status))
                end)
            end,
        },
    },
}
```

Set `RIFT_REPORTS_AUTH` to the complete header value in the service
environment before running `rift check rift.lua`. A check validates headers
and reads an existing store. It never creates a store, runs a callback
or sends a request. Failed reloads leave the active closures, schedules and
outbound endpoints intact.

## Persistent state

The main Lua callbacks and folder plugins share one store. Namespaces
separate keys for different purposes. Only give trusted code access to
the Lua interpreter. [Isolated plugins](plugins.md) have separate private
storage.

| Call | Result |
| --- | --- |
| `rift.store.get(namespace, key)` | A binary-safe Lua string, or `nil` for an absent entry |
| `rift.store.set(namespace, key, value)` | Stores the string, including an empty string, and returns `nil` |
| `rift.store.delete(namespace, key)` | `true` if an entry existed and was removed |
| `rift.store.increment(namespace, key, delta)` | Atomically adds a signed integer to the current decimal string and returns the resulting number. Missing entries start at zero |

The current value, delta and result of an increment must be integers in
−9,007,199,254,740,991 through 9,007,199,254,740,991. Use `increment` for
a counter that multiple callbacks can change. A quota violation or invalid
integer raises a Lua error and leaves the active value intact. Use `pcall`
when you can handle a failed write.

With `cluster.storage_path`, the [shared store](shared-data.md) persists
in Raft automatically. A write suspends the callback until the local peer
applies the committed result. Concurrent increments on different peers
return distinct values. A write that times out after five seconds may
still commit. Check the current value before retrying. If a timeout
escapes a main Lua console command or HTTP callback, the admin service
returns HTTP 503. Handling the error with `pcall` lets the callback
return its own result. `storage.database = true` maintains a local SQL
copy. A separate `storage.path` is invalid in this mode.

Otherwise choose one persistence mode in the top-level configuration.

| Setting | Lifetime |
| --- | --- |
| Omit `storage` or use `storage = {}` | Memory, shared across reloads and cleared on exit |
| `storage = { path = "visits.state" }` | A private file next to the configuration, restored on restart |
| `storage = { database = true }` | A separate record in the configured [instance database](database.md), available after standby takeover |

For a file, use an existing private parent directory. Rift holds an
exclusive lock on the sibling `.lock` file for the lifetime of the proxy.
A second writer, a symbolic link or a corrupt snapshot prevents startup.
Rift writes a checksummed snapshot to a private sibling, syncs it and
atomically renames it over the previous file. Keep the data file when moving
a stopped proxy. A SQL-backed store commits through the database owner.
Writes complete synchronously, so keep high-volume history in a separate
service. Large snapshots use multiple SQL rows. The final header write
makes all pages visible together.

```lua
storage = {
    path = "visits.state",
    quota = {
        entries = 8192,
        bytes = 2 * 1024 * 1024,
        plugins = {
            visits = { entries = 100000, bytes = 32 * 1024 * 1024 },
            reports = { entries = 16384 }, -- inherits the 2 MiB limit
        },
    },
},
```

| Limit | Default | Maximum |
| --- | ---: | ---: |
| Entries per owner | 4096 | 1048576 |
| Bytes per owner | 1048576 | 1073741824 |
| Value | | 65536 bytes |
| Namespace and key | | 128 UTF-8 bytes each |

The main interpreter and each persistent plugin are separate owners.
`storage.quota.entries` and `storage.quota.bytes` set the defaults for all
owners. Use `storage.quota.plugins.NAME` to change either limit for a
specific persistent plugin. Each owner keeps its own records in memory.
Allow room for the combined actual usage, candidate workers and snapshots.

A namespace and key must each contain at least one byte. Main Lua reserves
the namespace prefixes `rift.` and `plugin.`. Each record costs the combined
length of its namespace, key and value plus eight bytes. A persistent
plugin's implicit `plugin.NAME.` prefix counts toward both the namespace
limit and the byte quota. Set both quotas to positive integers, or omit
either for its default. Changing the storage mode, path or quotas requires
a restart. A [rolling cluster upgrade](shared-data.md#confirming-changes)
keeps the previous limits until all members support extended snapshots.
Lower quotas preserve existing data. Deletions and replacements that keep
or reduce the current size continue to work above the limit.

## Scheduled jobs

Named jobs can be declared in the top-level `jobs` table or registered
during setup. The timer ID returned by `rift.every` also appears in the job
context. Cancel a job with `rift.cancel(id)`.

```lua
rift.every("heartbeat", 30000, function(ctx)
    rift.publish("jobs.heartbeat", (ctx.peer or "solo") .. " " .. ctx.term)
end)

rift.every("network_count", 30000, { scope = "peer" }, function(ctx)
    print(ctx.job, rift.players.count())
end)
```

| Scope | Where ticks run |
| --- | --- |
| `"cluster"` (default) | On a standalone proxy or the current serving Raft leader with a recent quorum |
| `"peer"` | On every serving proxy, including a peer without a Raft store |

A [cluster](clustering.md) needs `cluster.storage_path` for leader jobs.
A witness does not run Lua jobs. A leader loses eligibility when it loses
quorum. Missed intervals are skipped. The new leader uses its own schedule.
A job's name may contain 1–64 ASCII letters, digits, dots, underscores or
hyphens. Names must be unique. Each interval is 100 to 86400000 integer
milliseconds. Jobs share the limit of 64 active [timers](lua.md#timers-and-reloads).

Each invocation receives `job`, `id`, `scope`, `leader`, `term` and the
optional `peer` name. `rift.cluster.is_leader()` and `rift.cluster.peer()`
expose the same live facts from other callbacks. Without a cluster, `peer`
is `nil`, `leader` is true and `term` is zero.

The first run waits one interval. A tick skips any earlier HTTP or lease
operation still in flight under the same name on this proxy. The original
job and its callbacks share five seconds of outbound time. Rift checks leadership again
before sending and before dispatching a reply. A reply for an older term
is discarded. A remote server can still have processed a request even when
the reply is lost. Use idempotent writes and include the term when the
receiving service needs to reject stale work. Downtime has no catch-up
queue. An anonymous timer registered inside a leader job or one of its
callbacks retires if the original leader loses its term or quorum.
Shutdown stops new jobs.

## Named leases

Use a lease when several peers can start the same work. Every new grant
receives a **fencing token**, a positive integer greater than earlier grants.
Pass the token to the service that performs the work. That service should
atomically record the highest token it has accepted for each name and reject
lower tokens. This protects against a delayed request from a previous holder.

The following job uses the reports integration from the first example. A
peer sends its request only after the lease commits. It allows enough time
for the configured HTTP deadline and releases its token after the reply.

```lua
local cluster = require("rift.cluster")
rift.every("sweep", 30000, { scope = "peer" }, function()
    cluster.lease("sweep", 10000, function(grant)
        if not grant.ok or grant.remaining_ms < 2000 then return end
        rift.http.request("reports", {
            method = "POST",
            path = "sweep",
            headers = { ["X-Fencing-Token"] = tostring(grant.token) },
        }, function(reply)
            cluster.release("sweep", grant.token, function(done)
                if not done.ok then print("release", done.error) end
            end)
        end)
    end)
end)
```

| Call | Effect |
| --- | --- |
| `rift.cluster.lease(name, ttl_ms, callback)` | Acquire the name or renew this process's existing grant with the same token |
| `rift.cluster.renew(name, token, ttl_ms, callback)` | Extend a live grant matching both the holder and token |
| `rift.cluster.release(name, token, callback)` | Give up a live grant matching both the holder and token |

Each call returns a request ID. The callback receives a table with `id`,
`name` and `ok`. Success includes `token` and, for acquisition or renewal,
`remaining_ms`. The time available to the holder starts when Rift submits
the operation. Failure gives `error` as `denied` for contention, an expired
or stale token, or a full lease table, `unavailable` for missing quorum or a
failed submission, or `timeout` if no answer arrived within the requested
duration and the five-second callback budget. A timeout can still leave a
committed grant. Never start work without an affirmative reply.

Lease names follow the same rules as job names. Durations are integers
from 100 to 3600000 milliseconds. Up to 128 names can be held at once.
Each interpreter allows 16 outstanding calls. Bad arguments and an
exhausted call queue raise a Lua error.

In a cluster these operations require Raft storage and a serving quorum.
Any serving peer can request a lease. Requests go to the leader, and each
proxy checks the committed log before reporting success. Grants belong to
one proxy process, survive Lua reloads and cannot be renewed by a restarted
process. A replacement leader or a restored snapshot may conservatively
hold a name for up to another full duration. Fencing tokens survive
compaction and restart. Without a cluster, grants and tokens are local to
the current process.

## HTTP integrations

The configuration approves up to 16 named HTTP or HTTPS base URLs, each
with a timeout of 1–5000 milliseconds (default 1000). A base URL names a
directory. Embedded credentials, fragments and queries are rejected.
Private addresses are allowed. Use HTTPS for credentials over the network.
Rift uses TLS 1.3 with a P-256 key share and verifies the server's
certificate against system roots by default. For a private HTTPS service,
set `ca = "internal-ca.pem"` on the integration. This selects a single
PEM CA certificate in place of the system roots. The file is resolved
relative to the configuration and loaded on each successful reload.
Rift does not follow redirects or retry requests automatically.

```lua
local request = require("rift.http").request

rift.after(500, function()
    local id = request("directory", { path = "status" }, function(reply)
        if reply.error then
            print("request failed", reply.id, reply.error)
        else
            print("received", reply.id, reply.status, reply.headers["content-type"])
        end
    end)
    print("queued", id)
end)
```

Call `rift.http.request(name, options, callback)` or omit `options` for a
GET on the base directory. The call returns a request ID immediately.
Network I/O runs on two workers. Lua callbacks can serve other players while
the request is pending. A login decision must use already available data.
An HTTP completion can update the store for a later callback.

| Option | Default | Accepted values |
| --- | --- | --- |
| `method` | `"GET"` | `GET`, `HEAD`, `POST`, `PUT`, `PATCH`, `DELETE`, `OPTIONS` |
| `path` | `""` | A relative path with optional query. The complete request target fits in 2048 bytes |
| `body` | `""` | Up to 64 KiB of binary string data |
| `headers` | `{}` | A string map overriding configured headers by case-insensitive name |

Absolute targets, dot segments, encoded separators and malformed escapes
are rejected. Header names must be distinct within each source. Rift
controls Host, framing, connection and proxy headers. Use `headers_env` on
the configured integration to source a header from a named environment
variable. Rift checks the variable during validation and reads it again
when queuing the request. An environment-backed header cannot also be
defined in the integration's `headers` table. Keep credentials out of
deployment history and application logs.

Request and response bodies each have a 64 KiB limit. User request fields
are limited to 32 entries and 8192 bytes including separators. The HTTP
response head is limited to 8192 bytes and 32 fields. A malformed request,
unknown integration, invalid header or full queue raises a Lua error
before acceptance. The queue holds 16 requests including work in progress.
The deadline includes time in the queue, connection setup and the reply.

A completion receives `id`, `status`, `body` and `headers`. Header names are
lowercase. The last occurrence of a repeated name wins. A 3xx, 4xx or 5xx
status is an ordinary response. Transport errors, timeouts, oversized
responses and malformed replies set `status = 0`, `body = ""` and a short
`error` string. A successful reload cancels pending requests and discards
late replies for the retired interpreter. Requests already sent can still
reach their destination.

Use [operator HTTP callbacks](lua.md#operator-callbacks) to accept incoming
requests with `rift.http(id, callback)`.
