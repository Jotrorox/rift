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

An accepted transfer queues the request. The session checks access, hooks
and capacity before attaching the new backend. If the destination refuses
the move during preflight, the old connection can continue. A failure during
the client's world transition can end the session. Verify the destination
with `rift admin players` before stopping the old backend.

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

Take a [backup](admin.md#back-up-a-managed-server) before a change that
could affect world data. Backup and restore jobs require a stopped,
persistent server and a configured repository. Verify that the job has
returned to `idle` and check `last_error` before starting the process.

## Pause logins on the whole proxy

```sh
rift admin maintenance on
rift admin status
# Complete the work, then reopen admission.
rift admin maintenance off
rift admin status
```

Existing players remain connected and Minecraft server-list pings continue.
A successful configuration reload reapplies the Lua maintenance and drain
settings. To keep a restriction across reloads or restarts, include the
desired state in the table returned by the configuration.

```lua
maintenance = true,
draining = { "games" },
```

## Publish or undo configuration changes

Use **Configuration** in the dashboard or the
[CLI configuration editor](admin.md#edit-or-restore-a-configuration) to
validate a draft against the running process, retain the previous source
and detect conflicting edits. In the CLI, `rift admin config` returns the
file on disk. Its SHA-256 `revision` identifies the bytes in that file.
The numeric `generation` from `rift admin status` identifies the current
live configuration in this process.

If another deployment tool manages the file, keep a separate copy of the
previous version. Direct file edits bypass the editor's archive. Validate
the candidate in its destination directory with the same environment and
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

Start with `rift --config rift.lua --watch` to reload automatically after
the main file changes. Rift polls every 250 ms and waits for two matching
file timestamps and sizes. It retries a rejected edit after the next file
change. With watching enabled, omit the manual reload after replacing the
file. Use `rift admin reload` for changes confined to a Lua module, plugin
or certificate file.

| Change | How it takes effect |
| --- | --- |
| Routes, unmanaged backend addresses, access settings, limits, Lua hooks and plugins | Reload. Existing sockets stay connected. A route change alone does not move players. |
| Web grants, operator token variable names and renewed TLS files | Reload. The running process must already have the new variables. |
| Gameplay, admin, web, status or metrics listening addresses, or switching web TLS on or off | Restart. |
| Online authentication mode, removing a backend, managed server definitions, managed state, database, template sources, software or backup policy | Restart. |
| Wasm component declarations, messaging or cluster settings, replicated permission or capacity rules shared by peers | Plan a coordinated restart of affected processes. |

## Recover from a backend failure

Configure recovery paths in the root Lua table. This example sends a
failed initial connection to `games` to the lobby. Players who lose a
backend during play also have a hub to return to.

```lua
network = { hubs = { "lobby" } },
fallbacks = { games = { "lobby" } },
```

During play, Rift tries the configured hubs, then fallbacks for the old
server. The current server is skipped. Draining and access rules still
apply. A backend policy refusal can end the attempt. If no replacement
succeeds after a kick, Rift preserves the original disconnect message.
Set `network.on_kick = "disconnect"` to disable automatic kick recovery.
A configured kick hook can supply a specific destination or message.
Check [monitoring](monitoring.md) for backend failures, switches and
successful recoveries.

## Recover a component

Use `rift admin plugins` to check component names, `running`, `callbacks`
and `failures`. Inspect the proxy log if a component trapped. To restart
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
The default is 30 seconds. A further interrupt or termination signal ends
the wait early. Rift then shuts down plugin workers and ordinarily stops
managed processes. Allow time for this cleanup in the service manager.
Check the process exit before launching a replacement that uses the same
ports and state files.

On Linux and macOS, a named persistent server with [`keep_running`](managed-servers.md#keep-a-world-online-during-a-proxy-restart)
can stay online across proxy restarts. A separate keeper process owns
the game. Restart the proxy with the same server definition before
`keep_timeout_ms` expires. To shut down the game too, stop it explicitly
before shutting down the proxy.
