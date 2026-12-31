# Managed servers

Rift can run a local game server, wait for its port to open and connect players to it. A named server suits an existing lobby or survival world. A service group gives several instances one routing name and can grow or shrink with demand. Both can run alongside externally managed backends.

Use [managed peers](managed-peers.md) to wake a named world on another
machine or [scale a group across hosts](managed-peers.md#scale-a-group-across-hosts).
Each game host supervises its own processes and stores its own worlds.

## Run an existing server

[The named server example](../examples/managed.lua) starts a lobby immediately. A player joining through `/server survival` wakes a second world. Five minutes after its last player leaves, Rift sends that server a stop command.

1. Install the Java version required by your server. Prepare `examples/servers/lobby` and `examples/servers/survival` with their own `paper.jar`, configuration and accepted EULA.
2. In each `server.properties`, bind to `server-ip=127.0.0.1`. Set `server-port=25566` in the lobby and `server-port=25567` in survival. Use `online-mode=false` on these private backends. Configure matching forwarding on the proxy and game servers if you use it.
3. Validate the configuration, then launch Rift from the project directory.

```sh
make build
./rift check examples/managed.lua
./rift --config examples/managed.lua
```

Connect to `127.0.0.1:25565`. The examples use offline identities and a loopback listener for local testing. Enable online authentication at the proxy before accepting public connections. Keep backend ports private.

`rift check` validates the definitions and reads any existing registration file. It leaves the directories and state unchanged. Rift checks executables, asset files, directory permissions and port availability at server startup.

## Launch settings

A `managed_servers` key must match a name in `backends`. Use a numeric loopback address, such as `127.0.0.1:25566` or `[::1]:25566`. A named game explicitly [exported to cluster peers](managed-peers.md) can also bind to a private IPv4 or unique local IPv6 address. Restrict its game port to the trusted proxies.

Each managed backend needs a distinct endpoint with a nonzero port and a separate working directory. Names start with an ASCII letter or digit and permit letters, digits, underscores, dots and hyphens, up to 32 bytes.

```lua
managed_servers = {
    survival = {
        directory = "servers/survival",
        command = { "java", "-Xmx2G", "-jar", "paper.jar", "nogui" },
        inherit_env = { "PATH", "JAVA_HOME", "LOBBY_REGION" },
        env = { GAME_PORT = "{port}", INSTANCE = "{name}" },
        idle_timeout_ms = 300000,
        start_timeout_ms = 90000,
        stop_timeout_ms = 20000,
    },
},
```

Supply one argument per array element. Rift starts the executable directly and connects its standard streams to pipes. Run the server in the foreground so the supervisor can track its PID and exit status. Commands allow up to 128 elements. Their arguments plus configured environment entries share a 16 KiB limit.

Paths in configuration are relative to the Lua file unless absolute. The child runs in its own directory, so an argument such as `paper.jar` refers to a file there. Rift expands `{name}`, `{group}` and `{port}` in `directory`, command arguments and environment values. For a named server, `{group}` is empty.

| Field | Default | Meaning |
| --- | --- | --- |
| `directory` | Required for named servers | Existing working directory, or destination for a template |
| `command` | Required without a template | Executable followed by arguments |
| `autostart` | `false` | Start when Rift registers the server |
| `start_on_connect` | `true` | Allow a connection to wake a stopped server |
| `idle_timeout_ms` | `0` | Stop after this much idle time. Zero disables idle stops. Scaled groups use their scaling policy. |
| `start_timeout_ms` | `120000` | Time to prepare files, start the child and open the port |
| `stop_command` | `"stop"` | One line written to the child's stdin on shutdown |
| `stop_timeout_ms` | `30000` | Grace period before Rift forcibly terminates the child |
| `keep_running` | `false` | Keep a persistent or disposable game running during proxy restarts on Linux or macOS |
| `keep_timeout_ms` | No timeout | Optional limit without a proxy heartbeat, from 1000 to 86400000 ms. Requires `keep_running = true`. |
| `restart_retries` | `3` | Retry budget after a failed launch, timeout or unexpected exit, from 0 to 100 |
| `restart_delay_ms` | `5000` | Time between retry attempts |
| `env` | `{}` | Up to 112 explicitly supplied string or integer values |
| `inherit_env` | `true` | Use the default host variables, a list of names, or `false` for none |
| `permissions` | `false` | [Install RiftPerms](#install-permissions) and give the server its permission login |

Other timeouts and delays are integer milliseconds up to one day. Only the idle timeout may be zero.

Rift starts with an empty child environment. By default it copies `PATH`, `HOME`, `LANG`, `JAVA_HOME`, `TMPDIR`, `SystemRoot`, `TEMP` and `USERPROFILE` when present. A list replaces those defaults for a named server or service group. The example above copies just three variables from the host that runs the game. Missing variables are skipped. Both `inherit_env = false` and `inherit_env = {}` disable inheritance.

Use a dense list of up to 128 distinct names. Names may contain ASCII letters, digits and underscores, must start with a letter or underscore and may be up to 256 bytes. The names count toward the 16 KiB configuration limit. The process launcher accepts up to 128 environment entries and 64 KiB in total, including the inherited values and variables Rift adds.

Explicit `env` values override inherited values. Rift supplies `RIFT_SERVER_NAME`, `RIFT_SERVER_PORT` and `RIFT_SERVER_GROUP` itself. It rejects lists containing a Rift credential name, including a custom `token_env`. Credential names stay protected for the lifetime of the proxy, even after a reload switches names. Treat commands, templates and plugins as trusted code. They run under the account that starts Rift.

Concurrent joins share a single startup. Each pending login holds a reservation until it connects or fails. If the client disconnects during startup, Rift releases its name and seat so it can reconnect while the server is still booting. Both pending and connected players prevent idle shutdown and operator removal.

Rift checks that the port is free before launch and uses TCP acceptance as the readiness signal. A child that exits successfully after readiness has completed a run. A failed startup or abnormal exit consumes the retry budget. Use `start` to reset that budget after fixing the cause.

## Install permissions

Set one flag to let a Paper, Folia or Purpur server check [Rift permissions](permissions.md). It works on a named server, a service group and an existing directory alike.

```lua
managed_servers = {
    survival = {
        directory = "servers/survival",
        command = { "java", "-Xmx2G", "-jar", "paper.jar", "nogui" },
        permissions = true,
    },
},
```

At each launch Rift does the following.

1. Copy `RiftPerms-VERSION.jar` from the folder of the `rift` executable to `plugins/RiftPerms.jar`. Release archives include this jar, so upgrading Rift also upgrades the plugin at the next start. In a source checkout Rift also accepts the jar that [the Java build](permissions-backends.md#paper) leaves in `java/paper/build/libs`.
2. Issue a login for this launch with the grants of the [backend preset](bus-logins.md#backend-preset) and pass the address, certificate and token in the environment. Leave the connection settings in `plugins/RiftPerms/config.yml` empty.
3. Without a [`messaging.listen`](messaging.md#connect-a-client) setting, run a private broker on a loopback port. Rift keeps its certificate, key and port in `rift.lua.broker/` beside the configuration, with access for its own account only. Set up `messaging` yourself if servers on other machines need the broker or the configuration directory is read-only.

A jar named `RiftPerms-*.jar` that is already in `plugins/` stays in use, and Rift installs nothing beside it. Remove that file to switch to the managed copy. A server whose jar is missing fails to start with an error in `servers`, since it would otherwise run without its rules. `rift check --strict` reports this in advance. Turning the flag off leaves the files in place, so delete `plugins/RiftPerms.jar` yourself.

With `keep_running = true` the game stays up while the proxy restarts, and the plugin reconnects on its own. When its only broker is on `127.0.0.1`, RiftPerms uses a three-second idle timeout and retries after 200 milliseconds, backing off to two seconds. Remote brokers and lists of failover addresses keep their usual timeouts. Until the plugin reconnects, players get the plugin's `offline_policy`, which denies by default.

If another program takes the private broker's port while a game is still running, free the port and restart Rift. The failed restart preserves the saved port so the game can reconnect. When no game needs the old address, Rift can select and save a free port.

Use `permissions = { plugin = "assets/librift_permissions_pumpkin.so" }` for another build, such as the [Pumpkin adapter](permissions-backends.md#pumpkin). Keep that source outside disposable games, directories that a backup restore can replace and keeper directories. Rift copies a library under its own name. Vanilla and Fabric downloads cannot load RiftPerms and are refused.

An explicit `messaging` table on the server still decides its grants. If it omits the preset, Rift adds only the subjects that permission checks need, and `/perms` on the backend stays unavailable. The backend and the proxy must agree on player UUIDs, so configure [profile forwarding](authentication.md) as usual. On a [standalone game host](nodes.md) the flag is refused because `rift node` runs no broker.

## Keep a world online during a proxy restart

On Linux and macOS, enable `keep_running` on a named persistent server or a group using persistent or disposable storage. Ephemeral storage cannot be kept because a new temporary directory is created for each start. The [survival example](../examples/managed.lua) includes them as comments.

```lua
keep_running = true,
-- Optional. Stop the game after one minute without a controller.
-- keep_timeout_ms = 60000,
```

This setting leaves startup on demand unless you also set `autostart = true`. Each kept world gets a separate Rift process called a keeper. It owns the game process, continues writing `rift-server.log` and keeps the console open. An ordinary proxy shutdown leaves a ready world running. Use `./rift admin shutdown all` for a full local shutdown including kept games. The keeper waits indefinitely for the proxy to return unless you configure `keep_timeout_ms`. If a crash interrupts a saved group stop or removal, the new controller authenticates to the keeper and stops the game before cleanup. Players disconnect from the proxy and can reconnect when the replacement starts.

1. Restart the proxy with the same configuration, account and directory. If you set a timeout, restart within that window. The replacement automatically reconnects even when `autostart` is off. Check `servers` for `state = running`, `reattached = true` and the original game PID.
2. To stop the world deliberately, run `./rift admin stop survival` and wait for `state = stopped`. Do this before changing the launch command, environment, paths, port, timeouts, confinement settings or keeping policy. The usual idle stop, restart, backup and restore controls still apply.
3. If you set a timeout and the proxy fails to return, the keeper sends `stop_command` once the timeout expires. After `stop_timeout_ms` it forcibly terminates an unresponsive child and reaps it. A game that exits while the proxy is absent stays down until another launch.

Rift reserves a private sibling directory such as `servers/survival.rift-keeper/`. Keep its parent under the proxy account's control. The directory contains exclusive controller and owner locks and a temporary session credential. Leave it outside templates, game directories and backups. Never copy or edit it while a process is active. The keeper accepts authenticated loopback messages. A replacement proxy checks the launch definition and a fresh challenge before using the world. The PID is for display only. An occupied port or a stale credential cannot establish ownership.

For [broker failover](bus-logins.md#failover-brokers) in a Raft cluster, the keeper also answers authenticated liveness checks on an ephemeral UDP port on the game's private or loopback IP. Only the local controller can send commands or renew the keeper timeout.

If a second controller is active, a live keeper has different launch settings, or its files have unsafe permissions, startup fails. Stop the previous proxy or restore the original settings. If no proxy can reconnect, wait for the configured timeout or stop the game through its own console. Without an explicit timeout the keeper continues supervising it. Verify that the keeper and game have exited before investigating damaged control files. Configure any service manager to let the keeper and game survive a proxy-only restart. A host restart stops all three processes.

Linux also requests that the kernel terminate the game on unexpected keeper death. On macOS, forcibly killing the keeper itself can leave a game running if it ignores closed input. Stop that game through its own console or service manager before restarting it. Rift will refuse to launch over an occupied port.

## Provision from a local template

For automatic Git checkouts and verified jar downloads, see [Git templates and server software](templates.md).

[The service group example](../examples/services.lua) runs up to four arenas using a local jar and seed folder. Supply `examples/assets/server.jar` and `examples/assets/seed/`. Include your accepted `eula.txt` in the seed or explicitly set `accept_eula = true` after accepting the Minecraft EULA.

```lua
templates = {
    match = {
        directory = "assets/seed",
        configs = { "assets/common", "assets/arena" },
        server_jar = "assets/server.jar",
        plugins = { "assets/plugins", "assets/Extra.jar" },
        map = "assets/world",
    },
},
```

Reference the recipe with `template = "match"` on a named server or group. Without a custom command, Rift runs `java -Xms1024M -Xmx1024M -jar server.jar nogui`. Change both heap sizes with `memory_mb` when using this default.

Rift assembles the directory in this order.

1. Copy the seed `directory`, then each `configs` folder. Later layers replace earlier files with the same relative path.
2. Copy `server_jar` to `server.jar`, plugin files or folder contents into `plugins/`, and the contents of `map` into `world/`.
3. Rewrite the private backend address and port in `server.properties`. Set `online-mode=false` and `prevent-proxy-connections=false`. A supplied map also sets `level-name=world`.
4. Write `eula.txt` only when explicitly enabled and record ownership in `.rift-instance`.

Use at least one seed folder or a jar. Both `configs` and `plugins` accept a single path or a list of up to 32 paths. Supply ordinary files and directories. Rift refuses links and special files in template sources. It publishes persistent and disposable instances by renaming a complete staging directory. A pre-existing destination must carry the matching ownership record. To use your own prepared directory directly, omit `template` and supply a command.

| Storage | Behaviour |
| --- | --- |
| `"persistent"` | Default. Seed once and retain the world across restarts and removal. Later template edits apply only to new instances. |
| `"ephemeral"` | Start with a fresh template in a private subdirectory for each run. Remove that copy on exit. Keep the parent and supervisor log. |
| `"disposable"` | Group templates only. Keep the instance across stops and restarts. On removal, including automatic scale-down, delete its files after checking ownership. |

Use [backups and restores](backups.md) to protect valuable persistent worlds. Use a dedicated parent for disposable instances. Keep other managed servers, the configuration, templates and registration file outside any directory that Rift can delete. A changed or missing ownership record prevents deletion. An abrupt host or proxy failure may leave a temporary `.rift-run-*` directory. Inspect it only after confirming the corresponding game process has stopped.

## Route and scale service groups

A local group allocates consecutive loopback ports. For a [distributed group](managed-peers.md#scale-a-group-across-hosts), replace `port_range` with `hosts` and give each host its own address and port range. Put the group name directly in `routes`. Do not duplicate its members in `backends`. A configuration with only groups still needs `backends = {}`.

```lua
service_groups = {
    arena = {
        template = "match",
        port_range = { 25600, 25603 },
        directory = "servers/{name}",
        storage = "ephemeral",
        balance = "least_players",
        scaling = {
            min_instances = 1,
            max_instances = 4,
            capacity_per_instance = 20,
            target_occupancy_percent = 80,
            spare_instances = 0,
            queue_threshold = 2,
            cooldown_ms = 30000,
        },
    },
},
```

Here the four reserved slots are `arena`, `arena-2`, `arena-3` and `arena-4`. Routing to `arena` chooses an available member. The original game on the first port keeps the process name and directory `arena`. Its individual destination is `arena-1`. The `servers` response includes each game's `destination`, `slot` and `instance_id`.

Use `/server arena-1` or `transfer Alex arena-1` to select the first game. `drain arena-1 on` leaves its siblings available, while `drain arena on` drains the pool. Numbered destinations also work in routes, initial-server lists, hubs, fallbacks and queues. A direct transfer to `arena-1` stops working when that registration is removed. Use the replacement's own destination, such as `arena-5`. As with other slots, configured per-member queue limits apply to later occupants of the endpoint. Use `group stop arena` for the whole group and `stop NAME` for one game.

A slot can change occupants. Each registration has its own `name` and numeric `instance_id` within the group. A restart or committed move preserves both. Removal retires them, including when a scaler removes an idle member. The next occupant of slot `arena-2` in this four-slot group can be `arena-6` on the same port. Its directory, automatic login and backup catalog use the new name. An old `stop arena-2` cannot stop `arena-6`. Use `backups arena-2` to inspect retained local snapshots of the previous game.

Each slot advances its own sequence by the number of slots. Different hosts can register concurrently, so numbers may have gaps. Rift skips reserved backend names. With automatic messaging enabled it also skips existing manual server logins. For a long group name it shortens the stem and adds a discriminator before the numeric suffix to keep the result within 32 bytes.

Use the group's `version` and [translation rules](translation.md#choosing-which-clients-to-translate) to select client protocols for every member. For example, `version = "1.21.11", translation = "newer"` allows that release and newer clients. A reload applies changed rules to new arrivals. Players already in a world keep their negotiated protocols.

The port range is inclusive. The default group directory is `servers/{name}`. A custom directory must contain `{name}`. Rift reserves the range when reading the configuration. Static backends and reserved group ports share a 512-slot table. When the ranges exceed the table, Rift reserves each requested maximum and at least one endpoint per host, then shares the remaining slots evenly among groups that can grow. Keep backend names and endpoints distinct, including the reserved first-member alias.

Change `scaling.max_instances` and run `reload` to raise or lower the ceiling within the reserved range. The group summary shows both `max_instances` and `reserved_ports`. A higher ceiling lets demand or `create arena` allocate more games. It does not change the minimum. To shrink the group, remove surplus registrations first. Stopped games and pending removals still count. A change below the registered count fails and leaves the old configuration in effect. The remaining games keep their ports and names even if only higher-numbered slots remain occupied.

- Use `instances` for a manually managed group. It defaults to one registered member and may be zero. Use `create` and `remove` to change membership. Without a template, Rift creates the directory and launches the supplied command.
- Use `scaling` instead of `instances` for automatic membership. The minimum defaults to one and may be zero. A zero-minimum group with `start_on_connect` can wake for its first player.
- The default `least_players` policy chooses the least occupied available instance. `fill` prefers the busiest member with room. Both count pending connections and skip manually stopped or draining members.
- `capacity_per_instance` is required for scaling. The proxy uses it for admission unless you set an explicit queue capacity. The scaler targets 80 percent occupancy by default, rounded up to whole places. For 20 places at 80 percent, 17 reservations call for two instances.
- `queue_threshold` defaults to one and accepts up to 16,711,425 for a shared queue. Once that many players are waiting, their queue also counts towards demand. The scaler adds `spare_instances` to the required count and clamps the result between the minimum and maximum. It changes one member per cooldown, default 5000 ms, and retires only an idle member. A paused group stops scaling.

### Recover from a failed game

A scaled group lets a failed game use its `restart_retries` first. Once those retries run out, the scaler can retire an idle `disposable` or `ephemeral` game. If the group needs a replacement, Rift uses a spare slot first when one is available. If the group is full, it frees the failed slot so the next game can start with a new name and a fresh template. With both `min_instances` and `spare_instances` set to zero, an empty group can wait for its next player.

The owner waits for players and pending connections to leave, including reservations from other proxies. Manual stops and development mode still take precedence. A persistent world stays registered for an operator to repair and `start`. If a disposable directory has lost its ownership marker, Rift leaves the registration and files in place for inspection.

If replacements keep failing, the delay between retirement and the next automatic launch doubles from the group cooldown, with a minimum of 100 ms and a maximum of five minutes or the configured cooldown, whichever is longer. Check the proxy log for the original failure. A disposable game's own log is deleted with its directory.

## Registration storage

A host with a local service group writes a snapshot beside its configuration by default. For `rift.lua` the file is `rift.lua.managed.json`. Set `managed_state = "state/instances.json"` at the configuration root to choose another path or configure an [instance database](database.md) instead. Use a separate store for each host. Rift holds an exclusive lock beside a file snapshot and saves each intended change atomically before acting.

Rift reads older version 2 snapshots that used the scaling maximum to number replacements. It retains existing names, directories and port assignments. A distributed group upgrading without durable Raft storage uses a separate range of large instance numbers for new allocations because an offline host's last generation is unavailable.

The snapshot records membership, the most recent identifier of each slot, group pauses, development mode, disabled members, host scheduling and pending disposable removals. At startup Rift restores the registrations and can finish interrupted removals. Standalone named servers start from configuration.

With `cluster.storage_path`, Rift also replicates host registrations, including explicit stops for named games. [Portable backups](clustering.md#portable-backups) carry those records and [committed placements](managed-peers.md#move-a-game). Restore world files separately before starting any peer that could launch a game.

If the snapshot is unreadable, inconsistent or refers to different names or ports, Rift rejects it. Restore a compatible snapshot or, with Rift stopped and after checking any pending removals, move it aside to start from configuration. Directory data has its own lifecycle independent of this snapshot.

## Operate a running server

Enable the commented `admin` setting in either example and give the proxy and CLI the same `RIFT_ADMIN_TOKEN` of 32 to 1024 printable non-space ASCII bytes. The local operator CLI then supports these commands.

```sh
./rift admin servers
./rift admin start survival
./rift admin console survival say Server maintenance in ten minutes
./rift admin logs survival
./rift admin restart survival
./rift admin stop survival

./rift admin groups
./rift admin create arena
./rift admin remove arena-2
./rift admin group stop arena
./rift admin group start arena
./rift admin group mode arena dev
./rift admin group mode arena active
```

Changes are asynchronous. Inspect `servers` or `groups` for completion, process state, player and reservation counts, retry exhaustion, last errors and retiring instances. A manual stop disables automatic wake until `start`. A group stop prevents new joins and lets occupied instances drain. A group start enables and starts registered members.

Development mode freezes automatic creation and removal, including scale-up on demand. Existing players stay connected. New arrivals need `rift.group.arena.dev` for any member of `arena`, including direct joins, fallbacks and transfers. An authorized `/server DESTINATION PLAYER` can override this gate. Operators can still create members, remove empty members and start or stop games manually. The mode is independent of the group pause. Starting a paused group leaves its development setting in place.

Rift merges standard output and error into `rift-server.log` in each configured directory, rotates at 32 MiB and retains one previous generation. [The logs command](admin.md#follow-a-managed-server-log) returns the latest 64 KiB of the current file or a page starting at a byte cursor. A console line can contain up to 4,096 UTF-8 bytes without control characters. Limit access to the console and logs since a server or plugin can print sensitive data.

When metrics are enabled, `rift_managed_running` and `rift_managed_reservations` are per-backend gauges. `rift_managed_starting` and `rift_managed_failed` count registered instances in those states.

Reload keeps running processes and reservations intact. You can tune scaling thresholds, cooldowns and balancing, change compatible group launch settings for the next start, or update templates, Git sources and software downloads. Existing persistent directories keep their contents. An active install, copy or lifecycle transition can block a conflicting edit. Retry after it completes.

Keep slot identities, port ranges, storage, paths, keeper settings, resource reservations and isolation rules stable. Changing these, changing a named server’s launch command or moving the registration store requires a restart. A kept game must first be stopped before changing its launch binding. During proxy shutdown, Rift drains client sessions first. By default it then requests stops in parallel, forcibly terminates overdue children and reaps them. A ready server with `keep_running = true` remains under its keeper's supervision until you stop it or an optional timeout expires.

## Optional Linux restrictions

The default process supervisor works without additional host services. On Linux you can opt into filesystem restrictions, resource limits or both for a named server or group.

```lua
isolation = {
    read = { "/opt/jdk" },
    write = { "/srv/game-cache" },
},
limits = {
    cgroup = "/sys/fs/cgroup/rift-delegated",
    memory_mb = 2048,
    pids = 128,
},
```

`isolation = true` requires Landlock ABI 3 or later. Rift allows the game directory, standard system runtime paths and selected system files needed by launchers. The table form adds up to 32 existing paths. Read grants include execution. Write grants include full access. The child gets its working directory as `TMPDIR`. Landlock limits filesystem access. Network access and process privileges still require appropriate host controls.

`limits` requires a writable delegated cgroup v2 parent and at least one of `memory_mb` or `pids`. The memory cap covers the whole group, so allow overhead beyond the Java heap. Rift creates a leaf for each instance, attaches the child before execution and removes the leaf after exit. A host that lacks the requested restrictions fails validation or launch. Rift never retries by silently dropping a requested restriction.
