# Messaging logins

Use a distinct principal for each service. The principal name determines
stream consumer ownership. The authenticated name also binds a backend
to its players, context reports and [server state](messaging.md#built-in-requests).
Keep tokens out of configuration files, logs and support bundles.

## Manual principals

For a fixed backend called `lobby` and a separate worker, set two different
secrets in the proxy's environment. Supply each client with only its own
secret and the certificate or CA it should trust.

```lua
messaging = {
  listen = "127.0.0.1:7443",
  certificate = "broker.pem",
  private_key = "broker.key",
  principals = {
    { name = "server.lobby", token_env = "RIFT_LOBBY_TOKEN", preset = "backend" },
    { name = "billing", token_env = "RIFT_BILLING_TOKEN",
      publish = { "billing.receipts", "_INBOX.>" },
      subscribe = { "billing.orders", "_INBOX.billing.>" } },
  },
},
```

Names are case-sensitive, 1–64 ASCII letters, digits, dots, underscores or
hyphens. Tokens must be distinct, 32–1,024 bytes each, with no control
characters. Generate them with a cryptographically secure random source,
for example `openssl rand -hex 32`. The broker supports 1,024 manual principals
and 1,024 distinct grants in each direction per principal after preset
expansion. Repeated grants are collapsed. Restart the broker to change the
manual principals, their grants or environment tokens.

## Backend preset

The preset requires a `server.NAME` principal. Add application subjects in
`publish` or `subscribe` as needed. The preset itself includes these grants.

| Direction | Subjects |
| --- | --- |
| Publish | `rift.perms.revision`, `rift.perms.hello`, `rift.perms.subject.get`, `rift.perms.subject.batch`, `rift.perms.groups.get`, `rift.perms.group.get` |
| Publish | `rift.perms.context`, `rift.perms.register`, `rift.perms.command`, `rift.perms.apply`, `rift.network.*`, `rift.server.state` |
| Subscribe | `rift.perms.update`, `rift.perms.update.>`, `rift.events.permissions`, `rift.perms.changes` |

The preset does not turn on `players` or `control`. A backend can report
its own state, request a transfer for a player currently on that backend
and submit a permission action as an authorized player there. It cannot
act as the permission console or force a global resynchronization.
[Permission replicas](permissions-backends.md) use the update subscriptions
and the [retained feed](messaging-storage.md#permission-change-feed) to
keep their local views current.

## Supervised instances

Enable a broker listener on the proxy and add `messaging` to a managed
server or service group. A group shares one policy, and each instance gets
a separate identity. You can omit `principals` when all clients are issued
by the supervisor. For example, inside a working proxy configuration, use
the following entries with a configured game template and certificate.

```lua
messaging = {
  listen = "127.0.0.1:7443",
  certificate = "broker.pem", private_key = "broker.key",
},
service_groups = {
  arena = {
    instances = 2,
    port_range = { 25601, 25602 },
    template = "game",
    command = { "java", "-jar", "server.jar", "nogui" },
    messaging = {
      preset = "backend",
      publish = { "game.arena.score" },
      subscribe = { "game.arena.round" },
    },
  },
},
```

The two logins are `server.arena` and `server.arena-2`. A launch policy
accepts `preset`, `publish` and `subscribe` only. Even `messaging = {}` gives
each launched game permission to publish `rift.server.state` and
`_INBOX.>` and subscribe to `_INBOX.server.NAME.>`. Additional inbox
subscriptions must remain under that instance's prefix. A manual principal
of the same name is a configuration error. Omit the launch policy entirely
if the game needs no broker login.

[`permissions = true`](managed-servers.md#install-permissions) on the server
implies the backend preset. It also starts a private loopback broker when
`messaging` has no `listen` setting.

Each launch gets a fresh token. On release the supervisor withdraws that
identity and closes its sessions. A restart issues a different token.
Changing grants on reload disconnects existing clients, which can reconnect
using the current launch token. A supervisor reattaching to a surviving
game preserves the game's login. The broker retains a verifier of the
token. The game receives the secret in its own environment.

| Variable | Value |
| --- | --- |
| `RIFT_SERVER_NAME` | Actual instance name |
| `RIFT_SERVER_GROUP` | Group name, or an empty string for a standalone managed game |
| `RIFT_SERVER_PORT` | Game port in decimal |
| `RIFT_BUS_ADDRESS` | `messaging.advertise` or the bound broker endpoint. An unspecified bind address uses loopback |
| `RIFT_BUS_ADDRESSES` | Comma-separated list starting with the local broker, provided when failover endpoints are configured |
| `RIFT_BUS_SERVER_NAME` | TLS name from `advertise_server_name`, the advertised host or `localhost` |
| `RIFT_BUS_CERT` | Path to `rift-bus.pem` in the game's working directory, containing public certificate blocks from `messaging.ca` or the broker certificate |
| `RIFT_BUS_TOKEN` | Secret scoped to this launch |

The three `RIFT_SERVER_` variables are available even without a bus login.
Reserved values cannot be overridden by a game `env` table. Protect the
process environment and never copy the broker's private key into a game
directory.

## Failover brokers

On the owner, add up to 30 additional endpoints in `messaging.failover`.
Configure a common TLS identity using `advertise_server_name` and a CA
bundle that can verify every endpoint. For example, these fields go in the
owner's `messaging` table.

```lua
advertise = "owner.internal:7443",
advertise_server_name = "bus.internal",
ca = "bus-ca.pem",
failover = { "peer-b.internal:7443", "peer-c.internal:7443" },
```

For a plain backend that runs as a managed game on another peer, set
`cluster.services.owners = { lobby = "owner" }` on the alternate and give
it the same effective login policy with
`messaging.delegated = { lobby = { preset = "backend" } }`. For a distributed
service group or movable named server, configure the same launch policy on
every eligible host. On an ingress-only proxy, use `messaging.delegated`
with each backend name that should accept failover connections. For example,
these two entries follow their respective owners through moves.

```lua
delegated = {
    arena = { preset = "backend" },
    ["arena-2"] = { preset = "backend" },
},
```

Grant names and order must agree. Each entry requires a remote service
owner. A peer with a launch definition for the game sets its grants in
that definition, even when another host currently runs the game.

The owner supplies a verifier for the current launch over the authenticated
peer link. An alternate must have received that verifier and have matching
grants. A stopped or replaced game loses its sessions and its old token
stops working.

With `cluster.storage_path` and [`keep_running = true`](managed-servers.md),
an alternate can keep an existing connection and accept a reconnect while
the owner's proxy is down. The surviving peers need a Raft majority and
the same active registration. If they lose quorum during the outage, the
alternate pauses delivery and refuses new logins until quorum returns.
After three seconds without a fresh confirmation, the alternate closes
the sessions and needs the owner to supply the verifier again. Other
launches and clusters without Raft still require a live link to the owner.

An alternate that already knows a kept launch can also restart while the
owner is down. It stores the verifier and the launch's probe key in
encrypted `.rift-broker-logins` inside its private `cluster.storage_path`.
The file contains no game tokens. It is local to this member and excluded
from Raft snapshots and portable backups. Keep the directory out of game,
template and backup trees. Never copy this file to a replacement member.

On restart, the alternate consumes that file and refuses logins until it
has a majority, the same committed registration and a fresh reply from
the original keeper. A missing or unreadable file, a changed owner,
endpoint or grant list, or a withdrawn delegation requires a new
confirmation from the owner. Disabling the delegation and enabling it
again also requires a new confirmation.

Allow private UDP traffic from the alternate to the game host for this
check. The keeper binds a separate ephemeral port on the configured game
IP and answers authenticated challenges only while the same child is
running. A challenge cannot control the game or extend `keep_timeout_ms`.
The keeper's control socket remains on loopback. Games still running
under an older keeper gain this protection at their next launch.
Player admission, operations and self reports still require a service
link to the owner. Never configure a permanent token with the same
principal name to simulate failover.

Broker failover gives clients another connection endpoint. A
[local retained consumer](messaging-storage.md#consumer-state), including a
permission change cursor, belongs to its original broker. Use [replicated
streams](messaging.md#replicated-streams) to share user stream cursors
between brokers.
