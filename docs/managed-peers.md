# Run managed games across hosts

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

## Scale a group across hosts

Suppose `alpha` accepts player traffic and `bravo` and `charlie` can each run
two arenas. Include all three identities in the cluster. In the following
Lua module, `config` already contains the listener, peer and certificate
settings for this machine. Use the same ordered `hosts` and scaling policy
everywhere. Give only the game hosts a template and a working directory.

```lua
local name = config.cluster.peer
local arena = {
    hosts = {
        { peer = "bravo",   address = "10.20.0.12", port_range = { 25600, 25601 } },
        { peer = "charlie", address = "10.20.0.13", port_range = { 25600, 25601 } },
    },
    placement = "spread",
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
    config.cluster.services.capacity = { max_instances = 2, memory_mb = 3072 }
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
fill. In this example the first four slots have these permanent owners.

| Member | Owner | Game endpoint |
| --- | --- | --- |
| `arena` | `bravo` | `10.20.0.12:25600` |
| `arena-2` | `charlie` | `10.20.0.13:25600` |
| `arena-3` | `bravo` | `10.20.0.12:25601` |
| `arena-4` | `charlie` | `10.20.0.13:25601` |

Use distinct peer names and literal private or loopback IPs. Write IPv6
addresses without brackets. Each endpoint must be unique. A group can span
up to nine hosts. If you set `scaling.max_instances`, allow at least one
slot per host. The total limit of 64 backends includes unregistered slots.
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
count player reservations across peers. When another instance is needed,
`placement = "spread"` (the default) prefers the reachable host with the
fewest allocated games. Use `"pack"` to fill the busiest host first.
Ties follow slot order. Each owner checks capacity again before accepting a new hold.
When proxies race for a last place, the group route can try another member.
The owner's capacity limit also applies to queue bypasses.

With automatic scaling, the first admitted player can wake a zero-minimum
group. Each owner uses fresh reservation counts and queue demand to plan
spares and retire idle games. A pending player may have to wait for the
owner's cooldown as well as startup. Size `wait_timeout_ms` accordingly.
Hosts can briefly disagree on how many spare instances are needed after
a disconnect. They reconcile as status reports arrive. Each slot has a
single owner throughout. Other hosts can accept new players during an
outage, but an existing world stays on its original host.

For manual membership replace `scaling` with `instances = 0` or the desired
initial count. A controller can then register games with `create`.

### Limit allocations on an owner

Set either or both limits in `cluster.services.capacity` on each game host.
`max_instances` allows 1 through 64 local allocations and `memory_mb` sets
the total reservation in MiB. An omitted limit is uncapped. The example
above reserves 1536 MiB per game, leaving space for two games per host.

The limits cover **all locally managed games** on that host. A named game
always counts. A group slot counts while registered, including when stopped
or asleep, or while reserved during a cooldown. A retiring game keeps its
charge until it stops and finishes any pending deletion. Removing a member
releases its allocation. The initial registrations of a manual group and
any saved registrations must fit at startup. Automatic minimums can use
other hosts with free capacity.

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
limit in the response means no cap was configured.

## Configuration rules

| Setting inside `cluster.services` | Behavior |
| --- | --- |
| `exports` | A dense list of unique, case-sensitive names from this host's `managed_servers`. Every authenticated member may request these games. Other games stay private. |
| `owners` | Maps an existing plain backend name to a configured peer name. Each name has one owner. Use `hosts` inside a service group for its generated members. |
| `groups` | Maps each group hosted here to a table with an optional dense `controllers` list of unique remote peer names. Omit this setting on a proxy with no local group slots. |
| `capacity` | Optional [host-wide budget](#limit-allocations-on-an-owner) with `max_instances` and `memory_mb`. |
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
intact. Service maps are local to each peer. No Raft store is required.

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
Each entry in `services` has the server name, owner, status, joined
`players` and total `reservations`. The owner reports combined demand.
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
```

Omit the peer from `create` to choose a host automatically. Omit it from
`group stop` or `group start` to target all owners. That requires reachability
and control on every host. A group stop drains occupied games. A single
member stop, restart or removal requires an empty game. In these commands
`stop arena` targets the first slot and `group stop arena` drains the group.

Requests are asynchronous. Inspect `operation` and `result` per host in
`groups` or per slot in `cluster`. A request moves from `queued` to `sent`
and then to `accepted` or `refused`. The owner rechecks its local rules.
After acceptance, watch the process state for completion. Losing the link
can cancel a queued request (`cancelled`) or leave a sent request with
an `unknown` outcome. Each host acts independently. Check actual state on
each owner before retrying. Rift never replays a lost operation.

Use `logs`, `console`, `backup` and `restore` on the owner. Named servers
outside a distributed group also require owner-local lifecycle commands.
Process arguments, paths, environment variables, console commands and
backup contents stay on the owner.
