# Running multiple proxies

Rift peers connect directly over mutually authenticated QUIC. Player proxies
exchange joined players and live [message bus](messaging.md) subscriptions.
An optional Raft log coordinates membership, login identities, queue
reservations, permissions, retained messages and configuration. The directory
and live bus also work with a fixed set of peers and no Raft storage.

## Try three peers on one machine

The [example](../examples/cluster/lua/local_cluster.lua) uses loopback sockets,
one directory per proxy, coordinated logins, a shared queue and replicated
permissions. The following commands copy it to a new temporary directory and generate short-lived
test certificates. Run them in the repository root with a built `./rift`.
The certificate helper uses the same Python environment as the transport tests.

```sh
umask 077
export DEMO="$(mktemp -d)"
cp -R examples/cluster/. "$DEMO/"
mkdir "$DEMO/state-alpha" "$DEMO/state-bravo" "$DEMO/state-charlie"
python3 -m venv "$DEMO/venv"
"$DEMO/venv/bin/python" -m pip install aioquic==1.2.0
PYTHONPATH=tests "$DEMO/venv/bin/python" - <<'PY'
from pathlib import Path
import os
from bus_gyr import identities
identities(Path(os.environ["DEMO"]), ["alpha", "bravo", "charlie"])
PY
export RIFT_CLUSTER_TOKEN="$(openssl rand -hex 32)"
export RIFT_ADMIN_TOKEN="$(openssl rand -hex 32)"
for name in alpha bravo charlie
do
    ./rift check "$DEMO/$name.lua" || break
    ./rift --config "$DEMO/$name.lua" >"$DEMO/$name.log" 2>&1 &
done
```

| Proxy | Game TCP | Admin TCP | Peer UDP |
| --- | ---: | ---: | ---: |
| `alpha` | 25565 | 9091 | 7444 |
| `bravo` | 25566 | 9092 | 7445 |
| `charlie` | 25567 | 9093 | 7446 |

Run `./rift admin cluster` until both remote peers are connected and
`state.ready`, `claims.ready` and `queues.ready` are true. A leader election usually takes a
few seconds. Try writing a value on one peer and reading it from another.

```sh
./rift admin cluster set banner Welcome
./rift admin --address 127.0.0.1:9092 cluster get banner
./rift admin bus publish game.notice Welcome
```

The write is asynchronous. Once committed, every peer returns `Welcome`.
The last command sends a live notice to one Lua subscription per proxy.
To try the player queue, run Minecraft backends on ports 25570 (`lobby`)
and 25571 (`games`). Connect through different game ports. Use `/server games`
to occupy the one slot, then `/queue games` on another player.

**After the first successful boot**, change the second argument of
`require("local_cluster")` from `true` to `false` in each of the three copied
Lua files. The flag creates a fresh Raft store. Leaving it enabled causes the
next startup to reject an existing store. To stop the demo, run these commands
from the same shell.

```sh
./rift admin --address 127.0.0.1:9091 shutdown
./rift admin --address 127.0.0.1:9092 shutdown
./rift admin --address 127.0.0.1:9093 shutdown
```

## Configure membership

Add a `cluster` field to the table returned by each proxy's Lua configuration.
Here is the section for `alpha`. On every other member, change the name,
listen address, identity files and peer list. Include all other proxies in
each list. Relative paths resolve beside the Lua configuration.

```lua
cluster = {
    peer = "alpha",
    group = "production",
    listen = "10.0.0.11:7444",
    public_address = "alpha.example.net:25565",
    peers = { bravo = "10.0.0.12:7444", charlie = "10.0.0.13:7444" },
    certificate = "alpha.pem",
    private_key = "alpha.key",
    ca = "cluster-ca.pem",
    token_env = "RIFT_CLUSTER_TOKEN",
},
```

* Use 2–255 members, or start with one voter and a Raft directory.
  Each peer and group name contains 1–64 ASCII letters,
  digits, dots, underscores or hyphens. The default group is `rift`.
  Listen and peer ports must be nonzero. Allow UDP in both directions.
* Set `public_address` to the Minecraft host and TCP port players can reach
  directly during a rolling restart. Omit it on witnesses and peers that
  cannot receive transfers. Clients resolve the hostname. Use brackets
  around an IPv6 literal.
* Issue a separate leaf for each host from a private CA. Include the dialed
  IP or DNS name in its subject alternative names. Enable both server and
  client authentication. Use a PEM chain with the leaf first and an
  unencrypted P-256 or Ed25519 key in PKCS#8 or SEC 1 format. Protect the
  keys and use separate credentials for game servers and cluster members.
* Give every member the same secret through the environment. It must
  contain 16–1,024 bytes without ASCII control characters.
  The default variable is `RIFT_CLUSTER_TOKEN`. Use a random high-entropy
  value, such as the output of `openssl rand -hex 32`. The peer handshake
  checks the secret, group, founding names and roles, ID, witness status,
  online mode, forwarding secret and shared-state settings. It uses ALPN
  `rift-cluster/6`. Use the same Rift build throughout the group.
* Treat every member as a trusted operator. Peers can send player actions,
  relay plugin messages and submit shared changes. Restrict the network to
  the configured hosts and protect the private CA. Use the same backend names
  and compatible routing rules throughout the cluster.
* Keep each member's original seed list, name, group, roles and shared-state
  settings with its Raft directory. Use membership commands to change a
  running group. Restart to change local credentials or listeners. Without
  storage every member must have the same fixed list of names.

The peer protocol is independent of the client-facing QUIC broker. Configure
a `messaging.listen` port only where external clients need it. Subscriptions
default to cluster scope. User subjects, reply inboxes and player events can
cross a peer link. Built-in requests stay on the receiving proxy.
[Replicated streams](messaging.md#replicated-streams) and
[Shared Lua configuration](cluster-configuration.md) are separate opt-ins.

## Start games on a peer

Configure [managed servers across hosts](managed-peers.md) to let players
wake a world on a trusted peer. The owner chooses which names to export and
holds their processes open for pending and joined players. This works with
or without durable state. The `services` section of `rift admin cluster`
shows availability and reservations.

## Inspect and operate

Use the [admin CLI](admin.md) with the `cluster` grant. The HTTP command
endpoint accepts the same lines.

| Command after `rift admin` | Result |
| --- | --- |
| `cluster`, `cluster status` | Membership, connection counters, player count, Raft leader, term, applied index and queue status |
| `cluster members` | Ordered permanent IDs, names, routes, current and initial voter status, witness flags and removals. The leader also reports matched log indices and lag |
| `cluster add NAME HOST:PORT [--witness]` | Allocate a learner slot, optionally reserved for a witness |
| `cluster promote NAME`, `cluster demote NAME [--force]` | Change one member's vote through joint consensus |
| `cluster transfer-leader [NAME]` | Ask the named serving voter to campaign, or pick a caught-up serving voter |
| `cluster remove NAME [--force]` | Retire a learner. Force requires a fenced, disconnected machine |
| `cluster leave PEER` | Drain and stop the named proxy for a rolling restart. Keep its membership |
| `cluster leave [--force]` | Demote and permanently retire this drained follower |
| `cluster backup FILE` | Fetch a committed snapshot on this peer and write a new portable archive |
| `cluster replace OLD NEW --fenced` | Allocate a fresh ID at a fenced learner's address. The name may stay the same |
| `cluster verify` | On the leader, schedule a comparison of live replicas at one committed index |
| `cluster configuration` | Inspect the committed and locally installed Lua revisions |
| `cluster players [OFFSET [LIMIT]]` | One page of remote players with name, UUID, proxy and backend |
| `cluster message TARGET TEXT` | Send a message to a remote name or dashed UUID. `ALL` broadcasts to remote peers |
| `cluster kick TARGET REASON` | Disconnect a remote session |
| `cluster transfer TARGET BACKEND` | Request a backend move on the owning proxy |
| `cluster state`, `cluster get KEY` | Read the local committed values |
| `cluster set KEY VALUE`, `cluster delete KEY` | Queue an update or deletion |
| `cluster maintenance on`, `cluster maintenance off` | Change maintenance state across the group |
| `cluster cordon SERVER`, `cluster uncordon SERVER` | Stop or resume new admissions on a named backend across the group |

The `cluster` summary reports the combined `players` count and the
`remote_players` count. The remote directory starts at offset zero and
returns up to 4,096 rows by default. Choose a limit from 1 to 4,096.
For example, `rift admin cluster players 200 100` skips the first 200 rows
and reads the next 100. Increase the offset by the number returned until
the page is shorter than requested. Joins and departures can move rows
between page requests.

The ordinary `players` and `status` commands combine local and remote
sessions. Use `players 100 50` for the next 50 matching sessions after the
first 100. The [HTTP player routes](http.md#online-players), Lua calls and
plugin services find the same players. Operators with group restrictions
see only their groups. Use `cluster players` to inspect just the remote
part of the directory.

Each owner publishes changes to a player's backend, language, visibility
and tab name. Signed profile properties travel in separate pages so a
language or permission update does not resend skin data. The peer holding
the socket renders messages and screens in the player's protocol and
language. Menu and dialog events return to the interpreter or component
on the peer that opened the screen. A reload retires its outstanding
screens and events. Login, transfer and disconnect hooks run where the
player is connected.

Remote actions include the process identity, player UUID and connection ID. A new session
cannot consume an action addressed to its predecessor. The directory is a
live snapshot refreshed on joins, moves, disconnects and reconnects. A lost
link removes that peer's rows. A known remote identity blocks a duplicate
login. Simultaneous logins on different peers can still race before a
directory update arrives. Enable shared identity claims to close that gap.

The `rift_cluster_` metrics expose aggregate links, messages, losses, remote
players, applied and compacted indices, quorum readiness, reservations and
waiting tickets. Check `state.ready` as well as `state.leader`. An isolated
member can still remember the previous leader. Track
`rift_cluster_raft_voters`, `rift_cluster_raft_learners`,
`rift_cluster_membership_changing`, `rift_cluster_membership_slots_free`
and `rift_cluster_allocations_left` when planning a replacement. The last
two count IDs that have never been allocated. Retiring a member does not
increase either count.

Use `rift_cluster_peer_up{peer,role}` to find a broken link. This gauge is
one when both directions are connected. The leader reports
`rift_cluster_replication_lag{peer}` in log entries, measured from its
last entry to the last match acknowledged by that peer. The leader also
reports an active lease through `rift_cluster_lease`. Compare
`rift_cluster_commit_index` to `rift_cluster_raft_applied` on each replica.
`rift_cluster_log_bytes` measures the retained Raft log.

`rift_cluster_operations_total{kind,outcome}` counts log proposals on the
submitting node. A batch counts as one entry. Outcomes are `ok` for an
applied entry, `refused` for an immediate refusal and `failed` when the
node loses leadership or the entry is replaced before applying.
`rift_cluster_proposal_seconds` measures the time from submission to local
application for successful proposals. If more than 4,096 observations are
pending, `rift_cluster_proposal_samples_dropped_total` counts skipped
samples. Replication continues.

Each replica publishes `rift.events.cluster` to its own subscribers. A
`leader` event carries the local `peer`, `term` and observed `leader`. A
`membership` event lists `voters` and `learners`. The `peer_added`,
`peer_joined`, `peer_expired` and `peer_removed` events identify a member
by `name`. The first three also include an `incarnation` number. After a
disconnect, query status for the current snapshot.

## Enable durable state

Raft storage supports Linux, macOS and Windows x86-64. Create an empty,
private directory on local storage for each member. On Windows, use NTFS and
restrict the directory's inherited permissions to the Rift service account
and administrators. Keep the directory in place while Rift is running.

Add the following fields inside `cluster` on **every** proxy. Use a different
directory for each proxy. The optional switches can be enabled independently.

```lua
storage_path = "state-alpha",
bootstrap = true,   -- first boot of a new group only
claims = true,
queues = true,
permissions = true,
```

Use three voters to tolerate a single failure. Two voters require both
online. Each peer exclusively locks its directory and replays its committed
checkpoint and log. Start enough voters to form a majority before waiting
for any one process to become ready. Peer transport starts during recovery.
With persistent plugins, Rift waits for quorum and template replication
before initializing workers and opening the operator endpoints. This lets
each worker read its committed private store at startup. Player and
broker listeners and managed servers also wait for the first confirmed quorum.
Check `admission` in `rift admin status` before sending commands. A value
of `startup` means the process is still initializing.
If quorum is later lost, Rift stops admitting new players and accepting
shared changes. With shared claims or queues, an isolated proxy also
disconnects players before their reservations expire.

The log periodically compacts into a snapshot containing the roster,
key/value map, permission image, claims, reservations and per-proxy sequence
numbers. It includes the [shared player directory, stores and audit
records](shared-data.md). When enabled it also contains retained streams,
consumers, the deployed Lua source, previous revisions and template files.
A lagging member catches up from the leader's snapshot and subsequent log
entries. During a restart a voter's outbound connection can come up first.
While a majority leader still answers over that connection, the returning
voter gives its incoming heartbeat time to arrive before starting an election.
It still waits for the committed log and quorum before admitting players.

Snapshots above 4 MiB and snapshots with [external payloads](shared-data.md#snapshots-and-disk-space)
use a manifest of blocks up to 1 MiB each. Every peer writes and
verifies the blocks before publishing the new checkpoint, with
heartbeats and later log entries continuing between blocks. Keep all
`raft.blob.*` files alongside the checkpoint when copying a stopped peer's
state directory. A portable backup includes the data from those blocks.

`{"queued":true}` signals acceptance into an asynchronous queue. An election,
partition or capacity limit can interrupt a pending change. Check the
committed value or permission revision before relying on it. Lua uses
`rift.cluster_get(key)` and `rift.cluster_set(key, value)`. A missing value
returns `nil`. Setting an empty value deletes the key. Keys use the same
character set as peer names. The map holds 128 custom entries, each with
a UTF-8 value of up to 1,024 bytes. Rift reserves the `control.` prefix
and separate space for maintenance and drains across all 1,024 backend slots.
Reloading Lua reapplies committed shared controls. Reads reflect the
serving proxy's applied index and can lag another member. Keep secrets out of the map.

### Choose the initial roles

The founding set consists of the local member and the names in `peers`.
Rift assigns them permanent IDs in name order. By default all founders vote and
serve players. Set these optional lists identically on every founder.

```lua
learners = { "delta" },
witnesses = { "charlie" },
```

In a four-member group with `alpha`, `bravo`, `charlie` and `delta`, this
gives two player voters, a voting witness and a learner. Two votes can
commit a change. The learner replicates the full log and can serve players
after catching up, but contributes no vote. A name in both lists is a
nonvoting witness until promoted.

A witness stores the complete log and snapshots, so it needs the same
storage protections, routing definitions and replicated settings as the
other members. It runs the peer and admin endpoints only. It opens no game
or client messaging ports, runs no player plugins or Lua jobs and starts no
managed servers. Serving voters normally campaign first. A witness with
the freshest log can lead temporarily, then asks a caught-up serving voter
to take over. Keep at least one serving voter available.

### Change membership while running

The first voter can start alone with `peers = {}` and an empty directory.
The following example grows a group founded by `alpha`. For each edit, wait
for the expected role in `cluster members` and `state.changing = false` in
`cluster` before proceeding. Use the leader for immediate rejection of
invalid changes. A follower can acknowledge forwarding before the leader
has checked catch-up and quorum.

1. Prepare `bravo` with its own certificate, private key and empty private
   directory. Share the group name, CA, cluster token and replicated
   settings. On the existing member, run
   `rift admin cluster add bravo 10.0.0.12:7444`. Check for a learner in slot 2.
2. Start `bravo` with `peer = "bravo"`, `listen = "10.0.0.12:7444"`,
   `peers = { alpha = "10.0.0.11:7444" }`, `join = { "bravo" }` and
   `bootstrap = true`. After the first boot set `bootstrap = false`.
   Leave `alpha`'s original configuration alone.
3. Wait for both directions of the link and check `lag = 0` on the leader.
   Run `rift admin cluster promote bravo` and wait for `role = "voter"`.
   Both voters are now required.
4. Run `rift admin cluster add charlie 10.0.0.13:7444 --witness`. On
   `charlie`, configure both earlier peers, `join = { "bravo", "charlie" }`
   and `witnesses = { "charlie" }`. Start with a fresh store, check catch-up
   and run `rift admin cluster promote charlie`. Once it reports
   `role = "witness"`, the group can survive one voter failure.

When joining a group, copy the founding names and initial role lists.
In `join`, list every post-founding allocation in ID order through the new
local name, including removed names. Give a route in `peers` for every
other member. A joining member can use `false` for a retired ID. Rift checks
those omissions against the committed roster before serving clients. Use
the recorded addresses for earlier additions. Include each added witness
in `witnesses`. Keep this seed configuration across restarts. The committed
roster and subsequent changes arrive through Raft.

A roster can contain **255 active members** and has a lifetime limit of
**255 allocations**, including learners and witnesses. In
`cluster members`, `id` and `slot` both give the permanent one-based ID.
Removing a member permanently retires its ID and reserves the name.
An explicit replacement can keep the name, always gets a fresh ID and
starts as a learner. If you have allocated all 255 IDs,
move to a fresh group using a [portable backup](#portable-backups)
before adding any more members.

Every pair maintains two directed QUIC routes. At full capacity each member
has 254 outgoing and 254 incoming routes, for 64,770 directed routes across
the group. Budget UDP sockets, source ports, file descriptors and bandwidth
accordingly. Test capacity on your deployment before scaling. Keep a small
odd number of voters across independent failure domains. Use learners for
other replicas. The `cluster` command lists the active voter IDs in
`state.voters` and the previous voter IDs in `state.outgoing_voters`
during a joint membership change.

Each promotion or demotion changes one vote. Raft requires majorities of
both the old and new voter sets during the transition. A learner must be
caught up before promotion. A leadership transfer briefly holds new
proposals until the selected voter has replicated the last committed
write and can campaign. This pause lasts at most half a second. If the
target cannot catch up, check its lag before retrying. Confirm the new
leader in `cluster` before proceeding.

Rift rejects a demotion or permanent departure that would shrink the
voter set below three. Promote another caught-up learner first, or
explicitly accept the loss of fault tolerance with
`cluster demote NAME --force` or `cluster leave --force`. These commands
still require both majorities and at least one serving voter. Leaving
also requires a drained follower. A group can grow from one or two
voters without an override.

To retire a voter, move leadership if needed,
demote the member, drain its players and stop it, then remove the learner.
For example, to retire `alpha` run each command after the previous change
has committed.

```sh
rift admin cluster transfer-leader bravo
rift admin --address 10.0.0.12:9091 cluster demote alpha --force
rift admin shutdown
rift admin --address 10.0.0.12:9091 cluster remove alpha
```

Use the actual admin endpoints for your installation. A normal removal
rejects visible players, pending admissions and outstanding seats. If the
member is permanently lost, **first fence it** by shutting it down or
isolating it from clients, backends and every peer. Wait for `inbound` and
`outbound` to become false on the leader. Then
`rift admin cluster remove alpha --force` can release the lost learner's
claims, tickets and reservations. Force still requires quorum and a
nonvoting member. An unreachable machine can have live players, so do not
use a link failure alone as evidence of fencing.

A drained follower can instead request `rift admin cluster leave`. Move
leadership away first. If the member votes, the leader demotes it and then
retires it. An election between these steps can leave a learner. Check the
roster on a survivor and finish with `cluster remove` if needed. Stop the
old process if it did not receive the retirement notice.

To keep a lost member's address, fence the old machine and demote it, then
use `rift admin cluster replace bravo delta --fenced` **before** removing
`bravo`. Both links must be down on the leader. A single committed entry
retires `bravo` and reserves its address and witness setting for the new
learner `delta`. Use a fresh certificate and directory. If `alpha` was the
only founder and `bravo` was the first addition, configure `delta` with
`peers = { alpha = "10.0.0.11:7444", bravo = false }` and
`join = { "bravo", "delta" }`. Check catch-up and promote as usual. The
old store cannot authenticate as the new member. If you also need a new
address, retire the old learner and add the replacement separately.

To keep both the address and the name, use
`rift admin cluster replace bravo bravo --fenced` once the group has
enabled same-name replacements. In the example above, the new `bravo`
uses an empty store and the following seed entries.

```lua
peers = { alpha = "10.0.0.11:7444" },
join = { "bravo", { name = "bravo", replaces = 2 } },
```

The original slot 2 stays visible as removed. The new `bravo` owns slot
3. If `bravo` was a founder, omit the first string in `join` and use the
founder's original ID in `replaces`. Each subsequent joining member
retains this allocation order, with one route for the newest occupant
of each name. The old ID cannot reconnect using the replacement's name.

### Rolling upgrades

Take a [portable backup](#portable-backups) before upgrading. Keep the
original launch settings while you replace one proxy at a time. Drain it
with `rift admin cluster leave PEER`, replace its binary, start it with
its existing store and wait for both routes and zero lag before
proceeding. Keep a voting majority online.

Protocol 7 accepts peers on the previous Gyr network-limits protocol
(6). `cluster` and `cluster members` show each connected peer's
`release`, `protocol` and `supported_features`. A protocol 6 peer reports
as `legacy`. The leader commits a larger `state.features` mask only when
every allocated peer, including learners and witnesses, advertises
support. An offline allocation delays activation. The low four bits
enable queue layout updates (1), extended streams (2), same-name
replacement (4) and replica verification (8). Bit 64 enables external
payload blocks and bit 128 activates expanded permission formats.
Bit 512 enables [longer partition grace](#failure-detection-and-fencing).
During a rolling upgrade the existing grace cap stays in effect until
all members support bit 512 and the group commits the new limits.
Each connection separately negotiates confirmed player transfers (16),
configuration reports (32) and [world metadata](managed-peers.md#move-a-game)
(256). These three flags do not change the stored state.

While a protocol 6 member is allocated, each proxy using shared queues or
player claims admits at most 32,768 players. The advertised player limit
rises automatically to its configured value when the group activates
the queue layout update. No restart is required.

The committed mask survives checkpoints and restarts. A binary missing
an active feature cannot rejoin. To return to an earlier format, restore
a backup taken before activation. Builds predating the network-limits
protocol require the coordinated upgrade described below.

### Replica verification and repair

Once enabled, the leader schedules a check every 10,000 log entries or
one minute, whichever comes first. Run `rift admin cluster verify` on
the leader for an immediate check. Each replica captures its committed
state at the same index and compares its digest with the leader's. The
command confirms that the check was queued. Watch `state.checking` and
`state.verified_index` on each member for completion.

On a mismatch the affected replica stops serving quorum operations and
campaigning, keeps its log durable and requests a fresh snapshot from
the current leader. It resumes only after installing a verified snapshot
past its committed index. The leader can append a barrier to advance
an idle group. Without a leader or quorum the replica remains unavailable.
Monitor `state.diverged_at`, `state.repairs`,
`rift_cluster_checksum_mismatches_total` and `rift_cluster_repairs_total`.

### Login identities

With `claims = true`, the proxy first authenticates the player and reserves
a local slot. It then asks the group to claim the full UUID and the
case-insensitive Minecraft name. Both must be free in the same committed
decision. Competing connections for the same name or UUID cannot both open
backend sessions. This also applies to backends without a capacity limit.

A missing majority or a claim that cannot commit within three seconds causes
Rift to reject the login. Claims are released when the session ends. During
a graceful shutdown the proxy waits up to three seconds for outstanding
releases, within the configured drain deadline.

Set `cluster.max_players` to enforce one network-wide login limit. This
enables claims, even when `claims` is omitted. Use a positive integer up
to 100,000,000 or omit the option for no additional cap. Every member must
agree on the setting. The log checks the count and reserves the identity
in the same operation. Grant `rift.max-players.bypass` by UUID to admit
privileged users above this cap. They still count toward the total and need
a free local connection. The local `limits.max_players` and backend queue
limits remain independent. Check `max_players` and `claims.active` in
`cluster status`. A reported maximum of zero means no network cap.
Use the [message key](text.md) `cluster.max_players` to customize the
network-wide rejection separately from the local `login.full` message.

### Change network limits

You can change `cluster.max_players`, `cluster.peer_timeout_ms` and
`cluster.partition_grace_ms` on an existing Raft group. The log orders
the new values alongside player admissions. Lowering the cap lets current
players stay. New logins need space under the new cap or the bypass grant.
To remove the cap, keep `claims = true` and omit `max_players`. Enabling
or disabling claims changes the stored identity format and still requires
a different group.

* With [shared Lua configuration](cluster-configuration.md), deploy the
  edit on one serving peer. All replicas use the new values at the same
  log position, even when another setting in the file needs a restart.
* With separate Lua files, update and reload or restart one member at a
  time. The previous policy remains active until every voter, including
  any voting witness, reports the same new settings to the leader.
  Learners follow the committed policy. Update their files too, so they
  match before promotion.

Check `max_players`, `peer_timeout_ms`, `partition_grace_ms` and
`limits_index` in `rift admin cluster` on each member. The index identifies
the committed change. With separate files, `limits_pending` means the local
settings are still waiting for agreement or application. On first boot a
matching voter majority can establish the initial policy, even if the
leader's own file differs. Any dissenting voter adopts that policy and
reports `limits_pending` until its file agrees. A proxy needs an established
policy before registering for claims or queues.

For the first upgrade from a build that bound these values to the Raft
identity, stop the old group and start every member on the new build
with its **original** limits and timeouts. Wait for quorum and a nonzero
`limits_index` before editing the settings. Keep the new `raft.limits` file
with `raft.lock`, `raft.state` and the snapshot blocks. It preserves the
original values needed to verify each disk and replay older entries.
Subsequent compatible Gyr releases can use the
[rolling upgrade procedure](#rolling-upgrades).

### Failure detection and fencing

With shared claims or queues, every owner periodically renews its process
identity with the current majority leader. These optional `cluster` fields
configure the timeouts and the disconnect message.

```lua
peer_timeout_ms = 10000,
partition_grace_ms = 2000,
partition_message = "This proxy lost contact with the network. Please reconnect.",
```

* `peer_timeout_ms` defaults to 10 seconds and accepts 2,000–3,600,000 ms.
  A lost quorum closes admissions promptly. Even if the peer can still
  receive heartbeats, it needs a successful renewal round trip within half
  this timeout to admit players.
* `partition_grace_ms` adds 0–86,400,000 ms for existing sessions after
  that half timeout. Set it to zero to disconnect them when admissions
  close. If omitted, the grace remains the smaller of 60 seconds and a
  quarter of `peer_timeout_ms`. To request the full 60 seconds, explicitly
  set `partition_grace_ms = 60000` on every member.
* The majority leader waits at least one peer timeout before reclaiming
  an owner's claims. For a longer grace, it waits three quarters of the
  timeout plus the requested grace, rounded up to a millisecond. With a
  10-second timeout and an explicit 60-second grace, the isolated proxy
  disconnects players after 65 seconds and the majority waits at least
  67.5 seconds. This also delays recovery after a crash. Check
  `effective_partition_grace_ms` and `owner_expiry_ms` in `rift admin cluster`.
* Each election starts a fresh interval. Expiry frees the matching
  process's login claims, backend reservations and queue tickets together.
  A late expiry cannot affect a restarted owner. A returning member discards
  old requests, catches up and registers again automatically.
* A successful renewal adopts the latest timeout and grace. A change cannot
  extend a lease granted before a partition. When the timeout or grace
  shrinks, the leader protects earlier grants until their owners confirm
  renewal under the new settings or the previous expiry interval elapses.
  An election can restart that protection interval.
* Use the same timeouts on every member. A custom `partition_message`
  accepts 1–1,024 bytes. It overrides the `cluster.partition_message`
  translation for rejected logins and disconnected sessions.
  `rift_cluster_partitioned` and
  `rift_cluster_expirations_total` report local fencing and committed expiry.
  Wait for `claims.ready` or `queues.ready` to confirm recovery.

### Queue reservations

When `queues = true`, start the founding members with the same backend
order, names, group assignments, capacities and `queue.max_waiting`. On an
upgrade, keep the original layout until every member has upgraded and
`queue_index` in `rift admin cluster` is nonzero. Keep `raft.queues` with
the rest of each member's Raft directory. It records the initial layout
for verifying the disk and replaying older commands.

You can then add, remove or reorder backends and change capacities and
`queue.max_waiting` without migrating the group. Rift tracks destinations
by their configured names. A [shared configuration](cluster-configuration.md)
deployment commits the new layout with the Lua revision. With separate
files, reload or restart members in any order. The old policy applies
until all voters agree on the new one. Check `queue_pending` and
`queue_index` on each member to confirm agreement. A learner follows the
committed policy.

Lower limits preserve current players and existing tickets. Removing a
destination cancels its waiting tickets and stops new admissions. Players
already there can stay or transfer out. Reordering the remaining names
preserves reservations and queue positions.

The shared admission table holds up to 16,711,425 distinct sessions across
255 members with 65,535 slots each, including login claims and waiting
players. A session can hold its current backend and one pending destination
while switching.

A limited backend requires a committed reservation before Rift opens the
connection. Simultaneous requests are checked in Raft order. Joined and
pending sessions consume capacity. Transfers release the old slot after
success. A failed transfer returns its destination slot. The log also
tracks unlimited backends so a newly added cap counts existing players.
Transfers between members of one [service group](queues.md#limits-and-groups)
keep their group seat. The `rift.queue.bypass` permission can intentionally
exceed normal capacity and priority limits.

Waiting players remain in their current world. The highest priority goes
first, followed by commit order for equal priorities. The first position
reported while a ticket is in flight is provisional. Use `/queue` for the
current position and `/queue leave` to cancel. A request that cannot obtain a
commit within three seconds is cancelled.

A brief interruption preserves waiting order and reservations. A confirmed
restart or [owner expiry](#failure-detection-and-fencing) releases the
previous process's seats. Never run two copies with the same identity.

### Permissions

With `permissions = true`, omit `permissions.file` and supply identical
Lua rules at bootstrap. Configure users by UUID. Any serving proxy accepts
authenticated edits. Each revision installs a single validated image with
absolute expiry times, access policy and audit history. Reloaded configured
grants share that same revision order. Images must fit below 16 MiB.
See [replicated permissions](permissions.md#replicate-permissions-with-raft).

The leader checks for a committed entry in its current term and recent
majority replies. Followers also need the advertised commit index and a
recent quorum signal from that leader. These checks use 500 ms freshness
windows. They stop new permission-dependent admissions during replay,
elections and sustained isolation. Local reads can still be briefly stale.

### Rolling restarts

Run `rift admin cluster leave alpha` on any connected member, or use
`rift admin shutdown`, SIGTERM or Ctrl-C on `alpha`. The proxy stops
admitting players and offers leadership to a caught-up serving voter.
Its committed membership remains intact. The separate `cluster leave`
command **without a peer name** permanently retires a drained follower.

For each eligible client in configuration or play, Rift sends the
Minecraft Transfer packet introduced in 1.20.5. It requests fresh readiness
replies and rotates among connected player proxies advertising
`public_address`. It allows up to 500 ms for peers to confirm readiness
before using the available destinations. A witness, a draining proxy or a peer in maintenance
or at its local player limit cannot be selected.
With at least 31 remote IDs in the roster, the `accepts_transfers` status
uses advertisements up to three seconds old. Draining triggers an immediate
probe of connected peers. Only replies to probes sent during that drain
and less than 500 ms old can authorize a transfer.
The receiving proxy authenticates the new connection and waits briefly
for release of the original claim. It sends a normal login to the backend.
A client-provided transfer intent never overrides a live claim.

Older clients receive a `cluster.leaving` reconnect notice. The proxy waits up to five
seconds for an available target, reserving part of `shutdown_timeout_ms`
for outstanding releases. With no target it disconnects the remaining
sessions. Reopen the same directory with `bootstrap = false` and check all
readiness fields before restarting another member.

### Portable backups

With the `cluster` grant, export a running group from any member.

```sh
./rift admin cluster backup /var/backups/rift/production.rift
```

The CLI resolves relative paths locally. The selected proxy writes a new
file on its own host. Linux and macOS use mode `0600`. Windows inherits
permissions from the backup directory, so restrict access before exporting.
The exporter checks the latest registration revision on connected game hosts,
then waits for those updates and a fresh Raft marker to commit and apply.
For an offline host it includes the last majority-committed revision.

The archive includes the replicated settings, permissions, retained
streams and consumers, deployed configuration, shared data, placements
and [managed registrations](managed-servers.md#registration-storage).
These preserve instance names and identifiers, suspended and development
modes, disabled games, pending removals and node schedules.
It is a single checksummed file independent of Raft storage and snapshot
blocks. Protect it like the running service. Back up persistent world files,
local configuration, certificates and secrets separately.

For [replicated permissions](permissions.md#replicate-permissions-with-raft),
the backup includes the exporting member's committed audit archive. A new
or returning member fetches missing records from a serving peer after a
checkpoint. For a complete backup, check `GET /api/perms/audit?limit=1`
on the exporting member first. If it reports `"history_pending": true`,
wait for catch-up or select a member with complete history.
Backups with external payloads use version 4. Each distinct block appears
once in the file. The archive checksum covers the metadata, permission
history and the ordered block lengths and SHA-256 digests. Restore also
verifies the contents of every block before publishing the new directory.
Backups with only inline data retain version 3 with history or version 2
without it. Rift reads all three formats.

The application image can occupy up to 2 GiB. Its combined size with
permission history and the block directory must fit below 4 GiB.
External block contents can extend the archive beyond that limit.
The admin CLI waits up to an hour for a cluster backup. If it times out,
check whether the proxy finished writing before retrying. For data that
exceeds the metadata budget, preserve a stopped member's complete
storage directory.

To restore, fence any old group that could serve the same traffic. Set up a
new peer with fresh credentials, a new group name, `peers = {}` and
`bootstrap = false`. Match the permission replication setting, stream
definitions and configuration replication setting. The archive carries
the last committed permission policy. Set
`storage_path` to a new directory that does not yet exist.

```sh
./rift cluster restore alpha.lua /var/backups/rift/production.rift ./new-state production-new
./rift --config alpha.lua
```

The command validates the archive and writes a verified one-voter group
in `./new-state`. It refuses an existing destination, a corrupt archive or
reuse of the archived group name. The new group starts without old peers,
claims, reservations, pending migrations or active lease holders. Review
any exported `deployed.lua` before adapting it to the new group. Confirm
the settings and retained messages on the new peer before adding others.

For a service group that requires several hosts at startup, keep the host
names, group definitions and port ranges. Give each host fresh credentials,
an empty managed store and its own world files. Configure the new peer
addresses and explicitly list **every peer except the restoring voter** in
`learners` on all hosts. For example, with `charlie` as the restoring peer,
use `learners = { "alpha", "bravo" }` on all three. Omit `join` and
`witnesses`. Run the restore command once on `charlie`. Start that peer
with `bootstrap = false` and start each learner with `bootstrap = true` on
empty storage. Check `cluster members`, `nodes` and `servers` before promoting
caught-up learners and opening traffic. The archive supplies each returning
host's registrations under its peer name. A newer local registration
snapshot takes precedence, so use fresh storage for a point-in-time restore.

### Restart and recovery

1. Stop a single member and retain its full state directory. Keep a majority
   running when possible.
2. Set `bootstrap = false` or remove the field. Start the same member with the
   original group and settings. An absent, incompatible, invalid or locked
   store is a startup error.
3. Check both peer links, the applied index and the readiness fields before
   taking another member offline. Queue owners must also complete registration.

Keep backups of the configuration, CA material and each member's state
directory. Copy a directory only while its owner is stopped. Restoring an old
directory over a live member or bootstrapping a lost voter from empty storage
can invalidate consensus guarantees.

**Temporary loss of quorum** resolves automatically once enough original
voters reconnect with intact stores. A minority cannot lower the voting
threshold, promote learners or force a new leader. Check `state.ready`,
the leader, term and applied indices after connectivity returns.

**Permanent loss of quorum** requires a new group. This operation can lose
committed data that never reached your survivor. First disable restarts,
stop or fence **every** old member, and preserve the original directories
and configuration. Choose the most up-to-date intact committed copy you
can establish. Use its original configuration, environment and files.

```sh
./rift cluster recover alpha.lua ./state-recovered production-recovered --i-understand-data-loss
```

The destination must be absent and outside the source directory. Use a
private parent directory and a distinct new group name. The command locks
the old store, validates its identity and checksums, and replays its
committed prefix. It creates and verifies a one-voter checkpoint before
publishing the new directory. The old files stay in place. Shared settings,
permissions, retained records and consumer progress survive. In-flight
deliveries can be redelivered. Old membership, live session claims, queue
tickets, reservations and held leases are cleared. Lease fencing numbers
continue from the saved serial. If a Lua source was deployed, review
the recovered `deployed.lua` and adapt the configuration for the new group.

Keep the survivor's peer name and replicated settings, set
`group = "production-recovered"`, `storage_path = "state-recovered"`,
`peers = {}` and `bootstrap = false`, and remove `join`, `learners` and `witnesses`.
Rotate the cluster token before starting. Check the recovered settings,
permissions and retained messages, then add other members with fresh
stores. Keep the abandoned group fenced permanently.

The [three-proxy test](../tests/cluster_gyr.py) creates an isolated network,
exercises membership rejection, live requests, player moves, queue contention,
simultaneous identity claims, graceful shutdown, leader failure and snapshot
recovery. Run it from the repository root.

```sh
"$DEMO/venv/bin/python" tests/cluster_gyr.py --binary ./rift
"$DEMO/venv/bin/python" tests/cluster_membership.py --binary ./rift
"$DEMO/venv/bin/python" tests/cluster_operations.py --binary ./rift
"$DEMO/venv/bin/python" tests/permissions_gyr_bus.py --binary ./rift
```

The [admission capacity test](../tests/cluster_admission_capacity.py)
fills all 16,711,425 session slots in a temporary build, restores the claim
checkpoint and releases the final owner. It also checks 254 busy replication
routes, queue ranks after removal and recovery, a private roster of 65,535
players, and the final page of an 16,645,890-player remote directory. It fills
all 4,194,304 player history slots, restores the directory and checks which
account is evicted next. This exercises the storage and lookup code in one
process without opening client sockets. Allow 4 GiB for the test process.

```sh
make toolchain
python3 tests/cluster_admission_capacity.py
```

The [operations test](../tests/cluster_operations.py) runs voters 1, 128 and
255 with 252 offline learners. It exercises membership events, elections,
restarts and recovery after all 255 IDs have been allocated.

Run the [capacity test](../tests/cluster_capacity.py) separately to bring
up a complete voting mesh on one machine. Choose `--mesh-size` between 3
and 255. The default of 31 opens 930 directed peer routes. Increase this
only when the host has enough memory, file descriptors and UDP source
ports for all processes. A single host with the usual ephemeral port range
cannot open all 64,770 routes of a 255-process mesh.

```sh
"$DEMO/venv/bin/python" tests/cluster_capacity.py --binary ./rift --mesh-size 31
```
