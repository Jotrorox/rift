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
    peers = { bravo = "10.0.0.12:7444", charlie = "10.0.0.13:7444" },
    certificate = "alpha.pem",
    private_key = "alpha.key",
    ca = "cluster-ca.pem",
    token_env = "RIFT_CLUSTER_TOKEN",
},
```

* Use 2–9 members, or start with one voter and a Raft directory. Each peer and group name contains 1–64 ASCII letters,
  digits, dots, underscores or hyphens. The default group is `rift`.
  Listen and peer ports must be nonzero. Allow UDP in both directions.
* Issue a separate leaf for each host from a private CA. Include the dialed
  IP or DNS name in its subject alternative names. Enable both server and
  client authentication. Use a PEM chain with the leaf first and an
  unencrypted P-256 or Ed25519 key in PKCS#8 or SEC 1 format. Protect the
  keys and use separate credentials for game servers and cluster members.
* Give every member the same 16–1,024 byte secret through the environment.
  The default variable is `RIFT_CLUSTER_TOKEN`. Use a random high-entropy
  value, such as the output of `openssl rand -hex 32`. The peer handshake
  checks the secret, group, founding names and roles, slot, witness status,
  online mode, forwarding secret and shared-state settings. It uses ALPN
  `rift-cluster/3`. Use the same Rift build throughout the group.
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
| `cluster members` | Ordered slots, names, routes, current and initial voter status, witness flags and removals. The leader also reports matched log indices and lag |
| `cluster add NAME HOST:PORT [--witness]` | Allocate a learner slot, optionally reserved for a witness |
| `cluster promote NAME`, `cluster demote NAME` | Change one member's vote through joint consensus |
| `cluster transfer-leader [NAME]` | Ask the named serving voter to campaign, or pick a caught-up serving voter |
| `cluster remove NAME [--force]` | Retire a learner. Force requires a fenced, disconnected machine |
| `cluster leave` | Demote and retire this drained follower |
| `cluster replace OLD NEW --fenced` | Replace a fenced learner at the same address, in a new slot under a new name |
| `cluster configuration` | Inspect the committed and locally installed Lua revisions |
| `cluster players` | Remote players with name, UUID, proxy and backend |
| `cluster message TARGET TEXT` | Send a message to a remote name or dashed UUID. `ALL` broadcasts to remote peers |
| `cluster kick TARGET REASON` | Disconnect a remote session |
| `cluster transfer TARGET BACKEND` | Request a backend move on the owning proxy |
| `cluster state`, `cluster get KEY` | Read the local committed values |
| `cluster set KEY VALUE`, `cluster delete KEY` | Queue an update or deletion |
| `cluster maintenance on`, `cluster maintenance off` | Change maintenance state across the group |
| `cluster cordon SERVER`, `cluster uncordon SERVER` | Stop or resume new admissions on a named backend across the group |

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
`rift_cluster_membership_changing` and `rift_cluster_membership_slots_free`
when planning a replacement.

## Enable durable state

Raft storage supports Linux and macOS. Create an empty private directory per member, then
add the following fields inside `cluster` on **every** proxy. Use a different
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
checkpoint and log. The admin and peer endpoints start first. Player and
broker listeners and managed servers wait for the first confirmed quorum.
If quorum is later lost, Rift stops admitting new players and accepting
shared changes. Existing player connections can continue.

The log periodically compacts into a snapshot containing the roster,
key/value map, permission image, claims, reservations and per-proxy sequence
numbers. When enabled it also contains retained streams, consumers and the
shared Lua source. A lagging member catches up from the leader's snapshot
and subsequent log entries.

`{"queued":true}` signals acceptance into an asynchronous queue. An election,
partition or capacity limit can interrupt a pending change. Check the
committed value or permission revision before relying on it. Lua uses
`rift.cluster_get(key)` and `rift.cluster_set(key, value)`. A missing value
returns `nil`. Setting an empty value deletes the key. Keys use the same
character set as peer names. The map holds 128 entries including shared
controls, each with a UTF-8 value of up to 1,024 bytes. `control.` is reserved.
Reloading Lua reapplies committed shared controls. Reads reflect the
serving proxy's applied index and can lag another member. Keep secrets out of the map.

### Choose the initial roles

The founding set consists of the local member and the names in `peers`.
Rift assigns them slots in name order. By default all founders vote and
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

For any later addition, copy the founding names and initial role lists.
In `join`, list every post-founding allocation in slot order through the
new local name, including removed names. In `peers`, give a route for each
other slot. A joining member can use `false` for a retired slot. Rift checks
those omissions against the committed roster before serving clients. Use
the recorded addresses for earlier additions. Include each
added witness in `witnesses`. Keep this seed configuration across restarts.
The committed roster and its subsequent changes arrive through Raft.
Slots and names stay reserved after removal. Each
group has nine slots in total. Plan replacements before allocating the
last slot.

Each promotion or demotion changes one vote. Raft requires majorities of
both the old and new voter sets during the transition. A learner must be
caught up before promotion. To retire a voter, move leadership if needed,
demote the member, drain its players and stop it, then remove the learner.
For example, to retire `alpha` run each command after the previous change
has committed.

```sh
rift admin cluster transfer-leader bravo
rift admin --address 10.0.0.12:9091 cluster demote alpha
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
old store cannot authenticate as the new slot. If you also need a new
address, retire the old learner and add the replacement separately.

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

If a proxy disappears before a release commits, its claims remain until it
restarts and the group commits its replacement process identity. This protects
the network when an isolated proxy still has active sessions. A proxy waiting
for its own registration reports `claims.ready = false`. Use `claims.active`
to check the current count.

### Queue reservations

When `queues = true`, configure identical backend names, order, group
assignments, capacities and `queue.max_waiting` on all peers. These settings
form part of the durable identity. Backend addresses may differ. The shared
admission table holds up to 8,192 distinct sessions across all members,
including login claims and waiting players. A session can
hold its current backend and one pending destination while switching.

A limited backend requires a committed reservation before Rift opens the
connection. Simultaneous requests are checked in Raft order. Joined and
pending sessions consume capacity. Transfers release the old slot after
success. A failed transfer returns its destination slot. Unrestricted
backends skip reservation. The `rift.queue.bypass` permission can intentionally
exceed normal capacity and priority limits.

Waiting players remain in their current world. The highest priority goes
first, followed by commit order for equal priorities. The first position
reported while a ticket is in flight is provisional. Use `/queue` for the
current position and `/queue leave` to cancel. A request that cannot obtain a
commit within three seconds is cancelled.

**An offline proxy keeps its committed seats and waiting tickets.** This
prevents an isolated proxy's active players from being counted as free slots.
When the proxy returns, the group commits that process's new identity and
retires the previous process's seats. A graceful disconnect normally releases
reservations while a majority is available. If a member is permanently lost,
capacity can remain unavailable. Restore that member with its original
identity and storage, or fence and retire it as described above. Never
run two copies with the same identity.

### Permissions

With `permissions = true`, omit `permissions.file` and supply identical
baseline Lua rules. Configure users by UUID. Submit authenticated permission
edits to the current leader, one at a time. Peers apply one complete
validated image, including absolute expiry times and audit history. The
image limit is 512 KiB. See [replicated permissions](permissions.md#replicate-permissions-with-raft).

The leader checks for a committed entry in its current term and recent
majority replies. Followers also need the advertised commit index and a
recent quorum signal from that leader. These checks use 500 ms freshness
windows. They stop new permission-dependent admissions during replay,
elections and sustained isolation. Local reads can still be briefly stale.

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
`peers = {}` and `bootstrap = false`, and remove all three role lists.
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
"$DEMO/venv/bin/python" tests/permissions_gyr_bus.py --binary ./rift
```
