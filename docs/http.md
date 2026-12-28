# Dashboard, HTTP API and status page

Rift embeds the dashboard and status page in its executable. Enable the
services you need in the Lua configuration. The
[local example](admin.md#run-the-local-example) includes startup commands.

| Field | Default address when enabled | Purpose |
| --- | --- | --- |
| `web` | `127.0.0.1:8080` | Operator dashboard and authenticated HTTP API |
| `admin` | `127.0.0.1:9091` | Loopback HTTP API for [rift admin](admin.md) |
| `status` | `127.0.0.1:9090` | Public, read-only status page, JSON and badge |
| `metrics` | Supply an address | Separate, unauthenticated Prometheus listener |

Each service is off when omitted. Set `admin`, `web` or `status` to `false` or
add `enabled = false` to disable one. A listen port of `0` lets the OS choose
a free port. Rift prints the bound addresses on startup. Reload to add,
remove, move or swap services, or change the web TLS configuration. Rift
binds new addresses before accepting the change. If a port is unavailable
the previous services keep running. Check `services` in `rift admin status`
for the active endpoints.

## Operator accounts

```lua
web = {
    listen = "127.0.0.1:8080",
    operators = {
        shift_lead = {
            token_env = "RIFT_LEAD_TOKEN",
            permissions = { "read", "maintenance", "drain", "transfer", "audit" },
        },
        observer = { token_env = "RIFT_OBSERVER_TOKEN" },
    },
},
```

Give each account a distinct, randomly generated token in its environment
variable, for example the output of `openssl rand -hex 32`. The proxy checks
these values during startup, `rift check` and reload. Tokens must contain 32
to 1,024 printable ASCII bytes with no whitespace. The Lua file specifies
variable names. Keep the token values out of the source and command line.

- Without `operators`, the primary web account uses `RIFT_WEB_TOKEN` and all
  grants by default. Change these with `web.token_env` and `web.permissions`.
  With no explicit token variable, no named accounts and no `RIFT_WEB_TOKEN`,
  a loopback listener generates a temporary 64-digit hexadecimal token for
  the `local` account. Rift prints it once after binding. It stays valid
  across ordinary reloads and changes on restart. Treat that startup output
  as sensitive. An explicit variable must always contain a valid token.
- With `operators`, each named account requires `token_env` and defaults to
  `{ "read" }`. Explicitly set `web.token_env` to keep a primary web account
  alongside them. Names use 1–32 ASCII letters, digits, hyphens or underscores.
  `admin`, `web` and `local` are reserved. Up to 18 accounts are supported in total,
  including the primary web account and the local admin account.
- Named web accounts can restrict access with `groups = { "arena" }`.
  This also filters player lists, files, metrics and backups. See the
  [operator guide](admin.md) for the grants allowed in a group scope.
- Each token works on its own listener. The [permission table](admin.md#commands-and-permissions)
  applies to both. The server checks authorization on every API call.
  A reload updates grants and can switch to another variable already present
  in the proxy process. Changing a parent shell's environment affects future
  processes.
- The dashboard saves the token in the browser tab, so reloading keeps you
  signed in and closing the tab ends the session. Select **Stay signed in on
  this browser** to keep the token after the browser closes. Only do this on
  a device you trust, because anyone using that browser profile can then open
  the dashboard. Signing out erases the token, and so does a rejected token.
  Configure `web.ui = false` to disable the dashboard. With
  `web.api = false`, the web listener returns 404 for every `/api/` route.
  [Web extensions](#web-extensions) and their dashboard console
  still work. These settings leave the local admin listener unchanged.

The dashboard offers views for live traffic and routes, player transfers,
managed processes and consoles, files, backups, Lua and Wasm workers,
structured configuration editors, permissions, messaging,
cluster state, configuration history, audit events and shutdown. The available
sections depend on the account's grants. **Metrics** filters samples by name
or label. The [Console](#managed-server-console) view can send game commands,
follow the current log or offer both actions, depending on the account.

## Serve HTTPS

A non-loopback web address requires TLS. Provide a PEM certificate chain,
leaf first, and a matching unencrypted PEM private key. Relative paths start
at the configuration directory. Keep the key readable only by the service
account. Rift serves HTTP/1.1 over TLS 1.3. Reload to pick up renewed files.

```lua
web = {
    listen = "0.0.0.0:8443",
    token_env = "RIFT_WEB_TOKEN",
    tls = {
        certificate = "certs/fullchain.pem",
        private_key = "certs/key.pem",
    },
},
```

Use a certificate valid for the hostname you open. Restrict access to trusted
networks. The loopback HTTP services accept local hostnames or their bound IP
literal. Browser requests must be same-origin. A supplied `Origin` must match
the listener scheme and HTTP `Host`, including any port.

## HTTP API

All `/api/` endpoints require an `Authorization: Bearer TOKEN` header. The
HTML sign-in page and embedded assets are public. To send a token from a
shell without passing its value as a command argument, let curl read headers
from standard input.

```sh
rift_web() {
    printf 'Authorization: Bearer %s\n' "$RIFT_WEB_TOKEN" |
        curl --fail-with-body --silent --show-error --header @- "$@"
}
rift_web http://127.0.0.1:8080/api/access
rift_web http://127.0.0.1:8080/api/status
rift_web --data-binary 'drain games on' http://127.0.0.1:8080/api/command
rift_web --data-binary 'drain games off' http://127.0.0.1:8080/api/command
```

GET and HEAD requests accept no body. Responses use JSON except for
Prometheus metrics and extensions that return plain text. Times are Unix
seconds unless the field is a duration.

| Path | Grant | Returns |
| --- | --- | --- |
| `/api/access` | Any authenticated account | Name, effective permissions and optional group scope |
| `/api/status` | `read` | Traffic, generation, listeners, routes, backends, queue sizes and online players |
| `/api/players?offset=0&limit=100&q=alex` | `read` | [Online players](#online-players) across the connected peers. All parameters are optional |
| `/api/directory`, `/api/directory/PLAYER` | `audit` | The 20 most recent [player records](database.md#player-directory) or one account by name or UUID. New observations have an empty `last_ip` when `players.record_ip = false` |
| `/api/plugins` | `read` or `plugins` | Plugin names, worker state, commands, console commands, HTTP route IDs, timers and callback counts |
| `/api/plugins/ID/PATH` | `http` | An explicitly registered extension's response to GET or POST |
| `/api/metrics` | `read` | Prometheus text |
| `/api/metrics.json` | `read` | Timestamped JSON samples with metric names, labels and values |
| `/api/servers`, `/api/groups` | `read` or `servers` | Managed processes and service groups |
| `/api/servers/NAME/logs?cursor=OFFSET` | `logs` | [Up to 64 KiB of output](#managed-server-console) and the next byte offset. Omit the query to read the tail |
| `/api/templates` | `read` or `servers` | [Templates and their service groups, cached software and installer jobs](templates.md#sync-or-download-ahead-of-time). Only unscoped operators see Git sources |
| `/api/software/TYPE/versions` | `servers` or `config` | [Stable releases](templates.md#choose-a-server-jar) for a provider. Pass `?template=NAME` to use an authorized template's configured mirror |
| `/api/files` | `files` | Authorized server names and whether the template directory is visible |
| `/api/files/templates[/PATH]`, `/api/files/servers/SERVER[/PATH]` | `files` | [List or download template and game files](#template-and-server-files) |
| `/api/backups`, `/api/backups/SERVER` | `backups` | Backup eligibility, active job, last error and saved snapshots |
| `/api/perms` | `perms` or web `config` | Store readiness, replication mode, groups, users, tracks, nodes, destination rules and changes |
| `/api/bus` | `bus` | Connections, subscriptions and delivery counters |
| `/api/cluster` | `cluster` or unscoped web `read` | Peer status, combined `players`, `remote_players` and replicated state summary |
| `/api/cluster/players?offset=0&limit=100` | `cluster` | [Remote player array](clustering.md#inspect-and-operate). Both parameters are optional. Offset starts at zero and the limit ranges from 1 to 4,096, default 4,096 |
| `/api/audit` | `audit` | Recent operator events |
| `/api/config` | `config` | Running standalone `source` and SHA-256 `revision`, or the local file and `cluster` state for distributed configuration |
| `/api/definitions` | `config` | Active service groups, templates, server list and tab list with their [revision for edits](admin.md) |
| `/api/history` | `config` or web `deploy` | Archived revisions with timestamps and byte sizes. `durable` indicates whether history survives a restart. |
| `/api/history/REVISION` | `config` | Verified archived source and revision |

In `/api/status`, `admission` is `open` when `ready` is true. Otherwise it
identifies the first reason the proxy is unavailable. The values are
`startup`, `shutdown`, `database`, `maintenance`, `permission_sync`,
`player_limit`, `cluster_sync`, `cluster_player_limit`, `connection_limit`
and `no_backend`. Compare `players_reserved` to the local `max_players`
and `active` to `connection_limit`. Each backend includes its own
`draining` flag, the parent group's `group_draining` flag, and `capacity`.
A zero capacity means no per-destination limit.

For a service group, use `group` to let the proxy choose a member or
`destination` to target the exact instance, including `arena-1` for the
first member of `arena`. Check `member_available` for that instance and
`pool_draining` for the whole group. When `health_checks_enabled` is false,
`healthy` is `null`. Availability still describes routing eligibility.

An unscoped status response includes the ordered `initial` and `hubs`
lists and a `fallbacks` object mapping destinations to ordered chains.
Members inherit their group chain unless they have an override. The
`fallback` flag allows trying remaining backends after the configured
destinations. Scoped responses omit these routing settings.

`cluster_sync` means the proxy is waiting for quorum, a configuration
deployment or a valid lease for shared claims or queues.
`cluster_player_limit` means the network has reached its
[shared player cap](clustering.md#change-network-limits). Check
`claims.active` and `max_players` in `/api/cluster`.

Both `GET /api/metrics.json` and `rift admin metrics json` return an object
with a Unix timestamp in `time` and a `samples` array. Each sample has a
numeric value and a label object, empty for an unlabelled metric. Duration
sums can include fractional seconds. Integer counters keep their precision
in the JSON response.

```json
{"metric":"rift_backend_players","labels":{"backend":"lobby"},"value":12}
```

### Managed server console

Open **Console** to read output or send a command. An account with
`read` or `servers` can select an authorized game from a list. Otherwise,
type its name. The **Read logs** and **Follow logs** controls require
`logs`. Following reads new output every two seconds while the page is
visible and keeps up to 128 KiB on screen. The **Console command** field
requires `console`. Both grants respect [group scope](admin.md#limit-a-web-operator-to-service-groups).

Use the [authenticated curl helper](#http-api) to call the same service
on the owner or an authorized controller.

```sh
rift_web http://127.0.0.1:8080/api/servers/arena-2/logs
rift_web 'http://127.0.0.1:8080/api/servers/arena-2/logs?cursor=0'
rift_web --json '{"command":"list"}' http://127.0.0.1:8080/api/servers/arena-2/console
```

The log response contains `text`, `cursor`, `truncated` and `has_more`.
Start at zero for the beginning of the file. Pass each returned cursor
to the next request to continue. Read another page when `has_more` is
true. Replace the previous output when `truncated` is true. The
[CLI](admin.md#follow-a-managed-server-log) accepts the same byte offsets.

`POST /api/servers/NAME/console` queues one nonblank line without
control characters, up to 4,096 UTF-8 bytes after JSON decoding.
Check the log for the result.

### Online players

`GET /api/players` returns a `players` array with connection IDs, UUIDs,
names, current servers, protocol versions, locales, languages and
`visible_to` rules. Cluster rows also include the owning `peer`. Operators
see hidden players on servers in their scope. Use `q` for a case-insensitive
substring of the name, dashed UUID or server name. The search accepts up to
96 bytes of URL-encoded UTF-8 text after decoding. The zero-based `offset`
counts matching rows in scope. The `limit` ranges from 1 to 32,768 and defaults to
32,768. A response with more matches includes `next_offset`. Joins and
departures can move rows between requests.

| POST path | Permission | JSON body |
| --- | --- | --- |
| `/api/players/PLAYER/message` | `console` | `{"text":"Welcome!"}` |
| `/api/players/PLAYER/kick` | `console` | `{"reason":{"text":"Server restarting","color":"gold"}}` |
| `/api/players/PLAYER/transfer` | `transfer` | `{"server":"lobby"}` |

Replace `PLAYER` with a name, UUID or decimal connection ID. Use a string
of 1 to 2,048 UTF-8 bytes for literal text, or a JSON component object or
array of up to 32 KiB. A transfer requires access to both servers. The
session owner checks the current server and login again before queueing
the action. Message and kick requests return `{"online":true}` on acceptance.
A missing player returns 404 and a denied scope returns 403.

Transfers wait up to 35 seconds for the player to enter the destination
world. A confirmed transfer returns `{"online":true,"transferred":true}`.
HTTP 409 means the action was refused or the transfer failed. HTTP 503
means the proxy could not confirm the outcome. Check the player's current
server before retrying. The same confirmation applies to a transfer
through `/api/command`.

### Commands

POST a single UTF-8 [command](admin.md#commands-and-permissions) without the
`rift admin` prefix or a trailing newline to `/api/command`. Use a byte length
of at most 8,192. An accepted mutation typically returns
`{"ok":true,"message":"Server is draining."}`. Snapshot commands, bus commands
and cluster operations return their own structured results.
For a [managed server backup or restore](admin.md#back-up-a-managed-server),
poll `/api/backups/SERVER` after the request is accepted. Its `servers`
array carries `job`, `last_error` and the latest complete snapshot list.
Snapshot IDs are strings. Each server reports `repository` (`local`, `mirror`
or `s3`) and `deduplicate`. With [S3 mirroring](backups.md#mirror-snapshots-to-s3),
`snapshots` lists local copies and `s3.snapshots` lists remote copies.
With [S3-only storage](backups.md#keep-snapshots-only-in-s3), `snapshots`
contains the verified remote metadata and `s3.snapshots` includes archive sizes.
Check `s3.refreshed` to distinguish an empty catalog from one that has
yet to be loaded. Use `backup SERVER refresh` to request a listing.

### Template and server files

Use the `files` grant with an operator token. A scoped operator can access
only games in their assigned groups. Template access requires unrestricted
scope. Writing plugins or startup configuration can run code with the
game's operating system identity. Treat this grant as carefully as console access.

| Target | Directory |
| --- | --- |
| `/api/files/templates` | [Template storage](templates.md), by default `local/templates` beside the configuration |
| `/api/files/servers/SERVER` | The active managed game's working directory on the owning peer |

Append a relative path, encoding each segment as UTF-8 URL data. For
example, `/api/files/servers/lobby/config/message%20of%20the%20day.txt`
identifies one game file. Each method uses the same path.

| Method | Result |
| --- | --- |
| GET a directory | JSON with `files` and `truncated`. Each entry has `name`, `directory`, `bytes` and `modified` in Unix milliseconds. Lists are capped at 2,000 entries |
| GET a file | An `application/octet-stream` attachment |
| GET a template directory with `?manifest` | The tree's `directories` and `files`, with relative paths, file sizes and SHA-256 digests. Up to 20,000 entries |
| PUT a file | Write the raw request body to a temporary file and rename it into place. Missing parent directories are created |
| PUT with `?directory=1` | Create a directory with an empty request body |
| DELETE | Remove a file or a directory and its contents |

A successful mutation returns `{"ok":true}`. File uploads and downloads
are limited to 64 MiB. Rift admits up to two concurrent file requests per
process. On [managed peers](managed-peers.md) the operator's peer must have
control of the game. The owner checks that permission again and transfers
files in parts of up to 512 KiB. A download can return 409 if the file
changes between parts.

The selected root itself cannot be replaced or deleted. Paths reject
symlinks, special files, empty or dot segments, backslashes, colons, control
characters and reserved `.rift-*` names. Top-level template names cannot
begin with a dot. Keep configuration, registration state and backups
outside the served directories. A game reads edited files on its own
schedule, often at reload or restart.

Rift records mutations as `PUT files` or `DELETE files` in the audit log.
When template replication is enabled, Rift publishes the updated template
before acknowledging the edit and rolls back a failed publication.

### Plugin extensions

The `execute` grant lets an operator POST `plugins run COMMAND [arguments]`
to `/api/command`. The plugin must allow console invocation. Send the command
without a leading slash and limit the command plus arguments to 1,024 UTF-8
bytes. The response has the usual `ok` and `message` fields on success.

The separate `http` grant allows GET and POST on `/api/plugins/ID/PATH`.
Both services require a bearer token. The public status and metrics
listeners never dispatch plugin requests. The [operator CLI](admin.md#call-a-plugin)
can use the same routes on loopback.

If a Lua, LuaJIT or Wasm callback edits player permissions, the operator
also needs `config` on web or `perms` on the local admin listener. A
component still needs its permission write imports explicitly enabled.

Place these registrations before the main `return` in `rift.lua`, then reload.
The `ops` command needs [player hooks](lua.md#hooks) enabled because players
can also invoke it. The `reports` HTTP route works independently.

```lua
rift.command("ops", {
    console = true,
    run = function(call)
        if call.console then return "Called by " .. call.actor end
        return "Use the operator console."
    end,
})

rift.http("reports", function(req)
    if req.method == "GET" and req.path == "/daily" then
        return { status = 200, content_type = "text/plain", body = "Requested by " .. req.actor }
    end
    return { status = 404, body = "Unknown report." }
end)
```

```sh
rift_web --data-binary 'plugins run ops' http://127.0.0.1:8080/api/command
rift_web 'http://127.0.0.1:8080/api/plugins/reports/daily?format=short'
```

The route ID contains 1–32 lowercase ASCII letters, digits, hyphens or
underscores and starts with a letter or digit. The callback receives the
authenticated `actor`, route ID as `plugin`, `method`, `path`, `query`
and UTF-8 `body`. It receives no HTTP headers, cookies or bearer token.
The suffix begins with `/`, defaults to `/` and includes at most 2,048
bytes with the query. `query` excludes the question mark. Both fields
preserve the original percent-encoding.

Request and response bodies are each limited to 32 KiB. An extension can
return UTF-8 plain text or valid JSON and a final 2xx, 4xx or 5xx status.
Responses with status 204 or 205 must have an empty body. Rift sets all
response headers. Unregistered extensions return 404, invalid responses
return 502, and temporarily unavailable handlers return 503. Audit records
contain the route ID and result, omitting paths, queries and bodies.

### Web extensions

The **web** listener accepts `/ext` and `/ext/...` with a valid bearer token
and the `extensions` grant. A group-scoped account cannot hold this grant.
The routes continue working with `web.api = false`. Use **Extensions** in
the dashboard to send a request and inspect the response as text. With
the API disabled, Rift checks the supplied token on the first request.

Rift calls the configuration's `on_http` function first when present.
If it is absent or returns `nil`, Rift calls eligible LuaJIT and Wasm
plugins in plugin list order. A plugin must register its HTTP hook and
have `components.NAME.http = true`. The first response ends dispatch,
including an explicit 404. A callback error also stops dispatch. If all
handlers decline, Rift returns 404.

The [same plugin hook](plugins.md#operator-commands-and-http) can receive
named requests on `/api/plugins/NAME/...`. Those require the separate
`http` grant. A named suffix can itself start with `/ext`, so check for
`operator` in the request context before serving a web-only resource.
Routes registered with `rift.http("name", fn)` in the configuration
serve only the named API.

#### Lua web extensions

Add these fields to the table returned by `rift.lua`. This handler
owns `/ext/count` and passes all other paths to plugins.

```lua
web = {
    listen = "127.0.0.1:8080",
    operators = {
        reports = { token_env = "RIFT_REPORTS_TOKEN", permissions = {"extensions"} },
    },
},
on_http = function(req)
    if req.path ~= "/ext/count" then return nil end
    if req.method ~= "GET" and req.method ~= "HEAD" then
        return { status = 405, body = "Use GET or HEAD." }
    end
    return { body = tostring(req.context.players) }
end,
```

The function receives the HTTP `method`, full `path`, raw `query` without `?`,
UTF-8 `body`, lowercase `headers` and `context`. Rift removes authorization,
proxy authorization, cookie and set-cookie fields before dispatch. All HTTP
methods reach the callback. A HEAD response carries the headers only.

The context is a per-request snapshot with version, revision, uptime,
metrics, listeners, services and backend addresses and counts. It includes
backends hidden on the public page and all connected players in the counts.
Treat it as operator data. `context.operator.name` identifies the authenticated
account. `context.operator.permissions` is a sorted array of its grants, or
`nil` for full access. `context.operator.groups` is absent for these unscoped
callers. Check authorization inside the handler before exposing privileged
data or changing state.

Return `nil` to decline or a table with a required UTF-8 `body`. The optional
`status` defaults to 200 and accepts integers from 200 to 599. Use an empty
body for 204, 205 and 304. `content_type` defaults to
`text/plain; charset=utf-8` and accepts a MIME type with optional parameters
up to 256 bytes. For HTML, use `text/html; charset=utf-8`, escape untrusted
text and respect the service's Content Security Policy. The response cannot
set custom headers. Request and response bodies each have a 256 KiB limit.
Four requests can reserve buffers at once. The same body, MIME and status
limits apply to plugin responses under `/ext`. A failed callback returns a
generic error without exposing handler diagnostics to the client.

### Configuration writes

Send Lua source as raw UTF-8 bytes with `Content-Length`. For save or
restore, copy `revision` from the last GET of `/api/config` into a quoted
`If-Match` header. If a standalone response also contains `disk_revision`,
the host file differs from the running source. Review the file before
using that digest to replace it. A null value means the file is unreadable.
For example, with `revision` set to the current digest
in your shell, run the following.

```sh
rift_web --data-binary @draft.lua http://127.0.0.1:8080/api/config/validate
rift_web --request PUT --header "If-Match: \"$revision\"" \
    --data-binary @draft.lua http://127.0.0.1:8080/api/config
```

| Request | Body | Result |
| --- | --- | --- |
| `POST /api/config/validate` | Candidate Lua file | Validates without changing the proxy |
| `PUT /api/config` | Candidate Lua file | Archives, validates, saves and reloads |
| `POST /api/config/rollback` | Archived 64-character digest, unquoted | Validates and reapplies that archived version |

These operations require the `config` grant and accept at most 256 KiB.
A web rollback also requires `deploy`. A successful live edit returns
`revision`, `generation` and `applied`. See
[editing and restoration](admin.md#edit-or-restore-a-configuration) for the
concurrency and retention rules.

With [distributed configuration](cluster-configuration.md), the top-level
`revision` still identifies the file on this host. Compare `cluster.index`
and `cluster.installed` to check deployment progress. If `cluster.conflict`
is true, review the file and the committed `cluster.revision` before sending
`config adopt REVISION` to `/api/command`. Adoption is asynchronous.

`POST /api/reload` takes an empty body and requires the `reload` grant.
A cluster save, rollback or reload that requires a
[rolling restart](cluster-configuration.md#roll-out-a-change-that-needs-a-restart)
returns HTTP 202 with `pending_restart` set to true and a message naming
the affected sections. The saved source is on disk. A save or rollback
reports `applied` as false until the peer runs the new settings.

### Limits and errors

A connection handles one request. Use a fixed content length for request
bodies. Chunked requests are rejected. Handshakes, headers, body reads and
response writes each have a five-second timeout. File requests allow up to
120 seconds for body reads and response writes. The operator services limit
simultaneous connections to eight on `admin`, sixteen on `web` and sixteen
on `status`. The standalone metrics listener allows eight connections.
Requests beyond these limits may be disconnected.

An API error normally returns `{"error":"..."}`. HTTP 400 indicates an
invalid command or rejected configuration, 401 a missing or invalid token,
403 a denied permission or origin, 404 a missing resource, 405 an unsupported
method, 409 a conflicting operation or changed archive, 412 a stale or absent
`If-Match`, 413 an unsupported body or size, and 503 an unavailable resource.

## Public status

The status listener is separate from the authenticated dashboard. Anyone
who can reach it can open `/`, fetch `/status`, check `/ready` and embed
`/badge.svg`. The default status document contains only `ready`,
`players_online`, `max_players`, `backends_available`, `backends_total`,
`maintenance`, `draining`, `health_checks_enabled` and `uptime_seconds`.

```lua
status = {
    listen = "127.0.0.1:9090",
    exposure = "public",
    backends = { lobby = "Survival", staging = false },
    cors = { "https://example.com" },
    ui = {
        title = "Example Network",
        notice = "Maintenance on Sunday at 06:00 UTC",
        accent = "#006c69",
        refresh_ms = 10000,
        panels = { summary = true, backends = true, listeners = false, metrics = false },
        links = {
            { label = "Chat", href = "https://example.com/chat" },
            { label = "Status JSON", href = "/status" },
        },
    },
    metrics = false,
},
metrics = "127.0.0.1:9092",
```

`exposure = "public"` adds a `players` total, backend
rows, `page` settings and a `services.status.metrics` flag. Configuring
`status.backends` or a `status.ui` table also enables this public view.
Each backend includes its name, display label, configured protocol’s release
label (or `null`), health, availability and player count. Configure a display
label of 1–64 characters or `false` per backend or service group. Group
labels also apply to runtime instances.
Hidden backends stay available to administrators and web extension hooks.

**Keep `exposure = "operator"` on a trusted network.** It adds listener,
service and backend addresses, version, revision and traffic counters to
the unauthenticated JSON. Hiding a panel only changes the page layout.
Public exposure always omits listener and metrics panels.

The network totals, backend player counts and badge exclude players hidden
by [visibility rules](permissions.md). Players on a hidden backend still
count toward the network total if visible. Operator metrics and authenticated
status include hidden players. Availability reflects routing eligibility.
When checks are disabled the proxy can still accept players, but backend
health is unknown. The API returns `healthy: null` and the page and badge
indicate that health is unmonitored. Enable health checks to include active
probes.

All page settings reload live. The HTML and badge escape the configured
brand and notice. Use a title of 1–80 characters, an optional notice of
1–500 characters and an accent of `#rgb` or `#rrggbb`. The page refreshes
every 5 seconds by default while visible. Set `refresh_ms` from 1,000 to
300,000. Up to eight footer links may point to HTTP(S) URLs or paths
starting with a single slash. Set `status.ui = false` or
`status.ui.enabled = false` to disable the page while keeping the probes.

`status.cors` allows browser reads of `/status` from up to 32 origins.
Use one HTTP(S) origin without a path, an array of origins, or `"*"` for
any origin. Preflight requests use OPTIONS. Cross-origin credentials are
disabled. The policy never applies to administrative endpoints.

For a load balancer, GET `/ready`. Rift returns HTTP 200 and
`{"ready":true}` when startup has completed, login admission is open,
cluster permissions are synchronized, the connection limit and both local
and network player limits have room, and at least one backend is available.
Otherwise it returns HTTP 503
and `{"ready":false}`. Idle managed servers that can start on demand count
as available. A particular player or hostname may still have more restrictive
access rules.

`status.metrics = true` adds an unauthenticated `/metrics` route that can
reveal backend names and unfiltered counts. The separate `metrics` address
serves Prometheus text at `/` and `/metrics` and can stay on a private
interface even when the status page is public.
