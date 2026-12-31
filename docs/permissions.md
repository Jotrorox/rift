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
Define static groups in either `permissions.groups` or `extensions.groups`.
Use one table for the whole configuration. Each entry has a `kind` and
optional `contexts` and `expires_at` (Unix seconds).
A permission uses `key` and a boolean `value`. An inheritance edge uses
`group` and a boolean `value`. Metadata uses `key` and a string or integer
`value`. Prefixes and suffixes use `text` and an optional integer `priority`
which defaults to the group's weight or zero for a user.

Names and permission keys are case-insensitive. UUIDs accept either 32 hex
digits or the usual dashed form. A standalone file or database remembers
the name and UUID seen at login, even for a player with no direct grants.
After a restart, grants to a known offline name still target that UUID.
A grant to an unknown name binds on first login. A later name change follows
that UUID. If the UUID and the unbound name already have conflicting grants,
login fails until an operator resolves the conflict.
Lua entries under a known name and its UUID can coexist when their node
slots are disjoint and at most one entry sets a primary group.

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
The same allowlist can be written as `permissions.contexts.external`.
A custom context array means **all** listed values.
`server`, `group`, `world`, `dimension` and `gamemode` each take a single value.

Context keys accept ASCII letters, digits, periods, underscores, hyphens
and colons. A key uses 1–64 bytes. A value uses 1–256 UTF-8 bytes and
may include spaces. Controls, semicolons and equals signs are invalid.
Rift lowercases ASCII letters in keys and values. Quote a complete pair
with spaces in a command, as in `perms check Alex dock.enter "game:zone=North Shore"`.
Lua accepts `contexts = { ["game:zone"] = "North Shore" }`.
Before upgrading an older Gyr store, replace any semicolons or Unicode
control characters in context values. The previous validator accepted
some of these characters.

An access rule is keyed by the destination and checks the **current** server's
contexts. Initial login has no current backend. Put an entry grant on the
user globally or on the source server. A matching `deny` name or UUID always
refuses entry. A match in `allow`, any listed permission group, or the named
`permission` is sufficient. Omitting all three positive selectors leaves the
destination public. Setting `allow = {}` alone closes it. You can also put
these rules under `network.access`. Define each destination in only one
of the two tables. A managed group's rules apply to its members in addition
to any individual destination rules.

A managed group in development mode also requires `rift.group.NAME.dev`
for normal entry, including direct routes to a member. Set
`network.server_permission` to require a specific grant for
`/server DESTINATION`. The privileged `/server DESTINATION PLAYER`
form requires `rift.command.server.others` even when targeting yourself.
It bypasses normal destination access and the development gate. The
backend must still be available and transfer hooks can reject the move.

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
user USER permission unsettemp KEY [key=value ...]
user USER permission check KEY [key=value ...]
user USER parent add|deny|remove|set GROUP [key=value ...]
user USER parent addtemp GROUP DURATION [key=value ...]
user USER parent removetemp GROUP [key=value ...]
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
group GROUP setdisplayname [DISPLAY NAME]
group GROUP listmembers [key=value ...]
group GROUP delete
track TRACK create [GROUP ...]
track TRACK append|remove GROUP
track TRACK insert GROUP POSITION
track TRACK clear|delete|info
user USER promote|demote TRACK [key=value ...]

listgroups
listtracks
search KEY_OR_PATTERN
bulk [all|users|groups] FILTERS ACTIONS [--dry-run]
registered
backends
sync
log [--since REVISION] [--actor NAME] [--subject SUBJECT] [--limit N]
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

`user USER info` shows the primary group, current contexts, active groups,
resolved prefix and suffix, and the user's direct nodes. `listgroups`
orders groups by descending weight, then by name. Omit the display name
in `setdisplayname` to clear it.

Players need the verb-specific grant, for example `rift.perms.check`,
`rift.perms.group.create` or `rift.perms.user.permission.set`. A player
granting a positive permission or parent must also hold it in the target
contexts or have `rift.perms.escalate`. Missing context keys take their
values from the actor's current contexts. Explicit destination values
take precedence. Treat broad edit grants and
`rift.perms.*` as administrative access. File import and export are restricted
to operators. The CLI and web API use the separate operator capability
`perms`.

### Bulk edits

The first command previews a move of the workshop's stored build grants
to a new destination and removes their expiration in the preview. Check the
results before running the second command to apply the edit.

```sh
./rift admin perms bulk users kind permission source store key 'build.%' context server=workshop set-context server=studio permanent --dry-run
./rift admin perms bulk users kind permission source store key 'build.%' context server=workshop set-context server=studio permanent
```

Filters are combined. An omitted filter matches everything. Use
`subject user:NAME` or `subject group:NAME` for one subject. The remaining
filters are `kind KIND`, `key PATTERN`, `value TEXT`, `source SOURCE` and
`context KEY=VALUE`. Sources include `config`, `store`, `import` and
`plugin:NAME`. Patterns match the entire key, ignoring ASCII case. A `%`
matches any number of characters, `_` matches one, and `\` escapes the
next character. Prefix and suffix keys are their priorities. Repeated
`context` filters describe the **exact** context set. Use `context global`
for the empty set.

Actions include `delete`, `set-value true|false` on permission or inheritance
nodes, `set-context KEY=VALUE`, `set-context global`, `set-source SOURCE`,
`set-expiry DURATION` and `permanent`. Repeating `set-context` supplies the
whole replacement set. A moved node replaces a runtime node occupying its
destination. A configured node anywhere in the edit blocks the entire
transaction. The JSON preview lists before and after values. Moving to a
new slot can remove one node and add another, so the count can exceed the
number of selected slots.

`registered` shows each backend's advertised nodes, defaults and descriptions.
In-game tab completion also uses those nodes. It suggests only authorized
verbs, limits player suggestions to visible names and returns at most 100
candidates for a single request.
`backends` shows announced revisions, client versions and recent activity.
`doctor` includes stale clients. Use `sync` to request a refresh even if the
permission revision has stayed the same.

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
that entry with commands. Removing a Lua group definition clears its Lua
rules. A stored membership, primary group, track entry or direct grant keeps
the group itself available. Reloading a changed policy records a system
edit before publication. An identical reload or restart keeps the revision.

The snapshot carries the latest 128 changes for quick inspection and live
delivery. `perms log` and `GET /api/perms/audit` also read the archive.
Rift archives full before and after values for large edits and moves older
records into compressed pages as history grows. The database copy command
includes those pages. With `permissions.file = "permissions.json"`, back up
`permissions.json.audit` alongside `permissions.json` and the Lua config.
The archive appears when first needed. Keep enough free space for growing
history. Upgrades preserve the entries available in an older store, including
any pre-existing truncation flags.

`doctor` reports expired nodes, missing groups, groups with no active
memberships or track entries, and extension commands whose permissions
are neither registered nor covered by active positive grants.
For local stores, `rift check` and startup also warn about Lua commands that
have no matching grant. The warning identifies the command and omits the
permission value. A replicated store learns its runtime grants during
log replay, so use `doctor` after quorum is ready.

An expired grant stops working immediately. A background sweep removes
expired runtime and imported nodes every 60 seconds by default. Set
`permissions.sweep_interval_ms` from 1,000 through 86,400,000 to change
the interval. Replicated stores sweep on the leader. A sweep that removes
nodes produces a change with actor `system` and reason `expired`. Use
`sweep` to clean up immediately. Configured entries remain owned by Lua.

Deleting a group removes its definition. Existing memberships, track entries
and access references remain inactive until a group of that name exists
again. Use `doctor` to find those references before reusing a group name.

### LuckPerms exchange

Rift can exchange LuckPerms 5 JSON, optionally gzip-compressed. Place files
beside the configuration and use plain filenames.

> **Use strict export before loading a file into native LuckPerms.**
> Rift requires every value of a custom context key. LuckPerms accepts any
> one of those values. Loading an extended export into a reader that ignores
> Rift's marker can broaden access. Strict export rejects such nodes
> before writing a file.

```sh
./rift admin perms import luckperms.json.gz
./rift admin perms import revised.json --replace
./rift admin perms export for-luckperms.json.gz --strict
./rift admin perms export rift-roundtrip.json.gz
```

Import expands alternative contexts and shorthand such as `kit.{a,b}`.
Rift skips expired entries, regex grants (`regex_permission` or `R=…`),
users with invalid UUIDs, groups and tracks with invalid names, and
group-only weights and display names on users. Standalone stores remember
valid usernames even for users without direct nodes. A bad username leaves
the user's grants attached to the UUID. The command reports the skip count
and up to 20 examples. The HTTP response includes a `skipped` array with
`subject`, `key` and `reason` for each entry. An empty key means the whole
subject was skipped. If the diagnostics reach 16 MiB, `skipped_truncated`
is true and `skipped_count` gives the total.

An import applies in one revision. Repeating an unchanged import keeps
the current revision. `--replace` removes prior imports in the same edit.
Malformed documents, active regex denials, conflicts with Lua-owned rules
and store limits reject the entire edit. Rift also refuses a replacement
that skips unsupported entries and supplies no usable nodes or tracks.
File exports require a new filename and report skipped users without UUIDs.
By default, Rift writes every required context value into the JSON array.
A node requiring both zones carries `"context":{"game:zone":["dock","pier"]}`
and `"riftContextMode":"all"`. The document carries a `riftWarning` and the
command reports how many nodes need the extension. Re-importing the file in
Rift restores each requirement as one node. Unmarked LuckPerms arrays still
expand to alternatives. The HTTP equivalent of `--strict` is
`GET /api/perms/export?strict=true`. A conflicting node returns HTTP 409.

## Replicate permissions with Raft

On a [cluster](clustering.md) with `storage_path`, set
`cluster.permissions = true` on every peer and omit `permissions.file`.
With SQL enabled, set `database.permissions = false` so Raft owns permission
writes. All founders must start with the same Lua definitions and access
rules. Configure users by UUID. An edit may also name a player currently
online on an authenticated peer. Login aliases remain local and each replica
rebinds connected players after installing committed grants.

Submit an edit to any serving proxy. The receiving proxy checks the caller's
grants, parses imports locally and forwards the validated result to the
current leader. Only the committed revision becomes visible. Admin commands,
HTTP writes and backend requests wait for local application before reporting
success. In-game commands and component calls also wait for commitment.
Concurrent edits are serialized. A stale `if_revision` returns a
conflict. Checkpoints retain receipts for the last 128 permission commits
so a follower catching up can identify its own edit. After a timeout or
a change of leader, check
`rift admin perms log --limit 1` before retrying an unconfirmed operation.
Synchronous Lua callbacks can return a queued result.

Reloading changed Lua rules replaces the configured layer and preserves
operator and imported grants. Conflicting definitions reject the reload.
The committed permission log records the update as `system:config`. With
separate configuration files, keep the same rules on disk across peers.
An unchanged reload leaves the committed policy in place.
If a shared deployment requires a restart, the old grants remain active
until a leader running the new configuration commits the updated policy.
During the rollout, permission edits must fit both the active policy and
the staged grants and limits. A rejected deployment leaves the staged
policy in place. A later committed deployment replaces it.

`cluster configuration` shows `pending_permissions` while the committed
grants differ from the deployment. A restarted peer reports `ready = false`
until the grants catch up. If an older checkpoint contains conflicting
grants, `failed` and `reload_error` identify the problem. Remove the
conflicting grants or deploy a compatible policy. Rift retries activation
after the permission revision changes.

During a rolling upgrade, peers retain the previous wire limits for
compatible policies until every allocated voter and learner supports
larger permission images. An offline allocation delays activation.
Wait for feature bit `128` in the cluster state before increasing limits,
using longer metadata or adding namespaced contexts on a replicated store.
A configuration that already exceeds an older binary's limits requires
upgraded founders.

A proposal carries the permission data, access rules, limits and audit tail.
The encoded image and its uncompressed JSON must each fit below 16 MiB.
Large images travel in chunks and become visible together. A peer restores
the last complete image from its Raft log or checkpoint. Peers use absolute
expiry times, so keep their clocks synchronized. Each member archives its
committed edits under `cluster.storage_path`. Keep the whole directory
when backing up a stopped member. The cursor in `permissions.audit.cursor`
selects `permissions.audit` or `permissions.audit.1`. Cluster initialization,
offline recovery and portable backups preserve the source's archived changes.

A new or returning voter or learner may install a checkpoint that skips
older revisions or includes only part of a large edit. It requests the
complete archive from a serving member over the authenticated cluster
connection. It checks the committed permission image, copies the archive
in 128 KiB blocks and verifies the revisions before switching files.
Edits can continue during the transfer. Allow disk space for both files.
If the source disconnects, the peer retries. History that no surviving
member retained cannot be reconstructed from current grants.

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
| `p.track(name)` | An ordered array of group names with track methods, or `nil` for an unknown track |
| `p.meta(player, contexts)` | Primary group, prefix, suffix and a `meta` map for explicit contexts. Omit the table for the player's current contexts |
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

The store supports 65,536 groups including `default`, 131,072 user slots,
131,072 direct nodes across the store, 4,096 tracks with up to 64 groups
each, and 256 access rules. Replication reserves one user slot per possible
local connection to bind logins after each install. Each access selector
list holds 32 entries. The external context allowlist holds 64 keys.

A direct node can require 256 distinct context pairs. A compiled rule
retains the combined requirements of all edges along its path. Live checks
and explicit traces accept up to 517 pairs, enough for two reports and the
five reserved keys. Permission and metadata keys, prefixes, suffixes and
display names use up to 256 UTF-8 bytes.
Metadata values use up to 1,024 bytes. Commands fit 1,024 bytes and 64
arguments. Use a typed HTTP change or Lua configuration for a larger node.
Compilation allows 65,536 paths and 65,536 entries per subject, including
effective group memberships such as `default`. Oversized subjects fail
closed. A store and a compiled subject each have a 256 MiB budget for
pooled key, context and text bytes. Inspections that repeat a shared
inherited context across many rules reject reports over 256 MiB of
context data. A local permission check can still use the shared data.
Store files are limited to 16 MiB. LuckPerms imports allow 32 MiB for HTTP uploads
and 256 MiB for local files and decompressed JSON. The JSON parser allows
1,572,864 nodes. A single imported node can expand to at most 256 combinations.

Set positive integer limits in `permissions.limits` to bound individual
subjects or the whole store. For example, `limits = {user_nodes = 128,
parents = 8, batch = 32}` limits each user to 128 direct nodes, limits
each user or group to eight direct inheritance nodes, and allows 32
subjects per backend batch. A lower limit that conflicts with existing
records rejects the reload and leaves the current configuration active.

| Key | Maximum | Default |
| --- | ---: | ---: |
| `groups`, including `default` | 65536 | 65536 |
| `group_nodes`, `user_nodes`, `parents` per subject | 65536 | 65536 |
| `tracks` | 4096 | 4096 |
| `contexts` per node | 256 | 256 |
| `compiled_entries` per compiled subject | 65536 | 65536 |
| `batch` subjects per backend request | 256 | 16 |

## HTTP resources

All paths below start with `/api/perms/`. Use an unscoped operator. On the
web listener, `perms` allows reads and POST traces. `config` allows reads and
writes. The local admin listener uses `perms` for both. Witnesses cannot
serve these requests. On a witness, use the local `rift admin perms`
snapshot to check the replicated revision. Permission changes require a
serving peer.

Send JSON objects up to 1 MiB, except for LuckPerms imports. GET resources
also accept HEAD. Filters on `users`, `search` and `audit` accept `limit` from 1 to 1000
with a default of 100.

| Path | Methods and parameters |
| --- | --- |
| `revision`, `registered`, `backends` | GET for the revision and resync counter, advertised defaults or backend inventory |
| `users` | GET with optional `q` and `group` |
| `users/ID` | GET, or PATCH with `primary_group` as a group name or `null` |
| `users/ID/compiled` | GET with optional context pairs such as `?server=lobby&region=hill&region=park` |
| `groups` | GET, or POST with `name`, optional `weight` and `display_name` |
| `groups/NAME` | GET, PATCH with `weight` or `display_name`, or DELETE |
| `users/ID/nodes`, `groups/NAME/nodes` | GET, PUT a node, or DELETE all direct nodes, optionally restricted to an exact `contexts` object |
| `users/ID/nodes/SLOT`, `groups/NAME/nodes/SLOT` | GET, PUT a replacement node or DELETE. URL-encode the returned `id` as one path segment |
| `tracks`, `tracks/NAME` | GET either. PUT `{"groups":["default","helper"]}` or DELETE a named track |
| `tracks/NAME/promote`, `tracks/NAME/demote` | POST with `user` and optional `contexts` |
| `search` | GET with exact `node`, pattern `like`, `kind`, `subjects` or `source` |
| `audit` | GET with optional exclusive `since` revision, `actor` or `subject` such as `user:Alice` |
| `trace` | POST with `user`, `node` and optional `contexts` to see the decision, winner and rejected candidates |
| `apply`, `bulk` | POST a [typed change](#typed-changes) or a bulk filter and patch |
| `sync` | POST `{}` to request a cache refresh |
| `import` | POST LuckPerms JSON or gzip up to 32 MiB (256 MiB decompressed). Add `?replace=true` to replace previous imports |
| `export` | GET [LuckPerms JSON](#luckperms-exchange). Use `?strict=true` for native LuckPerms. Add `&gzip=true` for gzip |

Treat the returned slot ID as opaque. Long context sets use a stable
`sha256:` ID so the URL fits even when the node spans many kilobytes.

Audit results are in revision order. With no `since`, the API returns the
latest matching page. To read all changes from the start, request
`GET /api/perms/audit?since=0&limit=1000`, then use the last returned event's
revision as `since` until the events array is empty. A page may end early
after a large event. The API keeps all operations in that event together.
If the response includes `"history_pending": true`, this peer has a gap
after a checkpoint. Available events may omit earlier edits or detail.
Wait for the flag to disappear or use a peer with complete history before
advancing a saved `since` revision.
The command `perms log --since 0 --limit 1000` supports the same forward
pagination for command summaries. Without `--since` it lists newest first.

### Typed changes

`POST /api/perms/apply` accepts a `change` plus an optional audit `reason`
and `dry_run` flag. HTTP always uses the authenticated operator. A batch
applies one to 256 operations in order as one transaction. Operations can
refer to subjects created earlier in the batch. Authorization uses the
committed grants throughout. Nested batches are invalid.

```json
{
  "reason": "Open the workshop",
  "dry_run": true,
  "change": {
    "op": "batch",
    "changes": [
      {"op": "create_group", "name": "apprentice", "weight": 5},
      {"op": "set_node", "subject": {"group": "apprentice"},
       "node": {"kind": "permission", "key": "workshop.enter", "value": true}},
      {"op": "set_node", "subject": {"user": "Alice"},
       "node": {"kind": "inherit", "group": "apprentice", "value": true}}
    ]
  }
}
```

A `subject` contains exactly one `user` or `group`. A node has the same
fields as the configured [node entries](#configure-the-store). Runtime
nodes default to `source: "store"`. Use absolute Unix seconds for
`expires_at`. The table lists the fields alongside `op`.

| Operation | Fields |
| --- | --- |
| `set_node` | `subject`, `node` |
| `unset_node` | `subject`, `kind`, `key`, optional `contexts` |
| `clear_subject` | `subject`, optional exact `contexts` |
| `create_group` | `name`, optional `weight` and `display_name` |
| `delete_group`, `delete_track` | `name` |
| `set_weight`, `set_display_name` | `group`, then `weight` or `display_name` |
| `set_primary_group` | `user`, `group` or `null` to clear |
| `set_track` | `name`, ordered `groups` |
| `promote`, `demote` | `user`, `track`, optional `contexts` |
| `bulk` | `filter`, `patch` |
| `batch` | `changes` |

When acting for a player, each operation needs its corresponding command
grant. Setting an expiring permission, inheritance or metadata node uses
`permission.settemp`, `parent.addtemp` or `meta.settemp` under the
`rift.perms.user.` or `rift.perms.group.` prefix. Typed prefix and suffix
writes always use `meta.setprefix` and `meta.setsuffix`. Replacing a track
uses `rift.perms.track.edit`. Rift checks each operation in a batch against
the grants the player held before the batch began.

`POST /api/perms/bulk` accepts the following shorter form.

```json
{
  "dry_run": true,
  "filter": {"subjects": "users", "kind": "permission", "key_like": "build.%",
             "source": "store", "contexts": {"server": "workshop"}},
  "patch": {"contexts": {"server": "studio"}, "permanent": true}
}
```

Filters accept `subjects`, `subject`, `kind`, `key_like`, `value` as text,
`source` and `contexts`. Patch fields are `delete`, boolean `value`,
`contexts`, `expires_at`, `permanent` and `source`. Unknown fields fail the
request. The preview gives the current `revision`, `count` and a list of
`ops`. Pass that revision number as `if_revision` on an apply or bulk write to get
HTTP 409 if another edit landed since the preview. A write returns `revision`, `changed`, an integer `ops` count,
`changed_users`, `changed_groups` and `queued`. Confirmed HTTP and backend
writes report `queued = false`. A no-op keeps the revision unchanged.

### Messaging and change delivery

The [messaging API](messaging.md) uses the following `rift.perms.` subjects.
Grant the exact publish subject for each write, handshake or registration.
A wildcard read grant alone cannot invoke those operations.

| Subject suffix | Request |
| --- | --- |
| `revision` | `{}` for the number, or `{"watch":true}` for `revision`, next expiration (`expires`), process start (`started`), `resync` counter and `peer` name |
| `hello` | `server`, `client_version` and last seen `revision`. Returns protocol version, limits, allowed external contexts and time |
| `register` | `permissions` array of `node`, `default`, optional `description` and `plugin`. Set `append: true` to update only the named entries |
| `subject.get`, `subject.batch` | `uuid` for a single compiled subject or `uuids` up to the advertised batch limit. The batch subject wraps the array with its revision |
| `group.get`, `groups.get` | `name` for one compiled group. Use `{}` for the directory, or `typed: true` for direct group records. Pass up to 64 `names` to include `permissions: true` |
| `apply` | Same body as the HTTP typed request, plus the optional player `actor` UUID |
| `command` | `line` or `args`, with the optional player UUID in `actor` or `actor_uuid` |
| `context` | A [live context report](permissions-backends.md#report-custom-contexts) |
| `sync` | `{}` from a principal with `control` |

A `server.NAME` principal can act only for a currently joined player on
that backend. Omit the actor only for an explicitly trusted `control`
principal. For a tokenized command, send the arguments after `/perms` as
an array of strings. Its reply includes a Minecraft text `component`
along with `accepted`, `revision` and `text`. A command denial sets
`accepted` to false. An invalid actor fails the entire request.
Registrations describe backend defaults for discovery. They grant no
permissions. A replacement is atomic and limited to 4096 entries per
principal and 8192 in total. Both inventory and registration are local to a
running proxy.

With subscribe grants, `rift.perms.update` delivers live changes and
`rift.perms.changes` retains them for pull and acknowledgement. Each peer
keeps its own change journal. Use `messaging.changes_path` to choose the
file or set it to `false` for memory only. A change includes `revision`,
`at`, `actor`, optional `reason`, affected `groups` and `changed` users,
and `ops` with `before` and `after` values. A large change can set
`ops_truncated` or `subjects_truncated`. Request the complete edit from
`GET /api/perms/audit` or refetch the current store views when detail is
incomplete. `rift.perms.update.UUID` carries the refreshed
compiled subject for a changed undashed UUID and primes listening clients
before the proxy forwards a backend login. The subject includes a nested
`watch` object. Reuse a pre-login snapshot only on the same connection
when the UUID, revision and complete watch match. Otherwise fetch a
fresh subject. `rift.perms.update.resync`
announces a forced refresh with the current revision and resync counter.

## Edit permissions from Lua

Use a subject handle for named methods, a [typed change](#typed-changes)
for a batch, or a command array for an existing operator command.
All three paths check the caller and share one write budget.

### Subject methods

Obtain handles during a callback. Each method resolves the subject against
the current store. The following example assumes a group named `helper`.

```lua
local p = require("rift.permissions")
local user = p.user("Alice")
user:add_parent("helper", { expires_in = 86400, reason = "Trial day" })
user:set("build.place", true, { contexts = { server = "workshop" } })
local grant = user:nodes()
user:unset("build.place", { server = "workshop" })

local ranks = p.track("ranks", true)
ranks:set({ "default", "helper" })
```

| Handle | Methods |
| --- | --- |
| `p.user(id)` and `p.group(name)` | `:set(key, boolean)`, `:unset(key)`, `:add_parent(group)`, `:remove_parent(group)`, `:set_prefix(priority, text)`, `:set_suffix(priority, text)`, `:unset_prefix(priority)`, `:unset_suffix(priority)`, `:set_meta(key, value)`, `:unset_meta(key)`, `:clear()`, `:nodes()` |
| User | `:set_primary_group(name)`, with `nil` to clear |
| Group | `:create({weight=10, display_name="Helper"})`, `:exists()`, `:set_weight(number)`, `:set_display_name(text)`, `:delete()` |
| Track | `:set(group_names)`, `:promote(user)`, `:demote(user)`, `:groups()` |

Pass `true` as the second argument to `p.track` to get an empty handle for
an unknown track. Only `:set` writes its definition. Use `:groups()` to
refresh the list after an edit.

Node writes take an optional final table with `contexts` and `reason`.
When setting a node, supply either `expires_in` in seconds or an absolute
`expires_at`. An unset, clear, promotion or demotion also accepts a bare
context table. Calling `:clear()` selects all contexts and `:clear({})`
selects global entries.

### Typed edits and command arrays

`p.apply({change = operation, reason = "..."})` accepts typed operations
and atomic batches. The callback supplies the actor automatically.

`p.apply(arguments)` runs one [permission mutation](#commands) during a
callback. Supply an array of individual arguments, beginning with `user`,
`group`, `track` or `sweep`. Strings, booleans and integers are accepted.
Omit the `perms` prefix. Spaces, quotes and backslashes inside a string stay
part of that argument. Lua cannot run the import or export file commands.
Enable [player hooks](lua.md#hooks) to register the `/daypass` command.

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
* An operator running a Lua console command or HTTP route needs `config` on
  the web listener or `perms` on the local admin listener to edit permissions.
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
`queued = true` means this proxy submitted a proposal. Check the committed
revision and audit entry before relying on the change. The permission log
records the submitted arguments with an actor such as `lua:player:…`,
`lua:operator:…`, `lua:job:…` or `lua:timer`. Job labels retain the first
56 bytes of the name.

## Observe changes and provide custom contexts

Register callbacks while loading the configuration. The `region` provider
requires [player hooks](lua.md#hooks).

```lua
local p = require("rift.permissions")
p.contexts.provide("region", function(player)
    if player.server == "workshop" then return {"east", "hill"} end
end)
p.on_change(function(change)
    if change.kind == "permission" and change.key == "workshop.enter" then
        print(change.revision, change.actor, change.subject, change.key)
    end
end)
```

Up to 16 custom providers run at join and on backend switches before the
corresponding player hooks. Each receives `name`, `uuid` and `server` and
returns a string, a list of strings or `nil`. Built-in context keys are
reserved. Results belong to the current session and backend. A successful
reload discards old values and reevaluates providers for joined players.

`on_change` runs after a commit with the revision, time (`at`), actor,
optional reason, subject such as `group:helper`, kind, key and before/after
values. A missing side is `nil`. A callback can use `p.apply` with the
configuration author's privileges. Those edits are audited as
`lua:permission_change` and do not recursively invoke the handler.
Rift queues up to 256 notifications with up to 64 per commit. Use the
durable change stream for independent consumers. You can also supply
`context_providers` and `on_permission_change` in the configuration table
or under `extensions`.
