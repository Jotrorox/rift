# Operating Rift

Use `rift admin` on the proxy host to inspect a running proxy, move a player,
drain a backend or publish a configuration. The [dashboard and HTTP API](http.md)
use the same commands and permission checks. The local admin token and each
web operator token work only on their own listener.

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

## Change service listeners while running

Run `rift admin status` and check `services` for the bound `admin`, `web`,
`status` and `metrics` addresses. Disabled services show `null`. The separate
`listeners` array describes the Minecraft endpoints. A configured port of
`0` keeps its assigned port across unrelated edits.

Use [configuration validation and save](#edit-or-restore-a-configuration)
to add, move, swap or disable HTTP services, change web TLS or update
operator grants. Validation briefly opens the proposed ports. A save checks
again before switching services. If a port is busy, the save fails and the
old addresses and configuration stay active.

Keep a second way to administer the proxy while changing your own listener.
After a move, reconnect at the new address and use `--address` for a changed
admin port. To rotate credentials on reload, select a distinct `token_env`
already available to the running proxy. Exporting a new value in another
shell only affects processes started from that shell.

## Limit a web operator to service groups

Add a named [web operator](http.md#operator-accounts) with a `groups` array.
This example assumes a configured service group named `arena` and a separate
`RIFT_ARENA_TOKEN` in the proxy environment.

```lua
web = {
    operators = {
        arena_staff = {
            token_env = "RIFT_ARENA_TOKEN",
            groups = { "arena" },
            permissions = { "read", "drain", "transfer", "logs", "audit" },
        },
    },
},
```

To keep a primary web account alongside named accounts, set `web.token_env`
explicitly. Named accounts default to `read`. Each token must be distinct.
The dashboard shows the scope beside the operator name. `GET /api/access`
returns the account's `name`, `permissions` and any configured `groups`.
Omitting `groups` allows operations across the proxy according to the
grants. An explicit `groups = {}` grants access to zero groups. List each
service group once. An instance name such as `arena-2` or a standalone
backend fails validation. Scope follows the group when instances move.

Scoped accounts can hold `read`, `servers`, `drain`, `transfer`, `logs`,
`console`, `files`, `backups` and `audit`. Other grants fail validation.
Scope limits the actions in the [command table](#commands-and-permissions).

- Player lists, server records, backend metrics and catalogs are filtered.
  Status hides routing rules and default backends. Proxy-wide counters can
  still include traffic outside the group.
- Messages and kicks require the player's current server to be in scope.
  A transfer requires both the current and destination servers in scope.
- An operator can manage assigned instances with the corresponding grants.
  The template list shows only templates used by assigned groups, even
  when a group has no running games. With `servers` the operator can
  download or refresh that software. Other groups that share the cache
  also use the refreshed jar on their next install.
- Fleet-wide scheduling, host recovery with `restore --node`, broadcasts,
  template files, Git sync, plugin commands and player history are unavailable.
  The audit view shows only that account's events.

## Commands and permissions

Prefix each command with `rift admin`. The same table lists the permission names
accepted by `admin.permissions`, `web.permissions` and named web operators.
An explicit list grants only its entries. Use `{ "read" }` for observation.

The table describes the local admin listener. Web accounts have these
additional rules, enforced on both HTTP resources and command entry.

- Unscoped `read` can inspect the cluster overview. Membership, the dedicated
  remote roster and control commands require `cluster`.
- `perms` allows inspection, including compiled subjects and POST traces.
  Web edits, synchronization and permission commands that modify the store
  require `config`. That grant also allows permission inspection.
- `deploy` allows viewing revision metadata. Viewing archived Lua requires
  `config`, and web rollback requires both `config` and `deploy`.
- `extensions` allows authenticated [web extensions](http.md#web-extensions)
  under `/ext`. Registered plugin HTTP routes under `/api/plugins` use `http`.

| Permission | Commands | Effect |
| --- | --- | --- |
| `read` | `status`, `players [OFFSET [LIMIT]]`, `metrics`, `metrics json` | Inspect listeners, routes, backend health, players and counters |
| `read` or `plugins` | `plugins`, `plugins status NAME` | List plugins, commands and HTTP routes or inspect one persistent worker |
| `logs` or `plugins` | `plugins logs NAME` | Read the worker's most recent diagnostic output |
| `plugins` | `plugins restart NAME` | Restart one persistent Wasm or LuaJIT worker, including recovery after a failure |
| `execute` | `plugins run COMMAND [arguments]` | Invoke a registered command that accepts operator calls |
| `http` | `plugins http GET ID /PATH`, `plugins http POST ID /PATH [FILE]` | Call a registered HTTP extension on the authenticated admin listener |
| `read` or `servers` | `servers`, `groups` | List managed processes and service groups |
| `read` or `servers` | `templates` | Show [Git commits, software versions and installer jobs](templates.md) |
| `maintenance` | `maintenance on`, `maintenance off` | Pause or resume new player logins on this proxy |
| `drain` | `drain SERVER on`, `drain SERVER off` | Stop or resume new attachments to a backend |
| `transfer` | `transfer PLAYER SERVER` | Wait for the player to enter the destination world |
| `console` | `message PLAYER TEXT`, `broadcast TEXT`, `kick PLAYER REASON` | Send a message, broadcast across connected peers or disconnect a player |
| `servers` | `start SERVER`, `stop SERVER`, `restart SERVER` | Control a configured managed process |
| `servers` | `sync SOURCE`, `download TEMPLATE [refresh]` | Queue a Git sync, cache check or software refresh on this host |
| `servers` | `create GROUP [PEER]`, `remove INSTANCE`, `group start GROUP [PEER]`, `group stop GROUP [PEER]` | Manage instances and pause or resume a service group. Use the optional peer to select one [distributed group host](managed-peers.md#control-a-distributed-group). |
| `servers` | `group mode GROUP dev`, `group mode GROUP active` | Freeze automatic scaling and require the group's developer permission, or restore normal access and scaling |
| `servers` | `nodes`, `node plan [--spread N]` | Inspect [game hosts](managed-peers.md#maintain-a-game-host), cache status and move progress. Simulate moves to reduce the memory utilization gap to N percentage points. |
| `servers` | `node cordon PEER`, `node drain PEER`, `node uncordon PEER` | Block new placements, also retire empty disposable games, or allow new placements again |
| `servers` | `warm [TEMPLATE]` | Prepare template and software caches on the hosts that use them |
| `servers` | `move SERVER PEER [--keep-source]`, `move SERVER --cancel` | Transfer an empty persistent game to a configured host or cancel a transfer before commit. Use `nodes` to check the outcome. |
| `servers` | `move SERVER PEER --no-copy` | [Recover a world](managed-peers.md#recover-a-lost-host) that has already been restored on the destination |
| `backups` | `backup SERVER`, `backups [SERVER [--from-here]]`, `restore SERVER [ID]` | Back up a running or stopped persistent server, inspect owner or controller copies, or restore after players leave |
| `backups` | `backups forget SERVER ID`, `backups forget SERVER all` | Permanently remove a snapshot or the entire saved set, including for retired servers |
| `backups` | `restore SERVER [s3] [ID] --node DEST`, `restore SERVER [ID] --from-here --node DEST` | [Recover a persistent server onto an eligible peer](backups.md#recover-onto-another-peer) |
| `backups` | `backup SERVER refresh`, `backup SERVER upload [ID]`, `restore SERVER s3 [ID]` | Refresh the [S3 catalog](backups.md#mirror-snapshots-to-s3), retry an upload or restore a remote snapshot |
| `files` | [File API](http.md#template-and-server-files) | List, download, upload and delete files under managed servers and template storage |
| `logs` | `logs SERVER [CURSOR]` | Read up to 64 KiB of process output from a byte offset or the end of the file |
| `console` | `console SERVER COMMAND` | Send one nonblank line of up to 4,096 UTF-8 bytes to a running managed server |
| `perms` | `perms`, `perms listgroups`, `perms COMMAND` | Inspect and edit the permission store with console rights |
| `perms` | `perms registered`, `perms backends`, `perms sync` | List registered nodes and clients or request a fresh snapshot on connected backends |
| `perms` | `perms bulk [SUBJECTS] [FILTERS] ACTION [--dry-run]` | Preview or apply a [bulk permission edit](permissions.md#bulk-edits) to `users`, `groups` or `all` |
| `bus` | `bus`, `bus subscriptions`, `bus streams`, `bus publish SUBJECT PAYLOAD` | Inspect the message bus and publish messages |
| `cluster` | `cluster`, `cluster members`, `cluster players [OFFSET [LIMIT]]`, `cluster state`, `cluster COMMAND` | Inspect peers and [manage membership and shared state](clustering.md#inspect-and-operate) |
| `cluster` | `cluster backup FILE` | Write a [portable cluster backup](clustering.md#portable-backups) to a new file on this proxy host |
| `reload` | `reload` | Validate and load the configuration and Lua plugins from disk |
| `config` | `config`, `history`, `config validate FILE`, `config save FILE CURRENT_REVISION`, `config rollback REVISION CURRENT_REVISION` | Read, validate or replace the Lua configuration |
| `config` | `definitions`, [Definitions API](#edit-a-definition) | Read evaluated settings and use the dashboard or API to replace one definition |
| `config` | `config adopt REVISION` | Archive conflicting local edits and install the matching [cluster configuration](cluster-configuration.md#resolve-a-conflict) |
| `audit` | `audit` | Read recent operator events |
| `audit` | `directory [PLAYER]`, `directory search PREFIX [LIMIT]` | Look up [recent players](database.md#player-directory), including offline accounts and their last IP addresses |
| `console` | `language PLAYER LOCALE`, `language PLAYER default` | Set a preferred language or restore the client locale |
| `shutdown` | `shutdown`, `shutdown all` | Shut down this proxy gracefully. Add `all` to also stop games kept alive by its local keepers. |

The ordinary player commands work across connected cluster peers.
`players` lists joined sessions with their owning `peer` and visibility
rule. It includes hidden players on servers in the operator's scope.
Use the returned `next_offset` to continue a long list. The offset starts
at zero and counts matching players. A transfer requires access to both
the current server and destination. Transfers wait up to 35 seconds for
confirmation. If the result is unknown, check `players` before retrying.
Other commands for a remote player wait up to four seconds for the owning
peer to acknowledge the action.

Player targets accept a name, a UUID with or without dashes or a connection ID prefixed with
`#`. Quote connection IDs in a shell, for example `./rift admin transfer '#4' games`.
Names take precedence over bare numeric IDs. Messages and kick reasons have a
2,048-byte limit. Commands fit on one UTF-8 line of at most 8,192 bytes.

Successful messages, kicks and managed process commands indicate acceptance.
Check `players` or `servers` to see the result. Draining lets existing players
stay connected. To take a managed server down, drain it, wait for players and
pending reservations to leave, then stop it. After starting it again, verify
its state before ending the drain.

Local maintenance and drain commands override the Lua settings until the
process restarts. Both `on` and `off` survive a configuration reload. Settings
without an override follow the new configuration.
Cluster-wide controls, where configured, use the `cluster` command and grant.

## Manage hosts and games

In **Managed servers**, inspect processes, groups and their hosts.
`stop arena-2` acts on that instance. `group stop arena` pauses the whole
group and drains occupied instances. Choose **Development** to limit a group
to developers, then **Go active** to restore normal access and scaling.
Use **Console** on the owner or an [authorized controller](managed-peers.md#read-logs-and-send-console-commands)
for game commands and [**Follow logs**](#follow-a-managed-server-log) for recent process output.
The `console` and `logs` grants are independent.

On a controller, open **Host scheduling** with an unscoped `servers` grant.

1. Choose **Warm caches** to prepare templates and server software.
   Check each host's cache state in `rift admin nodes`.
2. **Cordon** blocks new placements. **Drain host** also retires empty
   disposable games. Check persistent games separately.
3. Choose **Plan moves** to preview memory usage and suggested destinations.
   Planning leaves the games in place. Before moving a persistent game,
   drain it and wait for zero players and reservations.
4. Choose **Move**, confirm the destination and select whether to keep the
   source files. Watch progress in **Processes** or `rift admin nodes`.
   To abort, choose **Cancel move** before the placement commits. After a
   successful move, verify the game before ending the game drain.

Choose **Resume scheduling** when the host can take games again. See
[moving a game](managed-peers.md#move-a-game) for quorum, capacity and
launch requirements. Use existing destination files only for
[lost-host recovery](managed-peers.md#recover-a-lost-host) after fencing
the previous owner.

## Follow a managed server log

Open [**Console**](http.md#managed-server-console) to select a game. If the
account lacks both `read` and `servers`, type the game's name instead.
**Follow logs** reads new output from the last byte received and keeps up
to 128 KiB visible. A new selection starts with the latest 64 KiB of that
game's current log.

```sh
rift admin logs lobby
rift admin logs lobby 0
rift admin console lobby say Welcome
```

Omit the cursor to read the tail. Pass `0` to start at the beginning.
Each response contains `message`, `cursor`, `truncated` and `has_more`.
Pass the returned cursor to the next read, even when a page ends in the
middle of a line. If `has_more` is true, the next page is ready. If
`truncated` is true, the file has shrunk past the requested offset.
Discard previously displayed output and use the new tail. A missing log
returns an empty page with cursor zero.

The HTTP API uses the same server scope and operator grants as the CLI.
`GET /api/servers/lobby/logs?cursor=0` returns the page in `text` along
with the same cursor fields. Omit the query to tail the file. Offsets count
raw bytes, including any malformed UTF-8 replaced in the response.
`POST /api/servers/lobby/console` accepts a JSON object such as
`{"command":"say Welcome"}`. Commands must fit in 4,096 bytes after decoding
and cannot contain control characters. A successful response means Rift
queued the command. Check the log for its effect.

## Manage game and template files

With the `files` grant, open **Files** and choose a game or **Templates**.
A game opens its working directory on the owning peer. For remote operations,
the owner must authorize the controller for that game. **Templates** opens
template storage, by default `local/templates` beside the Lua file. Scoped
operators see only their assigned games.

`GET /api/files` lists the available locations. Use `/api/files/servers/NAME`
for one game and `/api/files/templates` for template storage. Append the
relative path to address a specific file or folder.

- Use **New folder**, **New file**, or select a UTF-8 file up to 1 MiB to
  edit it in place. **Save file** checks whether the original changed while
  it was open. Copy your draft before refreshing after a conflict.
- **Upload** and **Download** handle files up to 64 MiB. **Delete** removes
  a folder and everything under it. The [file API](http.md#template-and-server-files)
  rejects symlinks, reserved Rift files and attempts to remove the root.
- In **Managed servers**, use **Sync** on a Git source or **Download** and
  **Refresh** on server software. These actions require `servers`. Use
  [Definitions](#edit-a-definition) to change a template's configuration.
  When [template replication](templates.md) is enabled, saving a template
  file publishes the updated template. A game may need a reload or restart
  to read changes to its own files.

Treat `files` as a privileged grant. A replacement game plugin can run with
the server's operating system identity. Keep secrets, operator records and
backup repositories outside these directories.

## Inspect and edit player permissions

Use `perms` for local console access to the
[player permission store](permissions.md). The web dashboard allows
inspection with `perms` and editing with `config`.

- **Group inheritance** places each group under its heaviest parent.
  Select a group to view all parents and direct nodes. Choose **New node**
  or **Edit node** to set a permission, parent, prefix, suffix or metadata.
  Enter contexts such as `server=lobby, region=spawn` and an optional expiry
  such as `7d` or an ISO date. A context change moves the existing node.
- **Promotion tracks** lists groups lowest first. Use **Up** and **Down**
  to change the order. The server checks the displayed revision on each edit.
- **Players** searches by name, UUID or group. Select **Inspect** or enter a
  name or UUID in **Compiled subject**. Enter contexts and an optional node
  to see effective groups, prefix, suffix, metadata, source ranks, the winning
  assignment and why competing assignments lost. Use **Membership** to set
  a primary group or promote and demote a player.
- **Registered permissions** filters by node, plugin or backend. Select a
  node to find direct assignments. **Connected backends** shows each client's
  revision. **Force sync** requests fresh snapshots.
- **Recent changes** filters by actor, subject and revision. Choose
  **Compare** to inspect changes before and after the edit.

For batches or edits that need a preview, use the following workflow.

1. Under **Edit permissions**, choose a grant or denial, removal, parent
   group or new group. Enter the subject and optional contexts such as
   `{"server":"lobby"}`. Add a reason for the change log.
2. For other operations, choose **Typed change** and enter a single
   [change object](permissions.md#typed-changes), for example
   `{"op":"create_group","name":"builders"}`. For **Bulk edit**, enter a
   JSON object containing `filter` and `patch`.
3. Choose **Preview changes**. Check the count, the before and after values
   and any warning that the list is partial. **Apply changes** submits the
   previewed permission revision. If another edit wins, refresh and preview
   again. On a replicated store, wait for the majority to commit the change.

**Permission command** accepts [permission commands](permissions.md#commands)
such as `listgroups` without the `perms` prefix. Command entry runs directly.
Use `--dry-run` when previewing a bulk command.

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

For persistent Wasm and LuaJIT plugins, use **Details**, **Logs** and
**Restart** in **Plugins**. An operator with only `logs` can enter a known
worker name under **Plugin logs**. For a worker named `guard`, the CLI
commands are shown below.

```sh
rift admin plugins status guard
rift admin plugins logs guard
rift admin plugins restart guard
```

Status includes the engine, restart count, pending jobs, hooks, commands
and capabilities. Logs show up to 200 recent diagnostic lines. A manual
restart bypasses retry delays and resets guest memory and timers. Use a
[configuration reload](plugins.md#operations-and-recovery) for a changed
executable or registrations. Other workers keep serving requests.

## Back up a managed server

Set `backups = { directory = "backups", keep = 7 }` in the root Lua table
before startup. Keep that directory outside the server directories. A prepared
server needs a successful initial start so Rift can record its ownership.

1. Run `./rift admin backup lobby`. Players can stay connected. By default
   Rift sends `save-off` and `save-all flush`, waits for the game's save
   confirmation and sends `save-on` after copying or on failure.
2. Poll `./rift admin backups lobby` until `job` is `idle`. Check
   `last_error`, `skipped` and the newest entry in `snapshots`. For a live
   game, check `flushed`. Each snapshot describes the whole game, while
   `changed_bytes` and `new_objects` show how much new data Rift stored.
3. Before restoring, preserve newer work, drain the game and wait for every
   player and pending connection to leave. Run `./rift admin restore lobby ID`.
   Omit the ID or use `latest` to select the newest snapshot.
4. Check the job result again. Rift restarts a previously running game.
   Verify startup before resuming admission with `./rift admin drain lobby off`.

See [Backups and restores](backups.md) for scheduling, retention and
cross-host recovery. The example above uses the default six-hour schedule.
Set `interval_ms = 0` for manual backups only.

The dashboard's **Backups** page lists snapshots, shows progress and asks for
confirmation before a restore. The `backups` grant controls jobs and catalog
access. Starting and stopping processes also needs `servers`.
When S3 mirroring is configured, check both the local and remote catalogs.
A failed upload leaves the local snapshot available to retry.
With [S3-only storage](backups.md#keep-snapshots-only-in-s3), `backups` and
`restore` use the bucket by default. Local staging files are temporary.
After a failed upload, refresh the catalog and take another backup if necessary.

On a controller, `backups lobby` normally queries the owner. Use
`backups lobby --from-here` or **Controller copies** → **List copies** to
verify the controller's independent copy. Before choosing **Restore on host**,
fence the former owner to prevent two copies of the world running. The
[recovery commands](backups.md#recover-onto-another-peer) select the source.

| Command | Source for recovery on `charlie` |
| --- | --- |
| `restore lobby latest --node charlie` | The destination's local repository |
| `restore lobby s3 latest --node charlie` | The destination's S3 repository |
| `restore lobby latest --from-here --node charlie` | A copy sent from the controller |

**Forget** removes one snapshot. **Forget all** removes the server's whole
catalog, including snapshots in configured S3 storage. Independent controller
copies have their own retention. Removing a server leaves its snapshots
available to an unscoped operator. Inspect `backups lobby` before issuing
`backups forget lobby all`.

## Edit or restore a configuration

For changes made directly on the host, run `./rift admin reload`. With
`admin` or `web` enabled, a standalone proxy records the startup source and
each successfully loaded change, including file watches and signal reloads.
A rejected edit leaves both the running source and its history unchanged.

1. Run `./rift admin config`. Its `source` is the running Lua source and
   `revision` is the SHA-256 digest of those exact bytes. Save a working copy
   separately from the active file.
2. Run `./rift admin config validate draft.lua`. This evaluates the candidate
   with the proxy's loader without publishing it.
3. Run `./rift admin config save draft.lua CURRENT_REVISION` with the full
   64-character digest from step 1. Rift checks the current file and validates
   the draft before publishing it. If another edit has won
   the race, fetch the current source, merge your changes and validate again.
4. To undo a change, select a revision from `./rift admin history`, read the
   latest digest using `./rift admin config`, and run
   `./rift admin config rollback ARCHIVED_REVISION CURRENT_REVISION`.
   A restore goes through the same checks as a save.

When the main file differs from the running source, `config` also returns
`disk_revision`. Inspect the file and keep any edits you need. To replace it
deliberately, use that digest as `CURRENT_REVISION` for the save or restore.
An older digest fails the version check. A null `disk_revision` means Rift
could not read the file. Restore file access before saving.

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
`perms`, `cluster`, `console`, `bus`, `backups`, `files`, `logs` and `audit` to trusted operators
according to their responsibilities.

## Edit a definition

With `config` access, open **Definitions** to edit **Service groups**,
**Templates**, **Server list** or **Tab list**. Select a group or template
by name or create a new one. The forms cover launch arguments, automatic
scaling, templates, displayed messages and player visibility.
For a service group, select a Minecraft release and choose **Accepted clients**.
The preview shows release names that pass the protocol check, including
releases that share one protocol. **Choose versions** accepts whole release
families, individual versions, protocol numbers and ranges. **Follow proxy
setting** restores the inherited policy. For a template, choose **Server
software** and a [provider release](templates.md#choose-a-server-jar) separately.

**Additional properties** accepts a JSON object for properties outside the form. Use
**Validate** to check the candidate, then **Save definition** to apply it.
**Remove** deletes the selected definition. **Lua source** opens the full
configuration and its revision history.

For automation, run `rift admin definitions` or request `GET /api/definitions`
with the same grant. The response includes the four sections as evaluated
at the last successful load and the 64-character `revision` of the Lua file.
The read-only `translation` section supplies the effective global settings,
supported protocol range and release-to-protocol pairs for previews.
An absent section can be `null`. Reading the definitions does not run Lua
again.

| Target | Definition replaced |
| --- | --- |
| `/api/definitions/service_groups/NAME` | One named service group |
| `/api/definitions/templates/NAME` | One named template |
| `/api/definitions/server_list` | The server list including host overrides |
| `/api/definitions/tab_list` | The player tab list |

1. Read the current object, keep all properties you want to retain and
   send the complete replacement in the JSON `definition` field. For example,
   `{"definition":{"header":"Welcome","footer":"Enjoy the game"}}` replaces
   the tab list. Use `{"definition":null}` to remove it.
2. Send `POST` to the selected target to validate, with the original digest
   in `If-Match: "CURRENT_REVISION"` or in a JSON `revision` field. If both
   are supplied, both must match. A preview returns `applied: false` and
   the proposed revision. Keep the **original** revision for the save.
3. Send `PUT` to the same target with the same body and precondition.
   Reload the definitions after success. On HTTP 412 fetch the current
   version, merge any other changes and validate again.

Rift keeps the original Lua program and appends generated overrides for
the edited definitions. Subsequent saves replace the corresponding override.
Saving a definition fixes its calculated fields at their current values.
Use the Lua editor to keep them dynamic. The request and the resulting Lua
source must each fit in 256 KiB. Saving uses the same validation, history
and rollout checks as a full configuration change.

If a read returns HTTP 409, check for changes on disk and reload the intended
source. Use **Configuration** for values that cannot be represented as JSON
or if a hand-edited override conflicts with a save. To undo an edit, use
the [configuration rollback](#edit-or-restore-a-configuration) workflow.

## Records on disk

By default Rift keeps local history and operator audit events beside the
configuration, in `rift.lua.records/` for a file named `rift.lua`. A running
proxy also holds an advisory lock on `running`. The `deployment` file records
settings and endpoint digests and a summary of cluster health for
[strict checks](install.md#check-a-deployment). The lock is released when
the process exits. File reloads enter history even when both operator
services are off.

To use a read-only configuration mount with persistent history, give this
instance a private writable directory and set `records_directory` on
`web` or `admin`. Relative paths resolve beside the main Lua file. Both
services use the same store. If you set the option twice, the paths must
agree. Changing the destination requires a restart.

```lua
web = {
    listen = "127.0.0.1:8080",
    token_env = "RIFT_WEB_TOKEN",
    records_directory = "/var/lib/rift/operator-records",
},
```

If the default directory is unavailable because of file permissions or a
read-only volume, Rift warns at startup and keeps the last 64 distinct
sources and up to 64 KiB of complete local audit events in memory.
Set `records_directory = false` to choose this behavior explicitly. Local
records then disappear on restart and strict checks cannot identify the
running process through its deployment lock. Replicated audit events and
deployments remain governed by the cluster's storage policy. A malformed
store, symlink or inaccessible explicitly configured destination is an
error. History in another directory does not grant permission to overwrite
a read-only configuration. Saves, rollback and cluster adoption still need
a writable source directory. Adoption of an unpublished file requires a
durable local archive.

Keep disk records private and include them in your backup policy. The store
holds up to 64 distinct Lua sources named by digest, including the active
standalone version.
Rift checks the digest before displaying
or restoring an archived source. The archive covers the main file only. Keep
separate backups of plugins, permission data, managed servers and certificates.
With [distributed configuration](cluster-configuration.md), `history` also
includes the cluster's archived deployments.

`audit.jsonl` records the timestamp, actor, action, a short target when
applicable and the HTTP result for operator actions, plugin requests, file
mutations, configuration edits and source views. Plugin events identify
the command or route ID. The log omits tokens, command arguments, HTTP
paths and queries, message bodies, console input and Lua source.
A burst of unauthenticated web requests records at most one anonymous
401 event per minute on each proxy. The unrestricted audit response includes
`unrecorded_denials` when additional attempts have been suppressed since
startup.

The log rolls to `audit.previous.jsonl` at 1 MiB. On a standalone proxy the
API returns complete records from the last 64 KiB of the current file.
With [durable cluster state](clustering.md#enable-durable-state), `audit`
shows up to 1,024 committed events in cluster order. Successful routine
status polls skip this log. Scoped operators see only their own entries.
An isolated member [queues its events locally](shared-data.md#audit-during-an-outage)
and resends them after quorum returns, including across restarts.
Permission edits also appear in the permission store's own change log
under `operator:NAME`.
