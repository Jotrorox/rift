# Day-to-day operations

The commands below assume a configured [local admin listener](admin.md) and
its token in the current shell. On the [dashboard](http.md), use **Overview**
for the admission state and routes, **Players** for connections and
**Operations** for maintenance, reload and shutdown.

## Inspect the proxy

```sh
rift admin status
rift admin players
rift admin servers
```

Check `ready` before sending traffic to this process. If it is false,
`admission` tells you why. For example, `connection_limit` means the active
connection count has reached its limit and `no_backend` means there are
no available destinations. The [readiness probe](http.md#public-status)
exposes the same decision without player data or the detailed reason.

For a specific route, compare the listener and hostname with the selected
backend in `status`. Look at `available`, `healthy`, `draining`, `players` and
`queued`. A reachable backend can be draining. A managed server that can
start on demand may be available while its process is stopped. Check
`servers` for its process state, pending work and last error.

## Drain a backend and move players

To service just the `games` backend, leave the rest of the proxy open.

```sh
rift admin drain games on
rift admin players
rift admin message Alice 'Moving you to the lobby for maintenance.'
rift admin transfer Alice lobby
rift admin players
rift admin status
```

Draining blocks new attachments and leaves current players connected.
Draining a service group also prevents its members from receiving new
attachments through that group. Wait for players to leave or transfer them
to another available server. A player target can be a name, dashed UUID or
quoted local connection ID such as `'#42'`.

Use `drain arena on` for the whole group or `drain arena-3 on` for that
numbered game. A game keeps its drain across configuration reloads and
game server restarts. Removing the registration ends that game's override. Its
replacement follows the configured slot policy. A group drain stays in
effect across replacements, and `drain arena off` works even when the
group is empty. The same names work with `cluster cordon` and
`cluster uncordon` for a replicated change.

The admin command and HTTP player transfer endpoint wait for the client
to enter the destination world. This also applies when another peer owns
the session. The session checks access, hooks and capacity before attaching
the new backend. A rejected preflight can leave the original connection
running. A failure during the client's world transition can end the session.
The API returns HTTP 409 for a refusal or a failed move. If the owner
disconnects or the 35-second confirmation deadline expires, the outcome
may be unknown. Check `rift admin players` before retrying or stopping the
old server. During a rolling upgrade the owner must support confirmations.

For a [managed server](managed-servers.md), wait for `reservations` to reach
zero. This count includes attached players and pending connections. A
manual stop pauses automatic startup. Use these commands in stages.

```sh
rift admin stop games
rift admin servers
# Wait for "stopped" before doing the maintenance.
rift admin start games
rift admin servers
rift admin logs games
# Wait for "running" and check the backend before reopening it.
rift admin drain games off
rift admin status
```

To monitor startup, open [**Console**](http.md#managed-server-console)
and enable **Follow logs**, or pass the returned byte cursor to
`rift admin logs games CURSOR`.

Take a [backup](backups.md#take-a-snapshot) before a change that could
affect world data. A persistent game with a configured repository can
stay online while Rift flushes saves and copies changed files. For a
[restore](backups.md#restore-a-snapshot), drain the server first and wait
for players and pending connections to leave. Rift stops a running game
and restarts it afterward. Check that the job has returned to `idle`
and inspect `last_error` before reopening admission.

## Pause logins on the whole proxy

```sh
rift admin maintenance on
rift admin status
# Complete the work, then reopen admission.
rift admin maintenance off
rift admin status
```

Existing players remain connected and Minecraft server-list pings continue.
An explicit operator choice, including `off`, survives reloads on that
process. On restart the configuration supplies the initial values. Cluster
control settings are restored from the replicated store. Put long-lived
restrictions in the configuration.

To admit staff during maintenance, set `maintenance_permission` to a
permission node. Rift checks it after verifying the login identity and
again if the backend had to start. This exception does not bypass a
backend drain, capacity checks or a proxy shutdown. Use online mode before
relying on a player's identity.

```lua
maintenance = true,
maintenance_permission = "staff.maintenance",
draining = { "games" },
```

## Publish or undo configuration changes

Use **Configuration** in the dashboard or the
[CLI configuration editor](admin.md#edit-or-restore-a-configuration) to
validate a draft against the running process, retain the previous source
and detect conflicting edits. On a standalone proxy, `rift admin config`
returns the running source and its SHA-256 `revision`. When the file
differs, check `disk_revision` before [replacing it](admin.md#edit-or-restore-a-configuration).
The numeric `generation` from `rift admin status` identifies the current
live configuration in this process.

If another deployment tool manages the file, keep a separate copy of the
previous version. The operator archive includes successful file reloads.
Validate the candidate in its destination directory with the same environment and
file access as the service. In this example the live file is `rift.lua`.

```sh
rift check rift.lua.next &&
    rift admin config validate rift.lua.next &&
    mv rift.lua.next rift.lua &&
    rift admin reload
rift admin status
```

`rift check` validates a fresh startup. The running proxy additionally checks
whether it can apply the change live. The second command needs the `config`
grant and the reload needs `reload`. If a reload fails, the previous
configuration stays live. Look for the error in the proxy log and repair
the file on disk before restarting.

On Linux and macOS, send `SIGHUP` to reload a file-based configuration.
In a Windows console press **Ctrl+Break**. Ctrl+C starts shutdown.
The process keeps existing connections. A rejected edit leaves the previous
configuration in effect. Use `rift admin reload` on any platform for an
immediate response.

Start with `rift --config rift.lua --watch` to reload automatically after
the main file changes. Rift polls every 250 ms and waits for two matching
file timestamps and sizes. It retries a rejected edit after the next file
change. With watching enabled, omit the manual reload after replacing the
file. Use `rift admin reload` for changes confined to a Lua module, plugin
or certificate file.

| Change | How it takes effect |
| --- | --- |
| Routes, unmanaged backend addresses and removals, access settings, limits, Lua hooks and plugins | Reload. Existing sockets stay connected. A route change alone does not move players. |
| Web grants, operator token variable names and renewed TLS files | Reload. The running process must already have the new variables. |
| Admin, web, public status or metrics addresses and web TLS | Reload. A bind failure leaves the existing services in place. |
| Component code, worker settings, template recipes and compatible group changes | Reload. Check [plugin](plugins.md) and [game](managed-servers.md) lifecycle rules before changing a running service. |
| Gameplay listeners, online authentication mode, incompatible launch settings, managed state, database or backup policy | Restart. |
| [Network player limit and peer timeouts](clustering.md#change-network-limits) | Deploy a shared edit or reload each voting member with the same values. |
| Broker transport and other cluster settings | Check the [cluster rollout rules](cluster-configuration.md#roll-out-a-change-that-needs-a-restart). Some settings are fixed for the lifetime of a Raft group. |

Remove references to a retired backend from routes, fallbacks and policies
in the same edit. Players there can finish or transfer out. With
[replicated queues](clustering.md#queue-reservations), deploy the edit
through shared configuration or reload every voter. Existing reservations
follow the backend name across changes to the list order.

## Recover from a backend failure

Configure recovery paths in the root Lua table. This example sends a
failed initial connection to `games` to the lobby. Players who lose a
backend during play also have a hub to return to.

```lua
network = { hubs = { "lobby" } },
fallbacks = { games = { "lobby" } },
```

When a route names a service group, Rift can try the next eligible
registered member if a game fails to start, reports an incompatible
version during discovery, or loses its connection before Login Success.
A configured group version applies to every member. A numbered destination
selects only that game. An explicit login refusal stops retries. Once
the client receives a login plugin or cookie request, a connection
failure ends that login.

Each member inherits its group's fallbacks after its own, with duplicates
skipped. During play, Rift tries the configured hubs before these fallbacks.
It skips the current server and still checks draining and access rules.
If no replacement succeeds after a kick, Rift preserves the original
disconnect message. Set `network.on_kick = "disconnect"` to disable
automatic kick recovery.
A configured kick hook can supply a specific destination or message.
Check [monitoring](monitoring.md) for backend failures, switches and
successful recoveries.

## Recover a component

Use `rift admin plugins` to check component names, `running`, `callbacks`
and `failures`. Inspect a worker with `rift admin plugins status guard`
and `rift admin plugins logs guard`. To restart
an unchanged component named `guard`, run the following.

```sh
rift admin plugins restart guard
rift admin plugins
```

This requires the `plugins` grant. A decision hook on an unavailable worker
can deny new actions until the component recovers. Wait for any configuration
update to finish first. See [plugins](plugins.md) for the worker lifecycle.

## Operate several proxies

`status`, `players`, `maintenance`, `drain` and `shutdown` operate
on the local proxy. A reload is local by default. When
[shared configuration](cluster-configuration.md) is enabled, reloading
an edited main file proposes its contents to every member.
For [cluster](clustering.md) operations, use `rift admin cluster` for peers
and quorum, `rift admin cluster players` for remote players and
`rift admin cluster transfer Alice lobby` for a network transfer.

For a [rolling restart](clustering.md#rolling-restarts), set each proxy's
`cluster.public_address` to an address players can use to reach that
specific proxy. Run `rift admin cluster leave alpha` to drain and stop
`alpha` while keeping its membership. Omitting the name requests permanent
retirement of the local member.

With replicated state configured, `rift admin cluster maintenance on` and
`rift admin cluster cordon games` submit changes to the cluster. Check
`rift admin cluster state` and each proxy's status before proceeding.
Reverse the change with `cluster uncordon games` and `cluster maintenance off`.
A queued response acknowledges submission. Check the effective state again
after a reload.

## Shut down

Remove the process from new traffic and notify players before shutdown.
Use `rift admin shutdown`, SIGINT or SIGTERM. Rift stops admitting connections
and waits up to `shutdown.timeout_ms` for active connections to finish.
In a cluster it transfers eligible 1.20.5+ clients to ready peers and
sends a reconnect notice to clients it cannot transfer.
The default is 30 seconds. A further interrupt or termination signal ends
the wait early. Rift then shuts down plugin workers and ordinarily stops
managed processes. Allow time for this cleanup in the service manager.
Check the process exit before launching a replacement that uses the same
ports and state files.

On Linux and macOS, persistent and disposable games, including group instances,
can stay online across proxy restarts with [`keep_running`](managed-servers.md#keep-a-world-online-during-a-proxy-restart).
A separate keeper process owns the game and waits indefinitely for the
proxy to return by default. Restart with the same server definition. If you
configure `keep_timeout_ms`, restart before that interval expires. Use `rift admin shutdown all` to stop the
local games including those with keepers when shutting down the proxy.
