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
| `java/client/build/libs/rift-client-<version>-all.jar` | Standalone client including the API, QUIC implementation and its service providers |

For a Paper plugin, copy the API jar into your project's `libs/` directory.
Declare it with `compileOnly(files("libs/rift-api-<version>.jar"))` and add
`depend: [RiftPerms]` to `plugin.yml`. Let the server load the API from
RiftPerms. Bundling a second copy creates a separate service registry.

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
    "rift.network.player", "rift.network.connect",
    "game.chat", "game.echo",
  },
  subscribe = { "game.chat", "rift.events.players" },
},
```

Treat player directories as privileged. They include hidden players.
A `server.NAME` principal can request transfers only for players currently
on that backend on the receiving proxy. The broader `players = true`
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
| `players()`, `players(server)` | All online players or the players on one exact backend |
| `player(name)`, `player(uuid)` | Optional player with name, UUID, server, proxy peer, client protocol and visibility |
| `connect(uuid, server)`, `connectToGroup(uuid, group)` | Request a transfer to a server or a configured group route |
| `messages()` | Live publish, request/reply and subscriptions |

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

### Local permissions and contexts

`check`, `trace`, `meta`, `groupsOf`, `inGroup` and `compiled` use the local
snapshot. A valid snapshot with no matching rule returns
`Tristate.UNDEFINED`. An unavailable snapshot returns `Tristate.FALSE`.
`load(uuid)` fetches an offline player's snapshot asynchronously.
`fetchGroup(name)` requests a compiled group including inheritance.
`groups()` returns cached weights if the group directory is enabled.

```java
var id = player.getUniqueId();
var active = permissions.contexts().of(player);
var explanation = permissions.trace(id, "build.place", active);
var title = permissions.meta(id, active).value("title").orElse("");

var updates = permissions.onUpdate(uuid -> logger.fine("Refreshed " + uuid));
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
command. It requires the literal `rift.perms.command` publish grant.
See [command authorization](permissions-backends.md#restrict-the-grants)
before enabling it. An accepted edit may still be awaiting replication.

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
    try (var permissions = PermissionsClient.builder().messaging(bus)
            .server(network.localServer()).group(network.localGroup().orElse(null)).build()) {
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
opting into `.lastSnapshot(true)`. The caller owns the bus. Close it after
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

## Operator commands

Create a dedicated principal with `control = true` and individual publish
grants such as `rift.control.status` and `rift.control.cluster`.
`io.github.jotrorox.rift.control.RiftControl` uses that principal's bus.

```java
var control = new io.github.jotrorox.rift.control.RiftControl(bus);
var status = control.status().join();
System.out.println(status.players() + " players at generation " + status.generation());
control.nodes().join().forEach(peer -> System.out.println(peer.name() + " " + peer.connected()));
```

`cluster`, `plugins`, `servers`, `groups` and `templates` return immutable
JSON snapshots. Methods for `maintenance`, `drain`, `transfer`, `reload`,
`start`, `stop`, `restart`, `create`, `remove`, `sync` and `download` map
to the [built-in requests](messaging.md#built-in-requests). Pass the desired
state to `maintenance` or `drain`. A true result means Rift accepted the
request. The methods never retry a mutation. `ControlException` carries a
service refusal. A missing grant causes a transport `MessagingException`.
