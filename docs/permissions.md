# Permissions

One permission store serves login, backend access, queues, player lists, Lua,
in-game commands and the operator API. You can define rules in Lua and change
individual grants at runtime. A store starts with an empty `default` group.

## Try it locally

The [example](../examples/permissions.lua) has a public lobby and a workshop
for builders. These checks work without starting the Minecraft backends.

```sh
export RIFT_ADMIN_TOKEN="$(openssl rand -hex 32)"
./rift check examples/permissions.lua
./rift --config examples/permissions.lua &
# Wait for the admin listener to start.
./rift admin perms user Alice promote ranks
./rift admin perms check Alice workshop.enter
./rift admin perms trace Alice build.place server=workshop
./rift admin perms check Alice build.delete server=workshop
./rift admin perms meta Alice
```

Promotion gives Alice the builder group. She can enter the workshop and place
blocks there. The exact denial on `build.delete` wins over `build.*`.
A second promotion makes her a helper. She retains builder permissions through
inheritance and can use `/perms check` in game.

The example binds to loopback and keeps edits in memory. For a persistent
installation, configure an [instance database](database.md) or set
`permissions.file`. Use authenticated player UUIDs for privileged grants. An offline-mode UUID is derived from the supplied name.

## Configure the store

Add a `permissions` field to the table returned by your Lua configuration.
This example assumes there is a backend named `workshop`.

```lua
permissions = {
    file = "permissions.json",
    groups = {
        default = { permissions = { ["chat.read"] = true } },
        builder = {
            weight = 10, display_name = "Builder",
            prefix = "[Builder] ",
            suffix = { text = " ★", priority = 5 },
            permissions = {
                ["build.*"] = { value = true, contexts = { server = "workshop" } },
                ["build.delete"] = false,
            },
            meta = { queue_priority = 5, color = "green" },
        },
        helper = { weight = 20, inherits = { "builder" } },
    },
    users = {
        ["00112233-4455-6677-8899-aabbccddeeff"] = {
            inherits = { "helper" },
            primary_group = "helper",
            nodes = {
                { kind = "permission", key = "chat.slow.bypass", value = true,
                  expires_at = 2000000000, contexts = { server = "workshop" } },
                { kind = "inherit", group = "builder", value = false,
                  contexts = { server = "lobby" } },
            },
        },
    },
    tracks = { ranks = { "default", "builder", "helper" } },
    access = {
        workshop = {
            groups = { "builder" },
            permission = "workshop.enter",
            allow = { "Guest" },
            deny = { "Suspended" },
        },
    },
},
```

Group and user definitions accept `permissions`, `inherits`, `prefix`,
`suffix`, `meta` and `nodes`. Use `nodes` for several variants of one key.
Each entry has a `kind` and optional `contexts` and `expires_at` (Unix seconds).
A permission uses `key` and a boolean `value`. An inheritance edge uses
`group` and a boolean `value`. Metadata uses `key` and a string or integer
`value`. Prefixes and suffixes use `text` and an optional integer `priority`
which defaults to the group's weight or zero for a user.

Names and permission keys are case-insensitive. UUIDs accept either 32 hex
digits or the usual dashed form. In a local store, a name-only grant binds to the
player's UUID. A later name change follows that UUID. If the UUID and the
unbound name already have conflicting grants, login fails until an operator
resolves the conflict.

### Resolution

A check returns true, false or undefined. Rules expire exactly at their
`expires_at` second. Every required context pair must be present. Inherited
rules combine contexts along the path and take the earliest expiry.
Contradictory contexts make a path unusable. Cycles do not duplicate grants.
A negative inheritance edge blocks paths to that group whose contexts include
the block's requirements. Every player also inherits `default` unless blocked.

Rift compares applicable permission rules in this order.

1. An exact key wins, then the longest matching `something.*`, then `*`.
   `build.*` matches `build.place` and `build.region.copy`. It misses `build`.
2. More required context pairs win.
3. Direct user rules come first. Groups follow by descending weight, then
   shortest inheritance path, then alphabetical name. `default` comes last.
4. A denial wins a remaining tie.

Membership contributes an exact `group.NAME` permission. Use `in_group` for
a membership test independent of explicit permission grants. Prefix and suffix
selection compares priority first, then subject rank, then context count.
Metadata uses rank then context count. The primary group is the configured
group if it exists, else the heaviest direct global membership or `default`.
Setting a primary group alone grants no membership.

### Live contexts and access

Rift supplies `server` for the current backend, `group` for its managed
service group, and `dimension` and `gamemode` when reported by the backend.
A switch or disconnect clears world information. Explicit command contexts
replace live contexts. Use `global` alone to request an empty set. Custom
contexts and `world` can be supplied explicitly or evaluated by a consumer of
the compiled subject. To accept live custom values from selected backends,
configure [`permissions.report_contexts`](permissions-backends.md#report-custom-contexts).
A custom context array means **all** listed values.
`server`, `group`, `world`, `dimension` and `gamemode` each take a single value.

An access rule is keyed by the destination and checks the **current** server's
contexts. Initial login has no current backend. Put an entry grant on the
user globally or on the source server. A matching `deny` name or UUID always
refuses entry. A match in `allow`, any listed permission group, or the named
`permission` is sufficient. Omitting all three positive selectors leaves the
destination public. Setting `allow = {}` alone closes it. Network access
rules apply independently.

The queue reads `queue_priority.DESTINATION` and falls back to
`queue_priority`. The `rift.queue.bypass` and `rift.queue.bypass.DESTINATION`
grants allow bypass. To hide a player from public listings, set their
`rift.visible-to` metadata to a permission name such as `staff.see`.
That player and viewers with the grant can still see the player.

## Commands

Use `rift admin perms …` from the [operator CLI](admin.md), `perms …` in the
dashboard or `/perms …` in game. The following lines omit that prefix.
Replace `USER` with a name or UUID. The `user USER` operations for permissions,
parents, metadata and clearing also accept `group GROUP`.

```text
check USER KEY [key=value ...]
trace USER KEY [key=value ...]
meta USER [key=value ...]
compiled USER
user USER info
user USER permission set KEY [true|false] [key=value ...]
user USER permission settemp KEY true|false DURATION [key=value ...]
user USER permission unset KEY [key=value ...]
user USER parent add|deny|remove|set GROUP [key=value ...]
user USER parent addtemp GROUP DURATION [key=value ...]
user USER parent switchprimarygroup GROUP
user USER meta set KEY VALUE [key=value ...]
user USER meta settemp KEY VALUE DURATION [key=value ...]
user USER meta unset KEY [key=value ...]
user USER meta setprefix|setsuffix PRIORITY "TEXT" [key=value ...]
user USER meta settempprefix|settempsuffix PRIORITY "TEXT" DURATION [key=value ...]
user USER meta removeprefix|removesuffix PRIORITY [key=value ...]
user USER clear [key=value ...]

group GROUP create [WEIGHT [DISPLAY NAME]]
group GROUP setweight WEIGHT
group GROUP setdisplayname DISPLAY NAME
group GROUP listmembers [key=value ...]
group GROUP delete
track TRACK create [GROUP ...]
track TRACK append|remove GROUP
track TRACK insert GROUP POSITION
track TRACK clear|delete|info
user USER promote|demote TRACK [key=value ...]

listgroups
listtracks
search KEY
log [--since REVISION] [--actor NAME] [--limit N]
doctor
sweep
```

Use double quotes for text containing spaces. Durations accept seconds or
compound values like `1d2h30m`. Writes also accept `--duration 15m` or
`--expiry UNIX_SECONDS`. The `info` and `clear` actions also work after
`permission`, `parent` and `meta`. With no context arguments, `clear` affects
all contexts. Use `clear global` for global entries only. `parent set`
replaces memberships with the same contexts. A track's insert position
starts at one. Promotions move one direct membership on the selected track
and context set. Multiple matching memberships require manual cleanup.

Players need the verb-specific grant, for example `rift.perms.check`,
`rift.perms.group.create` or `rift.perms.user.permission.set`. A player
granting a positive permission or parent must also hold it in the target
contexts or have `rift.perms.escalate`. Treat broad edit grants and
`rift.perms.*` as administrative access. File import and export are restricted
to operators. The CLI and web API use the separate operator capability
`perms`.

## Persistence and interchange

A relative `file` path resolves beside the Lua config. Create its parent
directory first. A missing file starts empty. Validation never creates a
file. Runtime writes replace the file atomically with owner-only permissions.
Rift locks a sibling `.lock` file and verifies that the store still matches
the last version it loaded. A concurrent writer gets a busy or stale-store
error. Leave the lock file in place, run `rift admin reload` to read any
external edits, then retry the command. An invalid file, malformed import,
failed write or failed reload leaves the running store unchanged.

Use one live proxy per local store. Sharing a disk does not refresh another
process's in-memory decisions. In-memory edits without a `file` survive
configuration reloads and disappear on restart.

Lua definitions own their configured entries. Commands can add new grants
to configured subjects. Remove a configured entry in Lua before modifying
that entry with commands. Keep backups of both the Lua config and the store.
The last 128 changes include the revision, time, actor and command.
`doctor` reports expired nodes and missing groups. `sweep` deletes expired
runtime and imported nodes. Expiry itself requires no sweep.

Deleting a group removes its definition. Existing memberships, track entries
and access references remain inactive until a group of that name exists
again. Use `doctor` to find those references before reusing a group name.

Rift can exchange LuckPerms 5 JSON, optionally gzip-compressed. Place files
beside the configuration and use plain filenames.

```sh
./rift admin perms import luckperms.json.gz
./rift admin perms import revised.json --replace
./rift admin perms export snapshot.json.gz
```

Import expands alternative contexts and shorthand such as `kit.{a,b}`.
It skips expired entries and rejects unsupported patterns such as regular
expressions. `--replace` first removes the prior imported layer. Exports
require a new file, report skipped users without UUIDs and reject custom
multi-value requirements that LuckPerms cannot represent faithfully.

## Replicate permissions with Raft

On a [cluster](clustering.md) with `storage_path`, set
`cluster.permissions = true` on every peer and omit `permissions.file`.
Keep the same Lua permission definitions and access rules on all peers.
Their fingerprint forms part of the cluster identity. Changing that baseline
on reload is rejected. Use runtime commands for changes after bootstrap.

Configure users by UUID. The leader can also resolve an online player's
name on that proxy. Login aliases remain local and each replica rebinds
connected players after installing committed grants. Imports are parsed
once on the leader. Absolute deadlines are replicated with the data, so
keep peer clocks synchronized.

1. Use `rift admin cluster` to find the leader.
2. Submit one edit on that proxy. A queued reply reports the proposed
   revision. The previous revision stays active until a majority commits.
3. Use `rift admin perms log --limit 1` to verify the revision, actor and
   command before the next write. After a leadership change, check the
   committed log before retrying an unconfirmed proposal.

Each proposal contains the complete permissions image, including the audit
tail, up to 512 KiB. A peer restores its image from its Raft log or checkpoint.
After losing contact with a current majority, the proxy refuses new logins,
permission checks and edits until it is synchronized again. Operators can
still inspect the local snapshot, revision, log and diagnostics.

## Read the live store

Lua callbacks can load `local p = require("rift.permissions")` or use
`rift.permissions`. The optional server defaults to the callback's server.

```lua
p.check(player, "build.place", server) -- true, false or nil
p.has(player, "build.place", server)   -- false when undefined
p.in_group(player, "builder", server)
p.meta(player, "prefix", server)      -- empty string when absent
```

For `check` and `has`, a table in place of the server supplies the exact
contexts to evaluate. For example, `p.check(player, "build.place", {
server = "workshop", region = { "east", "south" } })` checks both regions.
The extra inspection methods return ordinary Lua tables.

| Method | Result |
| --- | --- |
| `p.groups()` | An array of group names, weights and display names |
| `p.track(name)` | An ordered array of group names |
| `p.compiled(player)`, `p.compiled_group(name)` | The resolved subject, including inherited rules, contexts, ranks and expirations |
| `p.nodes("user", player)`, `p.nodes("group", name)` | Direct nodes with their source, settings and optional expiration |
| `p.profile(player, server)` | Primary group, prefix, suffix and a `meta` map |
| `p.revision()` | Current local permission revision |

An unavailable subject or report returns `nil`. Inspection calls that return
full reports require a running callback.

The [HTTP API](http.md) exposes the full JSON snapshot at `GET /api/perms`
and accepts commands at `POST /api/command`. With explicit publish grants,
[messaging](messaging.md) clients can request `rift.perms.revision` with
`{}` or `rift.perms.subject.get` with `{"uuid":"name-or-uuid"}`. Compiled
subjects retain ranks, contexts and expiry times. For local checks, live
refreshes, command grants and offline behavior, see [Paper and Pumpkin
adapters](permissions-backends.md) and [the Java API](network-java.md).

Prometheus metrics under `rift_permissions_` report readiness, replication,
revision, aggregate store sizes, temporary and expired nodes, mutations,
file saves, imports and failures. These series contain no player labels.
Use `rift_permissions_ready` to distinguish a synchronized replica from one
whose last committed revision is only available for inspection.

The store supports 512 groups, 16,384 users, 8,192 nodes, 64 tracks with up
to 64 groups each and 256 access rules. Each selector list holds 32 entries.
A context set holds 32 pairs in 384 bytes. Keys and text fit 256 bytes.
Commands fit 1,024 bytes and 64 arguments. Compilation allows 1,024 paths
and 4,096 entries per subject. Oversized subjects fail closed. Store and
import files are limited to 16 MiB and the JSON parser's 327,680-node budget.
A single imported node can expand to at most 256 combinations.

## Edit permissions from Lua

`p.apply(arguments)` runs one [permission mutation](#commands) during a
callback. Supply an array of individual arguments, beginning with `user`,
`group`, `track` or `sweep`. Strings, booleans and integers are accepted.
Omit the `perms` prefix. Spaces, quotes and backslashes inside a string stay
part of that argument. Lua cannot run the import or export file commands.

```lua
local p = require("rift.permissions")

rift.command("daypass", function(player)
    local ok, result = pcall(p.apply, {
        "user", player.args, "permission", "set", "build.place", true,
        "--duration", "1d", "server=workshop",
    })
    if not ok then return { deny = tostring(result) } end
    if result.queued then return "Submitted revision " .. result.revision end
    return result.changed and "Day pass granted" or "Pass already active"
end)
```

Rift assigns an actor from the callback that initiated the operation.

* A joined player must have the same `rift.perms.*` grants required for the
  corresponding player command. The usual restrictions on granting a
  permission or group the actor lacks still apply.
* An operator running a Lua console command or HTTP route also needs the
  operator `perms` grant.
* Timers and [jobs](host-services.md#scheduled-jobs) declared in the
  configuration run with the configuration author's permission to edit.
  Treat their inputs as untrusted data.
* A timer registered during a callback inherits that caller. Outbound HTTP
  and lease completions do too. Each edit rechecks the operator's grants
  or the original player session and current server. Disconnecting and
  reconnecting cannot authorize a pending operation. Anonymous callbacks
  and configuration loading cannot edit permissions.

Each event allows 64 attempts. Errors raise a Lua error that `pcall` can
catch. A successful call returns `revision`, `changed` and `queued`.
Unchanged rules keep their revision. A local change commits before the
call returns. For [replicated permissions](#replicate-permissions-with-raft),
`queued = true` means the leader accepted a proposal. Wait for its
revision to commit before issuing another change. The permission log
records the submitted arguments with an actor such as `lua:player:…`,
`lua:operator:…`, `lua:job:…` or `lua:timer`. Job labels retain the first
56 bytes of the name.
