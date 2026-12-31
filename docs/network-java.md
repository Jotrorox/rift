# Java clients

Use `RiftNetwork` for directories, transfers and messages and
`RiftPermissions` for local checks. [RiftPerms](permissions-backends.md#paper)
provides both services on Paper. Standalone Java processes can open their
own QUIC connection and use the same APIs. The proxy runs entirely in Gyr.

## Build and install

Use JDK 21. In the source tree run the following command.

```sh
(cd java && ./gradlew build)
```

The version comes from [VERSION](../VERSION). Set `RIFT_JAVA_BUILD_DIR` to an
absolute directory to put all module outputs beneath a separate build root.

| Artifact | Use |
| --- | --- |
| `java/api/build/libs/rift-api-<version>.jar` | Compile-time API for Paper plugins |
| `java/paper/build/libs/RiftPerms-<version>.jar` | Installed Paper plugin, including both APIs |
| `java/test/build/libs/rift-test-<version>.jar` | Plugin test doubles with the client and API on the test classpath |
| `java/client/build/libs/rift-client-<version>-all.jar` | Standalone client including the API, QUIC implementation and its service providers |

For a Paper plugin, copy the API jar into your project's `libs/` directory.
Declare it with `compileOnly(files("libs/rift-api-<version>.jar"))` and add
`depend: [RiftPerms]` to `plugin.yml`. Let the server load the API from
RiftPerms. Bundling a second copy creates a separate service registry.

### Maven dependencies

Published releases are available from the
[Rift Maven repository](https://jotrorox.github.io/rift/maven/).
All publications use the group
`io.github.jotrorox.rift` and include source and Javadoc jars. Use
`rift-client` for standalone code. The `rift-paper` artifact is the
installable shaded plugin. In a Paper plugin project, set the Gradle
property `riftVersion` to the release version without its leading `v`.

```kotlin
repositories {
    maven { url = uri("https://jotrorox.github.io/rift/maven/") }
    mavenCentral()
}
val riftVersion = providers.gradleProperty("riftVersion").get()
dependencies {
    compileOnly("io.github.jotrorox.rift:rift-api:$riftVersion")
    testImplementation("io.github.jotrorox.rift:rift-test:$riftVersion")
}
```

To use a checkout directly, run
`(cd java && ./gradlew publishAllPublicationsToReleaseRepository)`,
replace the URL above with the absolute path to `java/build/maven` or
`$RIFT_JAVA_BUILD_DIR/maven`, and use the checkout's [VERSION](../VERSION).
The optional `GitHubPackages` publishing repository is configured when
`GITHUB_REPOSITORY` names the owner and repository. Supply Gradle's
`GitHubPackagesUsername` and `GitHubPackagesPassword` credentials only for
that publishing task.

### Package a release

The Java workflow builds and tests the four modules, verifies the
standalone and Paper jars against their Maven publications, and gives
the release job three files with SHA-256 checksums. Download
`RiftPerms-<version>.jar` for Paper or `rift-client-<version>-all.jar`
for a standalone program. The third file, `rift-maven-<version>.zip`,
contains all four Maven modules.

Pages merges the Maven archives from published releases and rebuilds
each module's version index and checksums. To test the same process
offline, run these commands from a checkout with a fresh output directory.

```sh
(cd java && ./gradlew build publishAllPublicationsToReleaseRepository)
python3 scripts/java-maven.py package build/java-assets
python3 scripts/java-maven.py pages build/check/maven --archives build/java-assets
```

Add older Maven archives to `build/java-assets` before the last command
to include previous versions. The [packaging script](../scripts/java-maven.py)
refuses to overwrite a populated repository.

## Set grants

The [messaging listener](messaging.md#connect-a-client) authenticates each
connection with TLS and a principal token. Add publish grants for the
operations a plugin needs. For example, a backend named `lobby` can use
this entry alongside its [permission settings](permissions-backends.md).

```lua
{
  name = "server.lobby",
  token_env = "RIFT_LOBBY_TOKEN",
  publish = {
    "rift.perms.revision", "rift.perms.subject.get",
    "rift.network.servers", "rift.network.players",
    "rift.network.player", "rift.network.connect", "rift.server.state",
    "game.chat", "game.echo",
  },
  subscribe = { "game.chat", "rift.events.players", "rift.events.servers" },
},
```

Treat player directories as privileged. They include hidden players.
A `server.NAME` principal can request transfers only for players currently
on that backend. The broader `players = true`
capability allows transfers for other players too. The standalone control
API requires its own [operator grants](#operator-commands).

## Use the Paper services

```java
import io.github.jotrorox.rift.network.RiftNetwork;
import io.github.jotrorox.rift.permissions.RiftPermissions;
import io.github.jotrorox.rift.permissions.Tristate;

RiftNetwork network = RiftNetwork.get();
RiftPermissions permissions = RiftPermissions.get();

if (permissions.check(player, "games.join") == Tristate.TRUE) {
    network.connect(player.getUniqueId(), "games")
            .thenAccept(queued -> logger.info("Transfer queued = " + queued));
}
```

The Bukkit services manager also exposes both interfaces. Network operations
return futures. Schedule callbacks onto the appropriate game thread before
accessing Bukkit state. A successful transfer response means that Rift queued
the request. Check the directory to confirm arrival.

| Network call | Result |
| --- | --- |
| `servers()`, `servers(serverOrGroup)` | Server name, service group, state, player count and optional capacity |
| `players()`, `players(serverOrGroup)` | All online players or those on a matching backend or service group |
| `player(name)`, `player(uuid)`, `player(connectionId)` | Optional player with name, UUID, session ID, server, proxy peer, client protocol, locale and visibility |
| `connect(uuid, server)`, `connectToGroup(uuid, group)` | Request a transfer to a server or a configured group route |
| `messages()` | Live publish, request/reply and subscriptions |

Use `servers(scope, offset, limit)` and `players(scope, offset, limit)` for
large directories. Pass a server, a group or `null` for the whole network.
The offset starts at zero and counts matching rows. The roster can change
between requests. A player's `connectionId()` stays the same across a server
switch and changes on reconnect. Both transfer methods accept this ID in
place of a UUID to address one session. A numeric player name remains a
string. The optional `locale()` comes from client settings.

Only display `entry.listed()` players on a public page. On the viewer's game
thread use `entry.isVisibleTo(viewer.getUniqueId(), viewer::hasPermission)`.
It checks the optional `entry.visibleTo()` permission, always shows a viewer
their own entry and hides restricted players when the rule is unavailable.
The receiving proxy evaluates its own permission rules. A remote peer's
transient contexts are unavailable to it.

`NetworkException` distinguishes a denied grant, a refused operation,
malformed data and an unavailable connection. A request can also fail with
`NetworkTimeoutException`. Check the cause of the failed future. A timed-out
operation may have reached the proxy.

### Report a backend state

A backend may replace its own service label, properties and drain request
with `network.reportState("INGAME", Map.of("map", "Desert"), true)`.
Its future returns a `ServerReport` with both `selfDraining()` and effective
`draining()`. Clear the report with `network.reportState(null, Map.of(), false)`.
This leaves any operator drain in force. Each `ServerInfo` exposes
`serviceState()`, `properties()`, `selfDraining()` and `operatorDraining()`.
Use `acceptsPlayers()` for the effective state.

### Local permissions and contexts

`check`, `trace`, `meta`, `groupsOf`, `inGroup` and `compiled` use the local
snapshot. A valid snapshot with no matching rule returns
`Tristate.UNDEFINED`. An unavailable snapshot returns `Tristate.FALSE`.
`load(uuid)` fetches an offline player's snapshot asynchronously.
`fetchGroup(name)` requests a compiled group including inheritance.
`groups()` returns cached weights if the group directory is enabled.
`onGroups` runs after the new directory is installed, so its callback
can read updated weights. Schedule any Bukkit changes on the player thread.

```java
var id = player.getUniqueId();
var active = permissions.contexts().of(player);
var explanation = permissions.trace(id, "build.place", active);
var title = permissions.meta(id, active).value("title").orElse("");

var updates = permissions.onUpdate(uuid -> logger.fine("Refreshed " + uuid));
var groupUpdates = permissions.onGroups(() -> logger.fine("Groups loaded " + permissions.groups().size()));
var regions = permissions.contexts().register(
        (org.bukkit.entity.Player who, io.github.jotrorox.rift.permissions.ContextSet.Builder out) -> {
            String region = cachedRegions.get(who.getUniqueId());
            if (region != null) out.add("region", region);
        });
```

Keep these handles and close them when disabling your plugin. Context
calculators may run off the main thread. Use thread-safe data and keep them
fast. The adapter owns `server`, `group`, `world`, `dimension` and `gamemode`.
It ignores attempts to replace these keys. Custom keys apply to local checks.
To let the proxy use selected keys too, enable [context reporting](permissions-backends.md#report-custom-contexts).
Standalone clients can call `client.reportContexts(id, active, Set.of("region"))`
on a `PermissionsClient`. Recompute `active` before each renewal.

`permissions.command(id, "check Builder build.place")` forwards a player
command. Pass `List.of("check", "Builder", "build.place")` in place of
the string to request an Adventure JSON reply through `component()`.
Use `text()` when the component is absent. Both forms require the literal
`rift.perms.command` publish grant.
See [command authorization](permissions-backends.md#restrict-the-grants)
before enabling it. An accepted edit may still be awaiting replication.
A timeout leaves the outcome uncertain. Check the audit log before retrying.

### Typed permission edits

Import the records in `io.github.jotrorox.rift.permissions`. Mutations use
the exact `rift.perms.apply` grant and the same actor checks as commands.
The following example assumes the caller has confirmed the change.

```java
var actor = new Actor.Player(player.getUniqueId());
var edit = Change.setNode(SubjectRef.user(targetId),
        Node.permission("build.place", true).context("world", "spawn"));
var listener = permissions.events().subscribe(PermissionChangeEvent.class,
        change -> logger.info("Committed revision " + change.revision()));
permissions.preview(actor, edit).thenCompose(preview -> {
    logger.info("Proposed effects " + preview.count());
    return permissions.apply(actor, edit, "Granted spawn access");
});
```

Close `listener` on plugin shutdown. A preview returns the current revision,
the total number of effects, before/after pairs and a truncation flag.
Another writer may commit before the edit. The write returns an `Applied`
result with the proxy's revision, effect count, changed users and groups.
When `queued()` is true the cluster still has to commit the change.
`subjectsTruncated()` signals a partial list of affected users or groups.
The low-level `Replica.applyUpdate` asks for a full refresh on a missing
revision or truncated list. `PermissionsClient` manages refreshes itself.
Use `Change.batch(...)` to submit related operations together. The
`user(id)`, `group(name)` and `track(name)` handles also build typed edits.
A null actor requires a control principal.

`PermissionsClient` additionally exposes `hello()`, `fetchGroups(query)`,
`registerPermissions(entries)` and `resync()`. See the
[grant list](permissions-backends.md#restrict-the-grants) before enabling writes.

## Standalone Java

Configure `RIFT_BUS_ADDRESS`, `RIFT_BUS_SERVER_NAME`, `RIFT_BUS_CERT` and
`RIFT_BUS_TOKEN` as described in [backend setup](permissions-backends.md#connect-a-backend).
Set `RIFT_SERVER_NAME` and optionally `RIFT_SERVER_GROUP` for backend APIs.
A comma-separated `RIFT_BUS_ADDRESSES` list takes precedence over a single
address. The client tries the next address on failure. Use the actual
player's proxy for operations that check local backend ownership.

```java
import io.github.jotrorox.rift.messaging.MessagingClient;
import io.github.jotrorox.rift.network.client.NetworkClient;
import io.github.jotrorox.rift.permissions.client.PermissionsClient;
import java.util.concurrent.TimeUnit;

try (var bus = MessagingClient.builder().fromEnvironment().build()) {
    bus.connected().get(10, TimeUnit.SECONDS);
    var network = NetworkClient.builder().messaging(bus).fromEnvironment().build();
    try (var permissions = PermissionsClient.builder().messaging(bus).fromEnvironment().build()) {
        for (var player : network.players(network.localServer()).join()) {
            permissions.playerJoined(player.uuid()).join();
            System.out.println(player.name() + " " + permissions.check(player.uuid(), "build.place"));
            permissions.playerLeft(player.uuid());
        }
    }
}
```

Use `playerJoined` and `playerLeft` to track online players continuously.
The client polls the committed revision and refreshes changed snapshots.
Read [refresh and outages](permissions-backends.md#refresh-and-outages) before
opting into `.offlinePolicy(OfflinePolicy.lastSnapshot(path))` or
`.offlinePolicy(OfflinePolicy.fallbackFile(path))` on the builder.
The caller owns the bus. Close it after
all clients and subscriptions that use it.

### Live and retained messages

Payloads are bytes. A subscription stays registered until closed. After a
disconnect the client re-establishes subscriptions with exponential backoff.
Live events during the outage are lost. Publications and commands never
retry automatically. A handler that replies to requests needs publish access
to the broker's reply inbox, typically `_INBOX.>`.

```java
var messages = network.messages();
var subscription = messages.subscribe("game.chat", event -> logger.info(event.text())).join();
messages.publish("game.chat", payload).join();
var reply = messages.request("game.echo", payload, java.time.Duration.ofSeconds(2)).join();
subscription.close();
```

Standalone code can also register
`RiftEvents.players(bus, event -> logger.info(event.kind() + " " + event.name()))`
from `io.github.jotrorox.rift.control`. This requires a subscribe grant for
`rift.events.players`. The resulting future supplies a closeable subscription.
The same class exposes `control`, `lifecycle`, `reload`, `servers`, `instances`,
`plugins`, `cluster` and `permissions`. Each method subscribes to
`rift.events.<method>`. Cluster peer incarnations use `BigInteger` to
represent the full unsigned range.

Player events distinguish `JOIN`, `LEAVE`, `SWITCH` and `VISIBILITY`.
Use `connectionId()` to match a notification to the active session.
A switch carries the old server in `previous()`. A visibility change carries
the old and new permissions in `previousVisibleTo()` and `visibleTo()`.
An empty permission means the player is public. Recheck the directory on
reconnect to pick up any changes missed during a disconnect.

To share one handler across subjects, grant the matching subscription and
use `RiftEvents.subscribe(bus, RiftEvents.ALL, listener)`. The listener
receives a typed `RiftEvents.Event`. To inspect unknown or malformed
messages yourself, subscribe through the bus and call `RiftEvents.parse(message)`.
It returns an empty optional for unsupported data.

For manual replies, subscribe to an inbox such as
`MessagingClient.privateInbox("lobby", "orders.1")` and pass the subject
as the reply argument to `bus.publish`. The corresponding subscribe grant is
`_INBOX.server.lobby.>`. Ordinary `request` calls create a private inbox
automatically.

For [retained streams](messaging.md#retained-streams), configure the stream
and grant publish and subscribe rights to the selected subjects. Process a
delivery successfully before acknowledging it. Reopen a named consumer with
the same settings after a restart.

```java
import io.github.jotrorox.rift.messaging.ConsumerConfig;

var stored = bus.streamPublish("jobs", "game.tasks.save", payload).join();
var worker = bus.consumer("jobs", "worker", ConsumerConfig.of("game.tasks.>")).join();
for (var delivery : worker.fetch(16).join()) {
    process(delivery.message().payload());
    worker.ack(delivery).join();
}
```

## Plugin tests without a proxy

The `rift-test` module provides `InMemoryRiftPermissions`,
`MockBukkitPermissions` and `InMemoryRiftNetwork` under the API's
`permissions.test` and `network.test` packages. The doubles resolve
contexts, apply changes, report events, transfer players and deliver
in-process bus messages synchronously.

```java
var permissions = InMemoryRiftPermissions.builder()
        .group("builder", group -> group.permission("build.*", true))
        .user(id, user -> user.parent("builder"))
        .build();
var network = InMemoryRiftNetwork.builder("lobby")
        .server("lobby").server("arena").player(id, "Builder", "lobby").build();
assert permissions.check(id, "build.place") == Tristate.TRUE;
assert network.connect(id, "arena").join();
assert network.player(id).join().orElseThrow().server().equals("arena");
```

Install the service with `MockBukkitPermissions.install(plugin, permissions)`
and call `uninstall(permissions)` during teardown. Include MockBukkit and
the Paper API on the test classpath when using this helper. The permission
double accepts a `commands(...)` handler for command forwarding tests.

## Player administration

Give a trusted service `players = true` and publish access to the
`rift.players` operations it needs. The `RiftPlayers` client covers the
online directory and player actions. Use it with a dedicated bus connection.
For example, the following calls need `rift.players.get`,
`rift.players.title-json` and `rift.players.broadcast`.

```java
import io.github.jotrorox.rift.control.RiftPlayers;
import io.github.jotrorox.rift.messaging.Json;

var players = new RiftPlayers(bus);
var session = players.get("Builder").join();
if (session.isPresent()) {
    var title = Json.parse("{\"text\":\"Welcome\",\"color\":\"aqua\"}");
    var timing = new RiftPlayers.Timing(10, 70, 20);
    players.titleJson(session.get().connectionId(), title, null, timing).join();
}
int delivered = players.broadcast("A new round starts soon", "arena").join();
```

`list` and `names` accept a prefix, a server or group, an offset and a
limit. Use `message`, `actionBar`, `title`, `kick` and `transfer` with a
name, UUID string or numeric connection ID. Each text operation also has
a `Json` variant for a chat component. Title intervals are in game ticks
from 0 through 1200. Omit timings with `null` for the proxy defaults.
Omit the scope from `broadcast` or `broadcastJson` to reach all players.

History queries may include a stored IP address. Grant the exact
`rift.players.lookup`, `rift.players.search` or `rift.players.set_language`
subject for each operation. A wildcard grant excludes all three. Pass
`null` to `setLanguage(nameOrUuid, null)` to clear the stored override.

## Operator commands

Create a dedicated principal with `control = true` and individual publish
grants such as `rift.control.status` and `rift.control.cluster`.
`io.github.jotrorox.rift.control.RiftControl` uses that principal's bus.

```java
var control = new io.github.jotrorox.rift.control.RiftControl(bus);
var status = control.status().join();
System.out.println(status.players() + " players at generation " + status.generation());
control.peers().join().forEach(peer -> System.out.println(peer.name() + " " + peer.connected()));
```

`status.connections()` and `status.backendStates()` carry typed rows.
Use `status(scope, offset, limit, backendOffset, backendLimit)` for a page.
Start both offsets at zero. Advance each list with `nextOffset()` and
`nextBackendOffset()` while present. Counts reflect the whole proxy.

The `nodes()` call requires `rift.control.nodes` and returns managed hosts
with scheduling state, capacity and template caches. `peers()` and
`members()` use `rift.control.cluster` for active peer connections and
the membership ledger, including retired identities. The same grant
allows membership changes through `addLearner`, `promote`, `demote`,
`removeLearner`, `replaceFencedLearner`, `leave` and `transferLeadership`.
Check the current ledger after a queued change.

`votingState()` uses the cluster grant to read the Raft leader, term,
applied index and voting membership. `voters()` contains permanent numeric
IDs from 1 through 255. Match each one with `ClusterMember.id()`. During
joint consensus, `outgoingVoters()` holds the previous voter set. Live
`RiftEvents.Membership` events identify voters and learners by name.

`components()`, `pluginStatus(name)`, `pluginLogs(name)` and
`restartPlugin(name)` use `rift.control.plugins`. Individual status includes
hooks, commands, capabilities and hot reload support in `details()`.

`cluster`, `plugins`, `servers`, `groups` and `templates` return immutable
JSON snapshots. Methods for `maintenance`, `drain`, `transfer`, `reload`,
`start`, `stop`, `restart`, `create`, `remove`, `sync` and `download` map
to the [built-in requests](messaging.md#built-in-requests). Pass the desired
state to `maintenance` or `drain`. A true result means Rift accepted the
request. The methods never retry a mutation. `ControlException` carries a
service refusal. A missing grant causes a transport `MessagingException`.
