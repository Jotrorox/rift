# Messaging subjects

Use a [REQUEST](messaging.md#wire-protocol) with a JSON object. The first
MESSAGE reply contains `{"ok":true,"data":…}` on success. A boolean `false`
in `data` is a valid result, for example when a player is offline. Invalid
arguments or unavailable operations return `{"ok":false,"error":"…"}`.
[Permission requests](permissions.md#messaging-and-change-delivery) also
provide a machine-readable error code. A missing grant produces protocol
ERROR 1 before the service sees the request.

Most requests accept up to 16 KiB, within `messaging.max_payload_bytes`.
Permission requests and `-json` player actions can use the configured broker
limit. Replies must fit that limit. Use a smaller page or batch when a
result is too large. Manual PUBLISH and PUBLISH_ACK to a built-in service
require a permitted reply inbox, except for `rift.server.state`,
`rift.perms.context` and `rift.perms.register`. A one-way publication to
one of those three services has no JSON reply.

## Grants and routing

The broker derives authority from the [login](bus-logins.md). A request
body cannot select a different principal. Every external request needs a
matching publish grant, with the following additional conditions.

| Subjects | Additional conditions |
| --- | --- |
| `rift.network.servers`, `players`, `player` | None. These return privileged directory information, including hidden players |
| `rift.network.connect` | A `server.NAME` login can move its own players. A principal with `players = true` can move any player |
| `rift.players.*` | `players = true`. History and language operations also require literal subject grants |
| `rift.control.*` | `control = true`, including for status |
| `rift.server.state` | Literal grant plus the matching `server.NAME` identity or a control principal |
| `rift.perms.revision`, `subject.get`, `subject.batch`, `groups.get`, `group.get` | A matching grant is sufficient. The subject prefix for each is `rift.perms.` |
| `rift.perms.hello`, `register`, `command`, `apply` | Literal grant plus backend identity or control. Player actions also check the actor and the specific permission |
| `rift.perms.context` | Literal grant and matching backend identity |
| `rift.perms.sync` | Literal grant and control |

Any subscription whose pattern could match `rift.control`, `rift.players`,
`rift.network`, `rift.perms`, `rift.node`, `rift.server` or their children
requires `control = true` in addition to the subscribe grant. Exceptions
are `rift.perms.update`, its children and the exact `rift.perms.changes`
filter. For example, `rift.perms.update.>` is allowed with just a matching
grant, while `rift.perms.>` also requires control. Subscribing to
`rift.events.>` needs a grant. External publishers cannot manufacture events,
node messages, permission updates or server reports for other identities.

The receiving proxy handles built-in requests. It uses its cluster
directory to route player actions to the connection owner, including a
session identifier and process epoch to reject stale deliveries after a
reconnect. For a remote player, the owner checks the current backend again
before a backend-directed move or context report. For an actor-dependent
permission action the receiving peer asks the owner to confirm the session
and its current contexts before checking grants. If the owner cannot
confirm, the request fails. With [replicated
permissions](permissions.md#replicate-permissions-with-raft), send edits
to the leader.

## Player API

Use the prefix `rift.players.` with each operation. A `target` can be a
username, a dashed or compact UUID or a decimal connection ID as a string.
Names take precedence over decimal IDs. For an unambiguous live session,
replace `target` with a positive numeric `connection_id`. The same form works
in place of `player` on the network API. A session ID is meaningful only
while the connection is live.

Use a group alias such as `arena` to include all its instances in a
`server` filter. Use the current numbered name, such as `arena-5`, to
select a single instance. Retired instance names no longer resolve.

| Operation | Request fields | Reply data |
| --- | --- | --- |
| `list` | Optional `server`, `prefix`, `offset` and `limit` | Online player rows |
| `get` | `target` or `connection_id` | One row or `null` |
| `names` | Same filters as `list` | Sorted usernames |
| `message`, `action-bar` | `target` and `text` | Whether the message was queued |
| `title` | `target` and at least one of `title` or `subtitle`. Optional `fade_in`, `stay`, `fade_out` | Whether title packets were queued |
| `kick` | `target` and `reason` | Whether the disconnect was queued |
| `transfer` | `target` and `server` | Whether a move was queued |
| `broadcast` | `text` and optional `server` | Number of local or remote recipients queued |
| `message-json`, `action-bar-json`, `title-json`, `kick-json`, `broadcast-json` | Same fields with rich components | Same result as the corresponding plain operation |
| `lookup` | `target` by username or UUID | [Historical player record](database.md) or `null` |
| `search` | Optional `prefix` and `limit` from 1 to 100, default 20 | Matching historical records |
| `set_language` | `target` and `language`, a language tag or `null` | Whether the stored preference changed successfully |

Grant `rift.players.lookup`, `rift.players.search` and
`rift.players.set_language` individually. A broad player wildcard alone
cannot read historical addresses or write preferences.

An online player row looks like this.

```json
{
  "connection_id": 7,
  "name": "Alice",
  "uuid": "8bd78536-666b-4df2-90e9-596c490aebfa",
  "server": "arena-2",
  "peer": "east",
  "protocol": 774,
  "locale": "en_us",
  "listed": false,
  "visible_to": "staff.see"
}
```

`peer` is `null` outside a cluster. `locale` is the last client-reported
locale, or `null` before settings arrive. A stored language preference
overrides it for rendering. The directory includes restricted players.
The connection owner evaluates the target's current visibility, including
region and other local contexts, and shares the result with its peers.
Show public entries (`listed = true`) to everyone. For other rows, require
the viewer to have the permission named by `visible_to`. If `listed` is
false and `visible_to` is null, keep the player hidden until the owner
can resolve the rule again.

### Filters and text

The server filter accepts a server or a service group, ignoring ASCII case.
A group includes all its instances. An unknown name fails the request.
Omitting the filter includes all servers. Never pass an empty or malformed
filter to mean all servers. A prefix matches the start of the username
case-sensitively. Offsets are zero-based and counts must be positive.

Plain text is literal, even when it begins with `mini:` or `json:`. The
limit is 2,048 UTF-8 bytes per field. A rich component can be an embedded
object or array, or a string containing a serialized component. It must fit
32,768 bytes. [Styled text](text.md) works in the component form, including
`{"mini":"<gold>Welcome"}`. Title durations are integer ticks from 0 to
1,200. Defaults are 10, 70 and 20 ticks respectively.

For example, send this body to `rift.players.title-json`.

```json
{
  "target": "Alice",
  "title": {"text": "Ready", "bold": true},
  "subtitle": {"mini": "<green>Match starts soon"},
  "stay": 60
}
```

For a single player, a remote request waits for the connection owner
to accept the action into its queue. A refusal or missing acknowledgement
returns `false`. Rift waits up to four seconds, or less if the request has
a shorter timeout. Broadcasts count matching players on peers that accept
the outgoing publication. Delivery can still fail if a player leaves, a
peer disconnects or a transfer hook refuses the destination. Moves use the
normal access, availability and capacity checks.

## Network API

The [backend preset](bus-logins.md#backend-preset) includes all four
requests. The [Java network client](network-java.md) uses these subjects.

| Subject | Request | Reply data |
| --- | --- | --- |
| `rift.network.servers` | Optional `server`, `offset`, `limit` | Server rows sorted by name |
| `rift.network.players` | As for `rift.players.list` | Online player rows |
| `rift.network.player` | `player` or `connection_id` | A player row or `null` |
| `rift.network.connect` | `player` and either `server` or `group` | Whether a transfer was queued |

`server` can name either a backend or a service group. `group` accepts only
a service group. Its normal balancing policy chooses the instance.
A login named `server.arena` can act for players on the actual `arena`
instance. It cannot act for players on `arena-2` solely because both belong
to the same group.

Server rows carry `name`, `group` or `null`, `state` (`running`, `draining` or
`offline`), `service_state`, `properties`, `self_draining`,
`operator_draining`, `players` and `max_players`. Zero capacity means no
known limit. The directory omits unregistered and stopped managed
instances. A known group with no running instances yields an empty array.

Configuration Lua can send network requests with `rift.publish` and a
reply inbox. A one-way `rift.network.connect` is also supported for local
callers. A component needs its bus import. If its import list is restricted,
`network.player`, `network.players` and `network.connect` additionally require
`players.get`, `players.list` and `players.transfer` respectively.

## Server state

A game can report its current phase, selected properties and whether it
wants to drain. Send a request to `rift.server.state`, for example

```json
{"state":"LOBBY","properties":{"map":"Harbor","round":"4"},"draining":false}
```

A `server.NAME` principal implicitly targets its own registered backend.
An explicit `server` must match it exactly. A control principal without that
prefix, a configuration script or an active component using `bus.publish`
must supply `server` for a local backend. The component's publish import
permits reports for any registered local backend, including changes to the
game's drain flag. An issued login on an alternate broker can
relay its report to the current owner. See [failover
brokers](bus-logins.md#failover-brokers).

* `state` accepts 1–32 ASCII letters, digits, underscores or hyphens.
  The case is preserved. Use `null` to clear it. Reserved labels are
  `running`, `draining`, `starting`, `stopping`, `stopped`, `failed`, `unknown`
  and `offline` in any ASCII case.
* `properties` merges up to 32 entries. Keys use 1–64 ASCII letters, digits,
  underscores, hyphens or dots. Values are strings up to 256 UTF-8 bytes
  with no ASCII control characters. A `null` value deletes the property.
  Deletions run before insertions. Set `replace = true` to start with an
  empty property map. Omitted state and drain fields stay unchanged.
* `draining` is a boolean. Clearing a game's own drain cannot cancel an
  operator cordon, group drain or pause. An explicit operator drain change
  also clears the game's self-requested drain.

A malformed field rejects the update as a whole. Refusals log a warning
with the caller's name, omitting the report body. An empty object reads
the existing report for a game login. The result contains `server`, `state`,
`properties`, `self_draining` and effective `draining`. The same label is
called `service_state` in the network directory to distinguish it from
availability.

Reports are transient. A managed game loses its report on release or
restart. The owner shares the latest full report with peers when they
connect and after changes. A receiving peer accepts data only from the
current owner. Several fast updates can coalesce. A changed report or a
reset emits a local `rift.events.servers` event with `event = "state"`,
`server`, `state`, `properties` and the game's own `draining` value. Query
`rift.network.servers` when you need effective availability.

## Control subjects

Each suffix below uses `rift.control.`. These requests require `control = true`
and a matching publish grant. Keep these rights separate from routine game
logins. The [operator guide](admin.md) describes the corresponding commands.

| Suffix | Request and result |
| --- | --- |
| `status` | Optional page settings and `server` filter. Returns current proxy and directory information |
| `maintenance` | Boolean `enabled` controls new login maintenance on this proxy |
| `drain` | `backend` and boolean `enabled` set an operator drain |
| `transfer` | `backend` and either `target` or numeric `connection_id` queue a move |
| `reload` | `{}` queues a configuration reload |
| `servers`, `groups` | `{}` returns the managed fleet snapshot, including servers and groups |
| `nodes` | `{}` returns the cluster's node inventory |
| `templates` | `{}` returns [template](templates.md) and software installation status |
| `sync` | `source` names the Git checkout to synchronize |
| `download` | `template` and optional boolean `refresh` queue a software download |
| `create` | `group` names the service group for a new instance |
| `start`, `stop`, `restart`, `remove` | `name` identifies the managed instance |
| `plugins` | `action` defaults to `list`. Use `status`, `logs` or `restart` with `name` for one plugin |
| `cluster` | `command` defaults to `status`. Other values are `members`, `players`, `add`, `promote`, `demote`, `remove`, `replace`, `leave` and `transfer-leader`. Supply `args` as up to five individual visible ASCII strings without spaces |

For example, `{"command":"players","args":["0","100"]}` returns the first
100 [remote players](clustering.md#inspect-and-operate). These rows include
`name`, `uuid`, `peer` and `server`. Use a smaller page if the reply
exceeds your broker's payload limit.

Status includes total `players`, total `backends`, `maintenance`, `draining`,
`generation`, `backend_states` and `connections`. The two arrays use the same
row shapes as the network directories. Request `offset` and `limit` for
connections, `backend_offset` and `backend_limit` for backends. If the frame
would overflow, the broker can return a smaller page. Continue with
`next_offset` or `next_backend_offset` until the desired field is `null`.
`connections_truncated` indicates that more connections remain. These
are live views, so concurrent joins and switches can change page boundaries.

For operations that queue work, inspect the resulting state or watch
events to confirm completion. The audit log records the bus principal,
operation and target for control mutations and player actions, excluding
message and kick contents. Read-only control operations do not emit
`rift.events.control`.

## Events

Live events are ephemeral. Read the corresponding service after connecting
or reconnecting. A subscription with `scope = "local"` stays on its own
proxy. With cluster scope, non-`rift` application subjects, inboxes, the
first four event families below and the children of `rift.perms.update` can
cross peer links. Other events are emitted on the peer where their changes
are applied. A forwarded message is not a second local `on_event` callback.

| Subject | Payload |
| --- | --- |
| `rift.events.players` | `join`, `switch`, `visibility` and `leave` with identity, server and visibility fields |
| `rift.events.lifecycle` | `state` is `ready` or `draining` |
| `rift.events.plugins` | `event`, `plugin`, `version`, `restarts` and optional actor or error |
| `rift.events.control` | `command` and boolean `ok` |
| `rift.events.reload` | Applied configuration `revision` |
| `rift.events.permissions` | The same [committed change](permissions.md#messaging-and-change-delivery) as `rift.perms.update` |
| `rift.events.servers` | Full server report after a change or reset |
| `rift.events.instances` | `created`, `removed` or `moved` with name, group, node, storage, address and port. Moves include source and destination |
| `rift.events.cluster` | `leader` with term, leader and peer, `membership` with voters and learners, or `peer_added`, `peer_joined`, `peer_expired` and `peer_removed` with peer name and, when available, incarnation |

Player events include `event`, `connection_id`, `uuid`, `name`, `server` and
`visible_to`. A `switch` names the old server in `previous`. A `visibility`
change includes `previous_visible_to` and the new `visible_to`. A `leave`
names the final server. For example, a formerly public player becoming
restricted generates an event like this.

```json
{
  "event": "visibility",
  "connection_id": 7,
  "uuid": "8bd78536-666b-4df2-90e9-596c490aebfa",
  "name": "Alice",
  "server": "arena-2",
  "previous_visible_to": null,
  "visible_to": "staff.see"
}
```
