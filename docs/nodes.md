# Game hosts with `rift node`

Run `rift node` on a machine that should start game servers without
accepting player connections or joining the proxy cluster. The agent
makes an outbound QUIC connection to each configured proxy. The proxy
routes players directly to the private Minecraft TCP ports on that host.
The agent has no player, admin, messaging or Raft listener and uses no
cluster membership slot.

Use [managed peers](managed-peers.md) when the same machine should run a
proxy or participate in replicated world moves. Both approaches use
[managed servers](managed-servers.md) and the same operator commands.

## Generate a setup

On a new controller, run this beside the controller certificate and key.
Replace the addresses with the proxy and game host addresses.

```sh
umask 077
rift node init east --address 10.20.0.12 --controller 10.20.0.11:7445 \
  --certificate proxy.pem --private-key proxy.key --ca ca.pem > east.setup
```

The command prints the controller and agent Lua files, environment values,
a systemd unit and installation instructions. It writes no files itself.
**Treat the output as a secret.** The redirected file above contains a
new random 32-byte token, encoded as 64 hex digits. If
`RIFT_NODE_EAST_TOKEN` is already set, the generator reuses it. Give every
host a different token. The default controller variable uppercases the
name and replaces dots and hyphens with underscores. For `east-1` it is
`RIFT_NODE_EAST_1_TOKEN`. Set `token_env` on a host entry to use a
different variable. The generator also reuses that binding when it reads
an existing controller file. Use letters, digits and underscores in an
environment name, starting with a letter or underscore. Agent processes
read `RIFT_NODE_TOKEN` by default.
Host and controller names are case-sensitive. Use 1 to 64 ASCII letters,
digits, dots, underscores or hyphens, starting with a letter or digit.
`local` is reserved. Tokens must contain 32 to 1024 printable ASCII bytes
without spaces. Choose a token suitable for an environment file.

For an existing controller, use `rift node init west --address 10.20.0.13
--game lobby`. This reads its `nodes` settings from `rift.lua`. Use
`--config FILE` for another file. For a wildcard listener, give both
`--config rift.lua` and the reachable `--controller HOST:PORT`. Merge the new host,
backend and ownership entries into your configuration. Keep existing
routes and credentials. See `rift node init --help` for all options.

The agent verifies the controller's certificate using the dial address
or an explicit `node.server_name`. A certificate for a DNS name must
match that name. A numeric address requires the corresponding IP subject
alternative name. The generator checks a locally available certificate
and key, name, validity dates and, for a single leaf, the supplied signing
CA. The live TLS handshake checks the chain. Copy the signing CA to the
agent and keep the private key on the controller. After TLS, both ends
prove possession of the host token for this connection and these names.

## Start a single game

This complete controller configuration accepts local test players.
Configure [online authentication](../examples/online.lua) before exposing
the player listener. Set the generated `RIFT_NODE_EAST_TOKEN` on the proxy.

```lua
return {
    listeners = { play = "127.0.0.1:25565" },
    backends = { survival = "10.20.0.12:25566" },
    routes = { play = "survival" },
    nodes = {
        name = "proxy", listen = "10.20.0.11:7445",
        certificate = "proxy.pem", private_key = "proxy.key",
        hosts = { east = {} },
        services = { owners = { survival = "east" } },
    },
}
```

On `east`, set `RIFT_NODE_TOKEN` to the same value and save the following as
`node.lua`. Prepare the server directory, Java runtime, server JAR, accepted
EULA and `server.properties`. Set `server-ip=10.20.0.12` and
`server-port=25566`. Match the proxy's forwarding configuration. Restrict
this TCP port to trusted proxy hosts. Allow outbound UDP from the agent
to port 7445 on the proxy. Use private IPv4, unique local IPv6 or loopback
addresses for managed games.

```lua
return {
    backends = { survival = "10.20.0.12:25566" },
    managed_servers = {
        survival = {
            directory = "/var/lib/rift-node/servers/survival",
            command = { "java", "-jar", "server.jar", "nogui" },
            start_on_connect = true,
        },
    },
    node = {
        name = "east", controllers = { proxy = "10.20.0.11:7445" },
        ca = "/etc/rift/ca.pem",
        services = {
            exports = { "survival" },
            groups = { survival = { controllers = { "proxy" } } },
        },
    },
}
```

Validate and run the proxy with `rift check rift.lua` and
`rift --config rift.lua`. On the game host, run the following.

```sh
rift check node.lua
rift node --config node.lua --watch
```

The host controls its own commands, directories, [templates](templates.md),
storage, process limits and backups. An exported name permits a proxy to
reserve a game and wake it. The additional `groups` entry grants operator
access for that game, including console, file and backup operations. Only
grant this to trusted controllers. File and console access can change the
code a game runs. The proxy's local operator permissions still apply.

For a service installation, put the agent configuration in
`/etc/rift/node.lua`, the CA in `/etc/rift/ca.pem` and the single
`RIFT_NODE_TOKEN=...` line in a root-owned `/etc/rift/node.env` with mode
0600. Create the `rift` system account and group. Install Rift and its
worker binaries together in `/usr/local/bin`. Install
[rift-node.service](../examples/rift-node.service) under
`/etc/systemd/system`, run `systemctl daemon-reload` and then
`systemctl enable --now rift-node`. Keep writable game data under
`/var/lib/rift-node`. The unit lets the supervisor stop children gracefully
and cleans up remaining processes when the service exits. Increase
`TimeoutStopSec` when you extend the drain and child stop timeouts.

## Share a service group

Add `west = {}` alongside `east` in the proxy's `nodes.hosts`, set its
unique credential, and configure both agents with the same controller
list. Put the following group definition on the proxy and both agents.
The names in `hosts` are the agent names. Keep the same host order, port
ranges, selectors and scaling policy on all machines.

```lua
local arena = {
    hosts = {
        { peer = "east", address = "10.20.0.12", port_range = {25600, 25601} },
        { peer = "west", address = "10.20.0.13", port_range = {25600, 25601} },
    },
    placement = "least_memory",
    scaling = { min_instances = 0, max_instances = 2,
                capacity_per_instance = 10, cooldown_ms = 5000 },
}
config.service_groups = { arena = arena }
```

Here `config` is the table your file returns. On the controller, route
players to `arena`. A group uses its host list for ownership. Keep
`nodes.services = {}` and `backends = {}` if there are no named games.
Add the launch recipe and controller grants only on the agents.

```lua
config.templates = {
    match = { directory = "/var/lib/rift-node/seed",
              server_jar = "/var/lib/rift-node/server.jar" },
}
config.managed_state = "/var/lib/rift-node/instances.json"
config.node.services.groups.arena = { controllers = { "proxy" } }
config.node.services.labels = { "games" }
config.node.services.capacity = {
    max_instances = 4, memory_mb = 8192, min_free_disk_mb = 1024,
}
arena.template = "match"
arena.directory = "/var/lib/rift-node/games/{name}"
arena.reservation_mb = 1536
```

Use the same trusted assets on each host. Agents can fetch configured
[Git templates and game downloads](templates.md). The controller forwards
sibling availability and host load, so agents can coordinate placement
without connecting to each other. When the instance limit is below the
number of available ports, the owner needs a short-lived capacity grant
from a majority of its configured controllers. Keep the same controller
set on every agent in that group. A lost majority prevents new allocations.
Use either agents or cluster peers for all hosts of one group.

## Connect several proxies

Set `node.controllers` to a map such as
`{ alpha = "10.20.0.11:7445", beta = "10.20.0.14:7445" }`. Give both
proxies the same token for this agent. Each proxy uses its own TLS
certificate and listener. Grant controls to selected names under
`node.services.groups`. Each connection contributes its own demand.

On a [clustered proxy](clustering.md), `nodes.name` defaults to
`cluster.peer`. Put `services` in `cluster.services` and keep
`nodes.listen` separate from the messaging and cluster UDP ports. A
witness cannot serve as a controller. The agent has no cluster token,
membership disk or replicated log.

## Operate and recover

With the [operator API](operations.md) enabled on a controller, inspect
`rift admin nodes`, `rift admin cluster`, `rift admin groups` and
`rift admin servers`. For example, run `rift admin start survival`,
`rift admin console survival say Hello` and `rift admin logs survival`.
A controller with grants for every hosted game can use
`rift admin node cordon east`, `rift admin node drain east` and
`rift admin node uncordon east`. Cordon prevents new placements.
Drain also retires empty disposable games. [Managed peer
operations](managed-peers.md) describe the remaining controls.

The agent retries failed connections. Existing game processes can stay
up through a controller restart. A lost controller's demand expires in
six seconds or when a new process authenticates under its name. A proxy
withdraws a disconnected game from new admissions. Check the names, UDP
route, signing CA, certificate name and token if authentication fails.
`rift check --strict` checks the controller bind and reports unavailable
agents when the running controller publishes its health.

Use `--watch` for reloadable game settings. A controller can reload
`nodes.hosts` to admit a new host or remove an unassigned one.
Removing a host with assigned games rejects the entire reload. To
rotate a token, stage the new value in another environment variable
on both machines before starting the services. Change `token_env`
and reload both files. This invalidates only that agent's old session.
An already running process retains the environment it started with.
Restart affected processes for changes to listener identity, controller
lists or service ownership. Drain games first. Replicated world placement changes
and delegated cluster broker logins require full [game
peers](managed-peers.md).
