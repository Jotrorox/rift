# Deployment checklist

## Before accepting players

1. Enable [online authentication](authentication.md) and matching forwarding.
   Remove `RIFT_TEST_SESSION_URL` from the process environment.
2. Keep game server ports private. Bind local backends to loopback and
   restrict any remote backend to the proxy addresses that need access.
   For [games on another Rift host](managed-peers.md), allow only the
   expected peers on the cluster UDP port. The game TCP port needs its own
   access rules. Test the login path through the proxy.
3. Bind operator services and metrics to loopback. Assign each operator a
   separate token and only the [permissions](http.md#operator-accounts)
   needed for their work. The dedicated metrics listener is unauthenticated.
   The public status page is designed for aggregate information.
4. Use a dedicated operating-system account. Restrict write access to
   the working directory, Lua file, component modules, operator history,
   permission store, backups and cluster storage. Keep secrets in the
   service environment or dedicated key files.
5. Check the configuration with the account and environment that will
   start Rift. Confirm that the expected addresses appear at startup.
   Verify the [readiness probe](http.md#public-status), logins and moves
   before directing public traffic at a new instance.

## Limit address retention

Set `players = { record_ip = false }` in the top-level configuration
on all serving peers to omit addresses from new [directory
observations](database.md#player-directory). The next observation clears
that account's saved address. The setting preserves names, activity and
language preferences. Review retention of existing database copies,
Raft logs and backups separately. Live connection details and diagnostic
logs can still contain addresses.

## Set admission budgets

The following settings are one starting point. Size them for your
backends and shared client networks. Login attempts and TCP connections
have independent token buckets.

```lua
limits = {
    max_connections = 1024,
    max_connections_per_address = 64,
    max_players = 500,
    handshake_timeout_ms = 5000,
    connect_timeout_ms = 5000,
    idle_timeout_ms = 120000,
    buffer_size = 32768,
},
rate_limit = {
    per_ip_per_second = 20, per_ip_burst = 40,
    global_per_second = 200, global_burst = 400,
    max_ips = 65536,
},
login_rate_limit = { per_ip_per_second = 5, per_ip_burst = 10 },
```

| Setting | Default | Details |
| --- | --- | --- |
| `max_connections` | 16,384 | Includes handshakes and status requests |
| `max_connections_per_address` | 256 | IPv4 address or IPv6 /64, including players behind a shared gateway |
| `max_players` | 16,384 | Local player reservations, including pending first logins |
| `handshake_timeout_ms` | 5,000 | Deadline for each handshake and login start read |
| `connect_timeout_ms` | 5,000 | Backend connection and login deadlines, from 10 to 3,600,000 ms |
| `idle_timeout_ms` | 0 | Maximum idle time in play. Zero disables this deadline |
| `buffer_size` | 32,768 | Starting receive buffer size, from 1,024 to 8,388,608 bytes |

The three connection and player limits each accept 1–65,535. Each live
session may wait on two sockets. Rift stages up to 1,024 transfer logins
concurrently and keeps 1,024 I/O operations available for other work.
Additional transfers wait while the player's current server stays live.
Allow enough open files for both sockets per player, temporary transfer
connections, listeners, logs, and any local services.
Use [`cluster.max_players`](clustering.md) to set a separate admission
budget across several proxies. A process still enforces its own limits.

Either rate limit can be a table or a boolean. Rift enables the connection
bucket by default when a script or plugin handles routing, handshakes or
status. Otherwise it starts disabled. The login bucket is opt-in. Set
`rate_limit = false` to opt out or `true` to use the values shown above.
`max_ips` bounds per-address history independently of live connection
counts. Monitor rejection, authentication and queue metrics as you tune
the numbers.

## Accept a trusted load balancer

Rift supports PROXY protocol v1 and v2 on selected listeners. Use this
only where the trusted upstream sends the header before every Minecraft
handshake. The setting is independent of player forwarding to game servers.

```lua
proxy_protocol = {
    listeners = { "public" },
    trusted_proxies = { "192.0.2.10/32", "2001:db8:20::/64" },
},
```

Replace the example networks with the precise addresses of the balancers.
Rift verifies the immediate TCP peer before reading the header. Configure
network prefixes with zero host bits. When `listeners` is omitted, every
Minecraft listener requires a header. A malformed or missing header
closes the connection. For a trusted PROXY address, admission and
forwarding use the reported client address.

## Protect process credentials

On Linux, Rift clears the process dumpable flag at startup, before reading
credentials. The database worker, component worker and bundled LuaJIT
interpreter apply the same protection after launch. This disables core
dumps and restricts other processes under the same account from reading
memory and sensitive files such as
`/proc/PID/environ`. A failure to apply the flag produces a warning.
For a debugging session that needs a dump of the proxy, start it with
`RIFT_DUMPABLE=1`. Remove that setting and restart after debugging.
Treat any resulting dump as a copy of the service credentials.

Rift filters the [managed process environment](managed-servers.md).
A host variable used for a proxy credential stays excluded from automatic
inheritance through later reloads. A process using the same account can
still signal Rift or change writable files. Use separate service accounts
and filesystem permissions to isolate untrusted workloads.

## Protect state and extensions

Review Lua modules, component imports and managed-server executables.
Restrict who can edit these files and who can publish a configuration
from the dashboard. Use the [Linux process controls](managed-servers.md)
where available. A shared operator token or writable plugin directory
can expose more than a single game world.

Keep [database URLs](database.md), [S3 credentials](backups.md#mirror-snapshots-to-s3)
and [outbound HTTP headers](host-services.md) in the service environment.
Use credentials scoped to each service. Review who can change endpoint
addresses, issue remote decisions or deploy Lua. A [cluster deployment](cluster-configuration.md)
copies the main source into every member's log and local history. Protect
both, along with player records and any exported database copies.

Before starting a replacement controller, fence the former owner from
shared game directories. SQL ownership controls database writes. Both
controllers may still have access to game files. Follow the
[cluster recovery procedure](clustering.md#restart-and-recovery) when
replacing a group that has permanently lost its majority.

Keep restart procedures and backups for the proxy configuration, cluster
log, permission store and game worlds. Practice [restoring a stopped
server](backups.md) before relying on a schedule. Run the operator service
with a shutdown allowance that covers player drain and managed child
shutdown.
