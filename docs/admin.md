# Operating Rift

Use `rift admin` on the proxy host to inspect a running proxy, move a player,
drain a backend or publish a configuration. The [dashboard and HTTP API](http.md)
use the same commands and permission checks. Each listener has its own token.

## Run the local example

The [example](../examples/admin.lua) starts a loopback Minecraft listener and three
operator services. Both tokens must be in the environment when you run `check`
or start Rift. Start the proxy in the background to keep the same shell for the CLI.

```sh
export RIFT_ADMIN_TOKEN="$(openssl rand -hex 32)"
export RIFT_WEB_TOKEN="$(openssl rand -hex 32)"
./rift check examples/admin.lua
./rift --config examples/admin.lua &
# Wait for the listener addresses to appear.
./rift admin status
./rift admin drain games on
./rift admin drain games off
./rift admin shutdown
```

With the proxy running, open <http://127.0.0.1:8080/> and enter the value of
`RIFT_WEB_TOKEN`. The [public status page](http.md#public-status) is at
<http://127.0.0.1:9090/>. You can explore all three services before starting any
Minecraft servers. Joining a game needs a live backend.

To enable only the CLI, add this field inside the table returned by your Lua file.

```lua
admin = {
    listen = "127.0.0.1:9091",
    token_env = "RIFT_ADMIN_TOKEN",
    permissions = { "read", "maintenance", "drain", "transfer", "reload" },
},
```

Omit `admin`, set it to `false` or use `enabled = false` to disable this listener.
An empty table uses the address and variable above with **all** permissions.
The listener and CLI require loopback. For a different port or token variable,
pass the options before the command.

```sh
./rift admin --address 127.0.0.1:9092 --token-env RIFT_LOCAL_TOKEN players
```

The CLI normally prints a JSON result on standard output. `metrics` prints
Prometheus text and `plugins http` prints the extension's text or JSON
response. Errors go to standard error. Exit status 0 indicates
success, 1 indicates a rejected or failed request, and 2 indicates invalid local
arguments or a missing credential. A timeout can occur after an action has
started. Check the current state before retrying.

## Commands and permissions

Prefix each command with `rift admin`. The same table lists the permission names
accepted by `admin.permissions`, `web.permissions` and named web operators.
An explicit list grants only its entries. Use `{ "read" }` for observation.

| Permission | Commands | Effect |
| --- | --- | --- |
| `read` | `status`, `players`, `metrics`, `metrics json` | Inspect listeners, routes, backend health, players and counters |
| `read` or `plugins` | `plugins` | List Lua plugins, Wasm components, commands, HTTP routes and callback counts |
| `plugins` | `plugins restart COMPONENT` | Restart one unchanged Wasm component, including recovery after a trap |
| `execute` | `plugins run COMMAND [arguments]` | Invoke a registered command that accepts operator calls |
| `http` | `plugins http GET ID /PATH`, `plugins http POST ID /PATH [FILE]` | Call a registered HTTP extension on the authenticated admin listener |
| `read` or `servers` | `servers`, `groups` | List managed processes and service groups |
| `read` or `servers` | `templates` | Show [Git commits, software versions and installer jobs](templates.md) |
| `maintenance` | `maintenance on`, `maintenance off` | Pause or resume new player logins on this proxy |
| `drain` | `drain SERVER on`, `drain SERVER off` | Stop or resume new attachments to a backend |
| `transfer` | `transfer PLAYER SERVER` | Queue a move to an available backend |
| `console` | `message PLAYER TEXT`, `broadcast TEXT`, `kick PLAYER REASON` | Send a message, broadcast locally or disconnect a player |
| `servers` | `start SERVER`, `stop SERVER`, `restart SERVER` | Control a configured managed process |
| `servers` | `sync SOURCE`, `download TEMPLATE [refresh]` | Queue a Git sync, cache check or software refresh on this host |
| `servers` | `create GROUP [PEER]`, `remove INSTANCE`, `group start GROUP [PEER]`, `group stop GROUP [PEER]` | Manage instances and pause or resume a service group. Use the optional peer to select one [distributed group host](managed-peers.md#control-a-distributed-group). |
| `backups` | `backup SERVER`, `backups [SERVER]`, `restore SERVER [ID]` | Back up or restore a stopped, persistent managed server and inspect snapshots |
| `backups` | `backup SERVER refresh`, `backup SERVER upload [ID]`, `restore SERVER s3 [ID]` | Refresh the [S3 catalog](backups.md#mirror-snapshots-to-s3), retry an upload or restore a remote snapshot |
| `logs` | `logs SERVER` | Read recent process output |
| `console` | `console SERVER COMMAND` | Send a single line of up to 511 bytes to a managed server |
| `perms` | `perms`, `perms listgroups`, `perms COMMAND` | Inspect and edit the permission store with console rights |
| `bus` | `bus`, `bus subscriptions`, `bus streams`, `bus publish SUBJECT PAYLOAD` | Inspect the message bus and publish messages |
| `cluster` | `cluster`, `cluster members`, `cluster players`, `cluster state`, `cluster COMMAND` | Inspect peers and [manage membership and shared state](clustering.md#inspect-and-operate) |
| `reload` | `reload` | Validate and load the configuration and Lua plugins from disk |
| `config` | `config`, `history`, `config validate`, `config save`, `config rollback` | Read, validate or replace the Lua configuration |
| `config` | `config adopt REVISION` | Archive conflicting local edits and install the matching [cluster configuration](cluster-configuration.md#resolve-a-conflict) |
| `audit` | `audit` | Read recent operator events |
| `audit` | `directory [PLAYER]`, `directory search PREFIX [LIMIT]` | Look up [recent players](database.md#player-directory), including offline accounts and their last IP addresses |
| `console` | `language PLAYER LOCALE`, `language PLAYER default` | Set a preferred language or restore the client locale |
| `shutdown` | `shutdown` | Acknowledge the request and begin graceful shutdown |

Player targets accept a name, a dashed UUID or a connection ID prefixed with
`#`. Quote connection IDs in a shell, for example `./rift admin transfer '#4' games`.
Names take precedence over bare numeric IDs. Messages and kick reasons have a
2,048-byte limit. Commands fit on one UTF-8 line of at most 8,192 bytes.

A successful player action or managed process command indicates acceptance.
Check `players` or `servers` to see the result. Draining lets existing players
stay connected. To take a managed server down, drain it, wait for players and
pending reservations to leave, then stop it. After starting it again, verify
its state before ending the drain.

Local maintenance and drain commands change in-memory state. A successful
configuration reload reapplies the Lua `maintenance` and `draining` settings.
Cluster-wide controls, where configured, use the `cluster` command and grant.

## Call a plugin

`rift admin plugins` lists the commands that accept operator calls under
`console_commands` and registered [HTTP extensions](http.md#plugin-extensions)
under `http`. If a plugin exposes an `ops` command and a `reports` route,
you can use the following commands.

```sh
rift admin plugins run ops current
rift admin plugins http GET reports '/daily?format=short'
rift admin plugins http POST reports /submit report.json
```

In the dashboard, open **Plugins** and enter the command and its arguments
in **Plugin command**. Omit the leading slash. The command and arguments
share a limit of 1,024 UTF-8 bytes. The plugin receives the authenticated
operator name. A command registered only for players returns HTTP 404.

The CLI's `plugins http` form calls the extension URL directly. Use a path
starting with `/` and quote it in the shell when it includes a query.
For POST, the optional file must be a regular UTF-8 file of at most 32 KiB.
Omit it to send an empty body.

Grant `execute` for all commands that allow operator calls and `http` for
all registered HTTP extensions. Each grant stands alone. The `read`,
`plugins` and managed-server `console` grants do not authorize either type
of invocation. Use dedicated accounts for integrations and review the
capabilities of installed [plugins](plugins.md) before granting access.

## Back up a managed server

Set `backups = { directory = "backups", keep = 7 }` in the root Lua table
before startup. Keep that directory outside the server directories. A prepared
server needs a successful initial start so Rift can record its ownership.

1. Drain the server, wait for its reservations to reach zero, and run
   `./rift admin stop lobby`. Check `./rift admin servers` for `stopped`.
2. Run `./rift admin backup lobby`. Poll `./rift admin backups lobby` until
   `job` is `idle`. Check `last_error` and the newest entry in `snapshots`.
3. If you need to restore, keep the server stopped. Run
   `./rift admin restore lobby ID` with the selected snapshot ID. Omitting
   the ID or using `latest` selects the newest snapshot. Restoring replaces
   the current server files, so preserve any newer work you need first.
4. Check the job result again, then run `./rift admin start lobby`.
   Verify startup before resuming admission with `./rift admin drain lobby off`.

The dashboard's **Backups** page lists snapshots, shows progress and asks for
confirmation before a restore. The `backups` grant controls jobs and catalog
access. Starting and stopping processes also needs `servers`.
When S3 mirroring is configured, check both the local and remote catalogs.
A failed upload leaves the local snapshot available to retry.

## Edit or restore a configuration

For changes made directly on the host, run `./rift admin reload`. If validation
fails the running configuration remains active. Direct file edits bypass
operator revision history. The dashboard and CLI editor retain prior sources.

1. Run `./rift admin config`. Its `source` is the current file on disk and
   `revision` is the SHA-256 digest of those exact bytes. Save a working copy
   separately from the active file.
2. Run `./rift admin config validate draft.lua`. This evaluates the candidate
   with the proxy's loader without publishing it.
3. Run `./rift admin config save draft.lua CURRENT_REVISION` with the full
   64-character digest from step 1. Rift checks the current file, archives it,
   validates the draft and applies the replacement. If another edit has won
   the race, fetch the current source, merge your changes and validate again.
4. To undo a change, select a revision from `./rift admin history`, read the
   latest digest using `./rift admin config`, and run
   `./rift admin config rollback ARCHIVED_REVISION CURRENT_REVISION`.
   A restore goes through the same checks as a save.

Local draft files must be regular UTF-8 files of at most 256 KiB. The proxy
process needs write access beside the configuration file. A successful save
replaces that file with owner-only permissions on Unix. The numeric
`generation` in `status` counts successful loads during this process. It is
independent of the file digest.

With [distributed configuration](cluster-configuration.md), a reload, save
or rollback proposes the source to the cluster. A validation request only
checks the submitting peer. Compare `config`'s local file revision to
`cluster.revision` before resolving a conflict.

**Treat the `config` grant as full administrative access.** It allows reading
and editing Lua, operator grants and managed process declarations. Restrict
`perms`, `cluster`, `console`, `bus`, `backups`, `logs` and `audit` to trusted operators
according to their responsibilities.

## Records on disk

Enabling `admin` or `web` creates a private directory beside the configuration.
For `rift.lua` the directory is `rift.lua.records/`. Keep its contents private
and include them in your backup policy. The directory holds up to 16 distinct
previous Lua sources named by digest. Rift checks the digest before displaying
or restoring an archived source. The archive covers the main file only. Keep
separate backups of plugins, permission data, managed servers and certificates.

`audit.jsonl` records the timestamp, actor, action, a short target when
applicable and the HTTP result for recognized operator commands, plugin
requests, configuration edits and source views. Plugin events identify
the command or route ID. The log omits tokens, command arguments, HTTP
paths and queries, message bodies, console input and Lua source.
The log rolls to `audit.previous.jsonl` at 1 MiB. The API returns
complete records from the last 64 KiB of the current file. Permission edits
also appear in the permission store's own change log under `operator:NAME`.
