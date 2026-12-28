# Run managed games across hosts

For a game-only host, use [`rift node`](nodes.md). It connects to a
controller without a player listener or cluster membership. This guide
covers hosts that also participate in the proxy cluster.

A Rift proxy can wake a named [managed server](managed-servers.md) on another
Rift host or [scale a group across hosts](#scale-a-group-across-hosts).
The game host owns the child process, working directory and console.
Joining players still reach the game over ordinary Minecraft TCP. Short
reservation and readiness messages use the existing authenticated
[cluster connections](clustering.md#configure-membership). No extra control
listener or shared filesystem is needed.

This is optional. Leave out `cluster.services` for the usual local supervision
and direct connections to plain backends.

## Configure an owner and a proxy

Suppose players enter through `alpha` at `10.20.0.11`. The game runs beside
`bravo` at `10.20.0.12`. Prepare both cluster identities and set the same
`RIFT_CLUSTER_TOKEN` on both hosts. Allow the peer UDP port in both directions.
Use one common Minecraft forwarding configuration on the proxies and the game.
The game port must be reachable **only from trusted proxy hosts**. Put it
behind a firewall on a private network or a protected tunnel. The cluster
transport protects control messages. It does not carry the game connection.

On **bravo**, place the prepared world under `servers/survival`. Set
`server-ip=10.20.0.12` and `server-port=25566` in its existing
`server.properties`. Use a Java runtime and game compatible with your
deployment. The following example retains a local player listener so this
instance can also function as a proxy.

```lua
return {
    listeners = { local_game = "127.0.0.1:25565" },
    backends = { survival = "10.20.0.12:25566" },
    routes = { local_game = "survival" },
    managed_servers = {
        survival = {
            directory = "servers/survival",
            command = { "java", "-Xmx2G", "-jar", "server.jar", "nogui" },
            start_on_connect = true,
            start_timeout_ms = 90000,
            idle_timeout_ms = 300000,
        },
    },
    cluster = {
        peer = "bravo", group = "games",
        listen = "10.20.0.12:7444",
        peers = { alpha = "10.20.0.11:7444" },
        certificate = "bravo.pem", private_key = "bravo.key", ca = "ca.pem",
        services = { exports = { "survival" } },
    },
}
```

On **alpha**, configure the matching name as a plain backend. It has no
local launch recipe. The address and port come from alpha's own configuration.
The remote response cannot redirect the connection.

```lua
return {
    listeners = { game = "10.20.0.11:25565" },
    backends = { survival = "10.20.0.12:25566" },
    routes = { game = "survival" },
    cluster = {
        peer = "alpha", group = "games",
        listen = "10.20.0.11:7444",
        peers = { bravo = "10.20.0.12:7444" },
        certificate = "alpha.pem", private_key = "alpha.key", ca = "ca.pem",
        services = {
            owners = { survival = "bravo" },
            wait_timeout_ms = 100000,
        },
    },
}
```

These examples assume a private test network. Configure player authentication
and forwarding before accepting public traffic. Run `rift check rift.lua`
on each machine, then start each instance with `rift --config rift.lua`.
A configuration check validates the local settings without starting a game.
A successful live exchange confirms that the named owner exports the server.

Add further proxies by including their identities and addresses in each
member's peer table, with the same `owners` entry on each proxy that routes
players to this game. Use a single owner per world. A node may both export
its own games and request other games from peers.

## Use one replicated configuration

With [`cluster.configuration = true`](cluster-configuration.md#shared-settings),
keep `managed_servers`, `service_groups` and `templates` identical on all
peers. Put the launch command and working directory in the shared definition.
Use `rift.peer` to select the local `cluster.services` policy. For the
`survival` server above, give every peer the same `managed_servers.survival`
table and set the service policy like this.

```lua
if rift.peer == "bravo" then
    config.cluster.services = { exports = { "survival" } }
else
    config.cluster.services = { owners = { survival = "bravo" } }
end
```

Declare `owners` on **every** consumer of a plain named export. Without
that mapping a named game with no `hosts` list is a local managed server.
For a group or mobile game, the shared `hosts` list determines where it
can run. The listed hosts must opt in under `cluster.services.groups`.
Ingress peers validate the shared launch settings and retain only routing
information. They receive no local worker or instance messaging login.
The replicated Lua file reaches every member, so keep secrets out of
launch arguments and environment values in that file.

## Scale a group across hosts

Suppose `alpha` accepts player traffic and `bravo` and `charlie` can each run
two arenas. Include all three identities in the cluster. In the following
Lua module, `config` already contains the listener, peer and certificate
settings for this machine. Use the same ordered `hosts` and scaling policy
everywhere. This example uses separate configurations. For a replicated
configuration, move `config.templates` and all `arena` assignments outside
the host condition.

```lua
local name = config.cluster.peer
local arena = {
    hosts = {
        { peer = "bravo",   address = "10.20.0.12", port_range = { 25600, 25601 } },
        { peer = "charlie", address = "10.20.0.13", port_range = { 25600, 25601 } },
    },
    nodes = { labels = { "games" } },
    placement = "least_memory",
    balance = "least_players",
    scaling = {
        min_instances = 0,
        capacity_per_instance = 10,
        target_occupancy_percent = 80,
        cooldown_ms = 5000,
    },
}
config.backends = {}
config.routes = { game = "arena" }
config.service_groups = { arena = arena }
config.cluster.services = { wait_timeout_ms = 150000 }
if name == "bravo" or name == "charlie" then
    config.cluster.services.groups = { arena = { controllers = { "alpha" } } }
    config.cluster.services.labels = { "games" }
    config.cluster.services.capacity = {
        max_instances = 2, memory_mb = 3072, min_free_disk_mb = 1024,
    }
    config.templates = { match = { directory = "assets/seed", server_jar = "assets/server.jar" } }
    config.managed_state = "state/instances.json"
    arena.template = "match"
    arena.reservation_mb = 1536
    arena.directory = "games/{name}"
    arena.storage = "persistent"
end
return config
```

Ports are inclusive. Rift takes one slot from each host in order, then
repeats until it reaches the slot limit. Shorter ranges drop out as they
fill. The first four slots in this example start with these assignments.

| Member | Owner | Game endpoint |
| --- | --- | --- |
| `arena` | `bravo` | `10.20.0.12:25600` |
| `arena-2` | `charlie` | `10.20.0.13:25600` |
| `arena-3` | `bravo` | `10.20.0.12:25601` |
| `arena-4` | `charlie` | `10.20.0.13:25601` |

Use distinct peer names and literal private or loopback IPs. Write IPv6
addresses without brackets. Each endpoint must be unique. A group can span
up to 255 hosts. The total limit of 1,024 backends includes unregistered
slots. Reserve at least one endpoint per host. The group-wide
`scaling.max_instances` can be smaller than the number of hosts.
Keep the group name, effective slot layout, placement, balance and scaling
or initial instance settings identical across peers. A different layout or policy
produces `not_exported` for that group. Use [the same queue configuration
on all peers](clustering.md#enable-durable-state) for shared queues.

Every owner must export the group in `cluster.services.groups`. Set
`arena = {}` inside that table to allow reservations without remote
operator control. Add a `controllers` list to authorize the named peers'
server administrators to manage these slots. A controller can request
removal, including deletion of [disposable instances](managed-servers.md#provision-from-a-local-template).
Grant this access only to trusted peers. Keep independent registration
state and game directories on each host.

### Try the loopback example

Use a fresh copy of the [three-peer demo](clustering.md#try-three-peers-on-one-machine).
Before starting any peer, change `require("local_cluster")` to
`require("game_hosts")` in the three top-level Lua files. Place a compatible
jar in `$DEMO/assets/server.jar` and your accepted `eula.txt` in
`$DEMO/assets/seed/`. The [example module](../examples/cluster/lua/game_hosts.lua)
uses different ports for the two local owners. Start the three proxies,
connect to port 25565 and inspect `rift admin groups` on alpha. The first
join starts an arena without installing any game in alpha's directory.

### Placement and scaling

Route players to `arena` to use the whole group. A numbered destination
such as `arena-2` selects only that registered member. Both
[`least_players` and `fill`](managed-servers.md#route-and-scale-service-groups)
count player reservations across peers.

Use `hosts` to define the available endpoints. The optional group field
`nodes` filters those endpoints for new registrations and incoming moves.
All participants must agree on the selector and placement policy.

```lua
arena.nodes = { names = { "bravo", "charlie" }, labels = { "games", "ssd" } }
arena.placement = "least_memory"
```

This group needs both labels and one of the listed names. Omit either
filter, or use `nodes = { "charlie" }` for names alone. Each host advertises
up to 32 unique labels in `cluster.services.labels`. Each label is at most
32 ASCII characters, starts with a letter or digit and can contain letters,
digits, underscores, dots and hyphens. Reloading a host's labels affects
new placements. Existing games stay on their host.

| Group `placement` | Choice among reachable, eligible hosts |
| --- | --- |
| `"least_memory"` | Most memory left for new games. Rift uses the smaller of the remaining budget and measured available memory. This is the default with `nodes`. |
| `"fewest_instances"` or `"spread"` | Fewest allocated games. The default without `nodes` is `"spread"`. |
| `"pack"` | Most allocated games. |

Memory ties favor the host with fewer allocations. Remaining ties follow
slot order. Each owner checks capacity again before accepting a new hold.
When proxies race for a last place, the group route can try another member.
The owner's capacity limit also applies to queue bypasses.

With automatic scaling, the first admitted player can wake a zero-minimum
group. Each owner uses fresh reservation counts and queue demand to plan
spares and retire idle games. A pending player may have to wait for the
owner's cooldown as well as startup. Size `wait_timeout_ms` accordingly.
Hosts can briefly disagree on how many spare instances are needed after
a disconnect. They reconcile as status reports arrive. Each slot has a
single owner throughout. Persistent groups avoid automatic scale-down
while an owner is unreachable. An existing persistent world stays on its
original host until you explicitly move or restore it.

#### Spare ports and host outages

Set aside extra ports on each host to cover outages. With the four ports
above and `min_instances = 2, max_instances = 2`, Bravo can run `arena`
and `arena-3` while Charlie is offline. When Charlie returns, the two
games on Bravo keep their players and names. With `max_instances = 1`,
either host can run the group's one game. The selector and each host's
remaining memory, disk and instance budget still apply.

When a multi-host group has more reserved ports than allowed instances,
each allowed place needs a short-lived permit. The owners renew permits
through authenticated service heartbeats. A majority of non-witness peers
must have matching group settings and be reachable. Durable clusters use
the non-witness Raft voters and also need a current Raft quorum. For two
game hosts, include a third voting peer such as the ingress proxy to keep
allocating after losing one host. Single-host groups and groups that can
use all their reserved ports have no extra voting requirement.

Allow several seconds for discovery or an expired permit to be reassigned.
A host that loses its majority stops advertising those games for new
logins and starts no more copies. Connected players keep playing. A
returning host waits for a permit before launching a saved registration.
If the group is already full, Rift retires obsolete, empty disposable
registrations after the recovery grace period. Persistent registrations
wait on their original host and retain their files. On each host,
`rift admin servers` reports `waiting_for_capacity` for those registrations.
Check `rift admin groups` for the group ceiling, each host's reserved slots
and `can_create` before requesting a specific host.

For manual membership replace `scaling` with `instances = 0` or the desired
initial count. On the first startup, game hosts discover the other owners
before placing the requested count. Startup with saved state restores the
recorded memberships, including removals. A controller can register more
games with `create`.

### Limit allocations on an owner

Set `cluster.services.capacity` on each game host. `max_instances` caps the
number of local allocations and `memory_mb` caps total reservations in MiB.
Both limits are optional. The example above reserves 1536 MiB per game,
leaving space for two games per host.

`min_free_disk_mb` sets the free space required on the filesystem containing
the configuration directory. The default is 1024 MiB. Set it to zero to
disable this check. Reloading the disk threshold affects new registrations
and incoming moves. A full host can still serve existing games.

The limits cover **all locally managed games** on that host. A named game
always counts. A group slot counts while registered, including when stopped
or asleep, or while reserved during a cooldown. A retiring game keeps its
charge until it stops and finishes any pending deletion. Removing a member
releases its allocation. Saved registrations must fit the configured
budget at startup. Automatic minimums can use other hosts with free capacity.

Set `reservation_mb` on the owner's game or group to include JVM and plugin
overhead. The default uses the configured Java heap or 1024 MiB for a
custom command. A Linux cgroup memory limit sets a lower bound for this
reservation. With a custom command and a cgroup memory limit, that limit
is the default. These settings account for planned usage. Use [Linux
restrictions](managed-servers.md#optional-linux-restrictions) to enforce
runtime memory limits.

If a host cannot fit a new game, it reports the unregistered slot as
`blocked` and rejects new allocations. The group can use another host.
Check `allocated_instances`, `allocated_mb`, `instance_limit` and
`memory_limit_mb` under `rift admin groups` on a reachable peer. A zero
limit in the response means no cap was configured. Check `matches_nodes`,
`low_disk` and `can_create` to see whether a new registration can fit.
`create` reports the reasons when no host qualifies.

### Read host measurements

`rift admin nodes` and **Host scheduling** in the dashboard show the
latest host reports. Each host samples once every two seconds at most.

| Field | Meaning |
| --- | --- |
| `memory_total_mb`, `memory_available_mb` | Physical memory and the amount available to new processes. Linux reads `MemAvailable`. Windows uses the available physical memory reported by the OS. |
| `memory_headroom_mb` | MiB available for a new reservation after both memory checks. Keep setting a budget for games whose heaps grow gradually. |
| `cpus`, `load`, `load_per_cpu` | CPUs available to Rift, one-minute load average and average load per CPU. |
| `disk_total_mb`, `disk_free_mb` | Filesystem capacity and space available to the service account. |
| `warnings` | Load greater than one process per CPU or free disk below the host's threshold. High load alone does not block placement. |

Unavailable measurements are `null`. For example, macOS reports total
memory and load. On that platform placement uses the configured memory
budget. Windows omits load. An offline host's last report is informational
and cannot qualify it for new work.

## Configuration rules

| Setting inside `cluster.services` | Behavior |
| --- | --- |
| `exports` | A dense list of unique, case-sensitive names from this host's `managed_servers`. Every authenticated member may request these games. Other games stay private. |
| `owners` | Maps an existing plain backend name to a configured peer name. Each name has one owner. Use `hosts` inside a service group for its generated members. |
| `groups` | Maps hosted groups and named games to tables with optional dense `controllers` lists of unique remote peer names. |
| `labels` | Host labels for [group selectors](#placement-and-scaling). |
| `capacity` | Optional [host limits](#limit-allocations-on-an-owner) with `max_instances`, `memory_mb` and `min_free_disk_mb`. |
| `wait_timeout_ms` | The requesting proxy's maximum wait for readiness after reserving capacity. Defaults to 120000 ms. Accepts 1 through 86400000. Leave room for the owner's startup timeout and a refresh. |

An exported backend may use a literal loopback address, a private IPv4 address
(`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`) or a unique local IPv6
address (`fc00::/7`). Use a concrete address assigned to the game host.
Template provisioning writes the chosen address and port. Other locally
managed backends and groups with a single top-level `port_range` retain the
loopback requirement.
A delegated backend may use DNS if every resolved destination is loopback
or private. Use loopback for tests on a single machine or a local tunnel.
Wildcard and public addresses are rejected.

Restart the affected instance to change service membership or wait settings.
A failed reload leaves active reservations and the previous configuration
intact. Normal service admission and lifecycle control use the peer links alone. Moving a world also requires Raft storage for a durable ownership decision.

## Admission and recovery

1. The proxy checks player access and reserves capacity through the usual
   queue. It sends its new demand to the owner, including the pending login.
2. The owner counts its local and remote reservations together and wakes a
   sleeping game once. Concurrent players wait for the same process. A
   manual stop, drain, maintenance or backup blocks new admissions.
3. Before dialing, even a warm game needs a fresh affirmative reply covering
   that join. A refused, unreachable or unexported owner cannot be bypassed
   by connecting directly. Normal fallback rules still apply.
4. A successful login promotes its hold to a joined player. A transfer keeps
   the old destination held until the new one succeeds. Cancellation, a
   denied login, a timeout and departure release the corresponding hold.

The proxy sends complete counts on change and every half second. A snapshot
replaces that peer's previous contribution. A new process identity retires
the old holds on its first roster. A failed link blocks new admissions on
detection, and status older than three seconds is unusable even if a link
appears connected. An owner that misses renewals for six seconds releases
only that peer's holds. The final release starts the normal idle countdown.
With `idle_timeout_ms = 0` the game stays online after the last departure.

A short control interruption can leave live game TCP sessions intact.
After a longer partition the owner cannot distinguish disconnected players
from an isolated proxy, so idle shutdown may eventually end those sessions.
Choose an idle timeout that accommodates expected network recovery. A
kept world reattached after a controller restart gets a six-second window
to recover live holds before idle shutdown. Shutdown drains remote holds
within the configured proxy shutdown deadline.

For strict cross-proxy capacity or identity limits, enable
[shared queues and claims](clustering.md#enable-durable-state). The wake
lease controls process lifetime. It never grants a queue seat, changes a
permission or clears a committed admission.

## Inspect and operate

With the [admin interface](admin.md) enabled, run `rift admin cluster`.
Each entry in `services` has a stable routing slot (`name`), its current
`instance_name` and `instance_id`, owner, status, joined `players` and
total `reservations`. The owner reports combined demand.
A requesting proxy reports its own counts. Subtract joined players from
reservations to find pending connections. For distributed groups,
`owner_players` and `owner_reservations` include other proxies' demand.

| Status | Meaning |
| --- | --- |
| `inactive` | Unregistered slot available for manual creation. |
| `available` | Unregistered slot that can be allocated on demand. |
| `sleeping` | Ready to accept a wake request. |
| `starting` | Startup is pending or waiting for the game port. |
| `running` | The owner has reported readiness and is accepting reservations. |
| `blocked` | Check the owner's budget, drain, maintenance, manual stop, startup policy, backup status or process failure. |
| `not_exported` | The owner did not export this name with the same group layout and policy. Check both configurations. |
| `unreachable` | The proxy has no fresh reply. Check peer identities, the token, both UDP paths and cluster membership. |

### Control a distributed group

Run `rift admin groups` for per-host reachability, registered and total
slots, pause state, available actions and the latest remote operation.
`rift admin servers` lists registered members with their owner. With the
`servers` admin permission on a controller, you can run these commands.

```sh
rift admin create arena charlie
rift admin start arena-2
rift admin restart arena-2
rift admin stop arena-2
rift admin remove arena-2
rift admin group stop arena bravo
rift admin group start arena bravo
rift admin group mode arena dev
rift admin group mode arena active
```

Omit the peer from `create` to choose a host automatically. Omit it from
`group stop` or `group start` to target all owners. That requires reachability
and control on every host. A group stop drains occupied games. A single
member stop, restart or removal requires an empty game. Use the current
instance name from `rift admin servers` for commands targeting a game.
A replacement can have a new name even when it uses its predecessor's
endpoint. For example, `stop arena-5` stops one replacement while
`group stop arena` drains the whole group.

Requests are asynchronous. Inspect `operation` and `result` per host in
`groups` or per slot in `cluster`. A request moves from `queued` to `sent`
and then to `accepted` or `refused`. The owner rechecks its local rules.
After acceptance, watch the process state for completion. Losing the link
can cancel a queued request (`cancelled`) or leave a sent request with
an `unknown` outcome. Each host acts independently. Check actual state on
each owner before retrying. Rift never replays a lost operation.

### Read logs and send console commands

The owner and any explicitly authorized controller can handle the commands
below. In the dashboard open **Console** and select the game and host.

```sh
rift admin logs arena-2
rift admin console arena-2 say The next match starts in five minutes
```

`logs` reads the last 64 KiB of the game log. For an incremental read,
pass the returned [byte cursor](admin.md#follow-a-managed-server-log) as
the next argument. The owner reads the same file for local and remote
requests. `console` queues one UTF-8 line of up to 4,096 bytes on a
running game. Grant the operator `logs`,
`console` or both and restrict the operator to the relevant groups.
The `servers` permission alone grants neither operation.

For a plain named export such as `survival`, add
`groups = { survival = { controllers = { "alpha" } } }` beside `exports`
on the owner. A controller with the `servers` operator grant can also
start, stop or restart that export. Only grant control to trusted peers.
The owner checks the authenticated peer, game definition and current
instance before dispatch.
If a command times out, check game state before retrying. Rift never
automatically replays a lost command.

The [backup interface](backups.md) can also operate on controlled peers.
Operators can use the owner's local interface without a controller grant.

## Maintain a game host

Use an operator with the `servers` grant on a controller. A host-wide
schedule change requires control over every distributed game hosted there.
The owner checks the grant again on arrival.

```sh
rift admin nodes
rift admin warm
rift admin warm arena-template
rift admin node cordon bravo
rift admin node drain bravo
rift admin node uncordon bravo
rift admin node plan --spread 10
```

- `warm` queues the same Git and game software cache checks used at launch,
  once per template on each reachable host. Supply a template name to
  limit the action. Existing game directories are left alone. Check each
  host's `templates` in `nodes` for `queued`, `warming`, `ready` or a failure.
- `cordon` blocks new registrations and incoming moves. Existing games still
  accept players. `drain` also stops admission to disposable games and
  removes them when the last player and pending reservation leave.
  Development groups are left alone. Persistent games remain available.
  Wait for `drained` before maintenance. `uncordon` permits placements again.
  Check `schedule_result` for the latest request on this controller. A
  disconnect can leave the result `unknown`. Verify the live schedule when
  the host reconnects.
- `node plan` uses the greater of the configured memory usage percentage
  and measured physical memory usage. It simulates up to 20 moves in order,
  honoring selectors, cordons, free slots, memory and disk limits. Each
  suggestion includes a command and the number of players to drain first.
  The default spread is 20 percentage points. Check `notes` for offline
  hosts and hosts without either a budget or a memory measurement.
  The plan makes no changes. Each actual move checks capacity again.

The HTTP resources `GET /api/nodes` and `GET /api/nodes/plan` return the
same reports. Use `GET /api/nodes/plan?spread=10` to set a target spread. Use `POST /api/command` for the commands above. Service
schedules survive restarts with a registration file or database.

## Move a game

Enable [durable cluster state](clustering.md#enable-durable-state) and keep
a majority available. Use a controller granted on both game hosts. Each
candidate supplies its own trusted launch definition. The template name,
storage policy and file layout must be compatible. Use `{name}` in group
directories and keep `{port}` in command arguments or environment values
only. A directory keyed by port cannot move.

```sh
rift admin drain arena-3 on
rift admin servers
rift admin move arena-3 charlie
rift admin nodes
rift admin drain arena-3 off
```

Wait for reservations and players to reach zero before requesting the move.
The destination must be reachable, schedulable and able to allocate the
instance. A group move exchanges the game's configured endpoint with an
unregistered slot on the destination. Rift prefers the same port when
available. Group and member names remain unchanged.

The command acknowledges the request. Watch `migration` in `nodes` or
`move` in the server record. During a move the group stops scaling, and
the owner refuses starts and new reservations for the moving member. The
owner stops the child before transferring its directory through the
authenticated link. The receiver verifies content hashes, builds a staging
directory and binds the restored files to the new endpoint. Both peers
keep launch authority fenced until the placement commits through Raft.
The destination then starts the game if it was previously running.

On a link where both peers advertise world metadata (feature bit 256),
the receiver preserves regular files' modification times at the destination
filesystem's precision. Unix hosts also preserve the ordinary read, write
and execute bits and the modification times of subdirectories. Rift skips
set-user-ID, set-group-ID and sticky bits. The destination keeps its own
private world root, ownership record and rebound server settings. When
moving through an older peer, the original transfer format keeps only the
executable flag. The launch environment always comes from the destination
host's [launch settings](managed-servers.md#launch-settings).

Use `rift admin move arena-3 --cancel` on the initiating controller before
the committing phase to cancel. A cancelled or failed transfer restores
the old owner's launch intent. A retry to the same host reuses matching
verified chunks in the sibling `.rift-move-NAME` cache. For a transfer
between peers, `total_bytes` and `total_files` come from an inspection of
the stopped world. Add `copied` and `reused_bytes` to see the progress.
`reused_files` counts whole files recovered from verified chunks.
If the transfer fails, check `error` before retrying. The cluster serializes moves and
retains committed placements across restarts without editing Lua. Preserve
the original topology in the configuration on every peer.

With `--keep-source`, the original files remain after success. Otherwise
Rift retires only an offline source with a matching ownership marker and
a directory basename equal to the game name. Check `source_cleanup` after
commit. It changes from `unconfirmed` to `removed` or `retained` when the
old owner reports the outcome. A retained directory has a `cleanup_error`.
A deliberate `--keep-source` reports `kept`. Inspect retained directories
before deleting any data yourself. Keepers and their private control
directories stay on their original host.

### Named games

Declare the following topology on all participants. The first entry
must match the configured backend. Each subsequent entry is a permitted
destination on the same game port. In this example the controller is
`alpha` and the game can run on `bravo` or `charlie`.

```lua
backends = { survival = "10.20.0.12:25566" },
managed_servers = {
    survival = {
        hosts = {
            { peer = "bravo", address = "10.20.0.12" },
            { peer = "charlie", address = "10.20.0.13" },
        },
        directory = "servers/survival",
        command = { "java", "-Xmx2G", "-jar", "server.jar", "nogui" },
        reservation_mb = 2560,
    },
},
```

With separate configurations, leave only the `hosts` array on the
ingress-only proxy. With a replicated configuration, keep the full
definition on every peer. In both cases set `services = {}` on the ingress
and use this block on both game hosts.

```lua
services = {
    groups = { survival = { controllers = { "alpha" } } },
},
```

Do not repeat a mobile game in `exports` or `owners`. With the game empty
use `rift admin move survival charlie`. The destination checks that its
configured port is free. In `servers`, `owner` gives the current host and
`configured_node` gives the original home. Existing plain exports stay
pinned to their owner.

### Recover a lost host

First fence the old host so it cannot serve a second copy, and confirm the
cluster still has quorum. Keep the old host in the topology. Use one of
these explicit recovery actions.

```sh
rift admin restore arena-3 latest --node charlie
rift admin restore arena-3 s3 latest --node charlie
rift admin restore arena-3 latest --from-here --node charlie
rift admin move arena-3 charlie --no-copy
```

The first two commands use the destination's local or S3 repository.
Replace `latest` with a snapshot ID to select an older version. With
`--from-here` the controller reads its repository and transfers the
restored tree. For `--no-copy` first restore a complete folder at the
configured destination path yourself. Rift validates the directory and
any ownership record before adopting it. Lost-host recovery leaves the old
files untouched. A returning owner applies the committed placement before
launching games. If a detached keeper still owns the former world, the
returning proxy authenticates the keeper against its previous local
endpoint and stops the child. Verify the replacement world and start it
if necessary.
