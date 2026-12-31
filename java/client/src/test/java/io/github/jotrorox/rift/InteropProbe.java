package io.github.jotrorox.rift;

import io.github.jotrorox.rift.control.RiftControl;
import io.github.jotrorox.rift.control.RiftEvents;
import io.github.jotrorox.rift.control.RiftPlayers;
import io.github.jotrorox.rift.messaging.ConnectionListener;
import io.github.jotrorox.rift.messaging.ConsumerConfig;
import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.messaging.MessagingClient;
import io.github.jotrorox.rift.network.NetworkException;
import io.github.jotrorox.rift.network.RiftNetwork;
import io.github.jotrorox.rift.network.client.NetworkClient;
import io.github.jotrorox.rift.permissions.Actor;
import io.github.jotrorox.rift.permissions.Change;
import io.github.jotrorox.rift.permissions.ContextSet;
import io.github.jotrorox.rift.permissions.Node;
import io.github.jotrorox.rift.permissions.PermissionChangeEvent;
import io.github.jotrorox.rift.permissions.PermissionException;
import io.github.jotrorox.rift.permissions.SubjectRef;
import io.github.jotrorox.rift.permissions.Tristate;
import io.github.jotrorox.rift.permissions.client.PermissionsClient;
import io.github.jotrorox.rift.permissions.client.OfflinePolicy;
import io.github.jotrorox.rift.permissions.client.Protocol;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletionException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import java.util.function.BooleanSupplier;

/** Started by tests/permissions_backends.py using both the client and the shaded plugin jar. */
@SuppressWarnings("try")
public final class InteropProbe {
    private InteropProbe() {}

    private static void check(boolean value, String test) {
        if (!value) {
            throw new AssertionError(test);
        }
    }

    private static void await(BooleanSupplier done, String test) throws InterruptedException {
        long end = System.nanoTime() + TimeUnit.SECONDS.toNanos(30);
        while (!done.getAsBoolean()) {
            check(System.nanoTime() < end, test);
            Thread.sleep(25);
        }
    }

    private static void messages(MessagingClient bus, RiftNetwork network) throws Exception {
        byte[] body = {0, 1, 2, 0, -1};
        var echo = network.messages().request("game.echo", body, Duration.ofSeconds(3)).join();
        check(Arrays.equals(body, echo.payload()), "binary request");
        String inbox = MessagingClient.privateInbox("lobby", "test.java");
        var manual = new CompletableFuture<byte[]>();
        try (var ignored = bus.subscribe(inbox, null, msg -> manual.complete(msg.payload())).join()) {
            bus.publish("game.echo", inbox, body).join();
            check(Arrays.equals(body, manual.get(5, TimeUnit.SECONDS)), "manual reply");
        }
        var received = new CompletableFuture<byte[]>();
        var subscription = network.messages().subscribe("game.chat", msg -> received.complete(msg.payload())).join();
        try {
            network.messages().publish("game.chat", body).join();
            check(Arrays.equals(body, received.get(5, TimeUnit.SECONDS)), "publish");
        } finally {
            subscription.close();
        }
        var record = bus.streamPublish("jobs", "game.jobs.batch", body).join();
        var config = ConsumerConfig.builder("game.jobs.>").maxAckPending(65_536).build();
        var consumer = bus.consumer("jobs", "worker", config).join();
        var delivery = consumer.fetch(256).join().getFirst();
        check(record.sequence() == delivery.sequence() && Arrays.equals(delivery.message().payload(), body), "fetch");
        consumer.ack(delivery).join();
        check(consumer.fetch(1).join().isEmpty(), "ack");
        consumer.delete().join();
    }

    private static void reports(MessagingClient bus, RiftNetwork network) throws Exception {
        var received = new CompletableFuture<RiftEvents.Server>();
        try (var ignored = RiftEvents.servers(bus, received::complete).join()) {
            var properties = Map.of("map", "Desert", "round", "3");
            var report = network.reportState("INGAME", properties, true).join();
            check(report.server().equals("lobby") && report.draining() && report.selfDraining(), "self drain");
            var event = received.get(5, TimeUnit.SECONDS);
            check(event.draining() && event.properties().equals(properties), "server event");
            var server = network.servers("lobby").join().getFirst();
            check(server.serviceState().orElseThrow().equals("INGAME") && server.properties().equals(properties)
                    && !server.acceptsPlayers() && server.selfDraining() && !server.operatorDraining(), "directory report");
            var cleared = network.reportState(null, Map.of(), false).join();
            check(cleared.state().isEmpty() && cleared.properties().isEmpty() && !cleared.draining(), "clear state");
        }
    }

    private static void players(MessagingClient bus, UUID id) {
        var players = new RiftPlayers(bus);
        var player = players.get(id).join().orElseThrow();
        check(players.get(player.connectionId()).join().orElseThrow().equals(player), "connection id lookup");
        check(players.list("Bui", "lobby", 0, 1).join().equals(List.of(player)), "paged roster");
        check(players.list("games").join().isEmpty(), "empty server");
        check(players.names("Bui", "lobby", 0, 1).join().equals(List.of(player.name())), "sorted names");
        var proxy = new RiftControl(bus);
        var first = proxy.status(null, 0, 1, 0, 1).join();
        check(first.players() == 1 && first.connections().equals(List.of(player))
                && first.nextOffset().isEmpty() && first.backendStates().size() == 1, "paged status");
        int next = first.nextBackendOffset().orElseThrow();
        var second = proxy.status(null, 1, 1, next, 1).join();
        check(second.nextBackendOffset().isEmpty() && second.connections().isEmpty()
                && second.backend("lobby").isPresent(), "backend offset");
        check(proxy.status("games", 0, 1, 0, 1).join().connections().isEmpty(), "scoped status");
        var stored = players.lookup(id.toString()).join().orElseThrow();
        check(stored.online() && stored.lastIp().isEmpty(), "online history with IP recording disabled");
        check(players.search("Bui", 10).join().getFirst().uuid().equals(id), "history prefix");
        check(players.setLanguage("Builder", "de_DE").join()
                && players.lookup("Builder").join().orElseThrow().language().orElseThrow().equals("de_DE")
                && players.setLanguage("Builder", null).join(), "language changes");
        var rich = Json.parse("{\"text\":\"rich\",\"color\":\"aqua\"}");
        long target = player.connectionId();
        check(players.message(target, "plain").join() && players.messageJson("Builder", rich).join(), "messages");
        check(players.actionBar(target, "plain").join() && players.actionBarJson(target, rich).join(), "action bars");
        var timing = new RiftPlayers.Timing(5, 40, 10);
        check(players.title(target, "plain", "sub", timing).join()
                && players.titleJson(target, rich, null, null).join(), "titles");
        check(players.broadcast("plain", "lobby").join() == 1 && players.broadcastJson(rich).join() == 1
                && players.broadcast("empty", "games").join() == 0, "broadcast scope");
        check(!players.kick("absent", "reason").join() && !players.kickJson("absent", rich).join()
                && !players.transfer("absent", "games").join(), "missing player actions");
    }

    private static void edits(MessagingClient bus, PermissionsClient permissions, UUID id) throws Exception {
        var hello = permissions.hello().join();
        check(hello.protocol() == 1 && hello.externalContexts().contains("region"), "permissions hello");
        var registration = new Protocol.RegisteredPermission("java.example", "Demo", Protocol.PermissionDefault.FALSE, "demo");
        var entries = new ArrayList<Protocol.RegisteredPermission>();
        entries.add(registration);
        for (int i = 0; i < 256; i++) {
            entries.add(new Protocol.RegisteredPermission("demo.node." + i, "Demo", Protocol.PermissionDefault.OP, "demo"));
        }
        check(permissions.registerPermissions(entries).join() == entries.size(), "registry append");
        check(permissions.registerPermissions(List.of(registration)).join() == 1, "registry replacement");
        var query = new Protocol.GroupsGetRequest(List.of("builder"), true);
        var directory = permissions.fetchGroups(query).join().groups();
        check(directory.size() == 1 && !directory.getFirst().nodes().isEmpty(), "typed groups");
        var grant = Change.setNode(SubjectRef.user(id), Node.permission("java.example", true));
        try {
            permissions.apply(new Actor.Player(id), grant, "no grant").join();
            throw new AssertionError("an unprivileged user changed a permission");
        } catch (CompletionException denied) {
            check(denied.getCause() instanceof PermissionException, "unexpected refusal");
        }
        var observed = new CompletableFuture<PermissionChangeEvent>();
        var feed = new CompletableFuture<PermissionChangeEvent>();
        try (var subscription = permissions.events().subscribe(PermissionChangeEvent.class, observed::complete);
                var stream = RiftEvents.permissions(bus, feed::complete).join();
                var control = MessagingClient.builder().fromEnvironment().token(System.getenv("RIFT_OPERATOR_TOKEN")).build();
                var operator = PermissionsClient.builder().messaging(control).server("lobby").build()) {
            control.connected().get(15, TimeUnit.SECONDS);
            players(control, id);
            var view = operator.preview(null, grant).join();
            check(view.count() == 1 && view.ops().size() == 1 && view.revision() == hello.revision(), "preview");
            check(permissions.hello().join().revision() == hello.revision(), "preview committed");
            var edit = operator.apply(null, grant, "Java integration").join();
            check(edit.revision() > view.revision() && edit.ops() == 1 && edit.changedUsers().contains(id), "edit");
            var changed = observed.get(5, TimeUnit.SECONDS);
            check(changed.revision() == edit.revision() && changed.changed().contains(id)
                    && "Java integration".equals(changed.reason()) && changed.ops().equals(view.ops()), "change event");
            check(changed.equals(feed.get(5, TimeUnit.SECONDS)), "permission event stream");
            await(() -> permissions.check(id, "java.example") == Tristate.TRUE, "local edit");
            check(operator.resync().join().resync() > hello.resync(), "resync");
        }
    }

    private static void offline(MessagingClient bus, UUID id, Path cache) throws Exception {
        try (var restored = PermissionsClient.builder().messaging(bus).server("lobby")
                .offlinePolicy(OfflinePolicy.lastSnapshot(cache)).build()) {
            restored.playerJoined(id).get(1, TimeUnit.SECONDS);
            check(restored.check(id, "java.example") == Tristate.TRUE, "disk grant");
            check(restored.check(id, "build.place") == Tristate.FALSE, "disk denial");
        }
        var fallback = Files.writeString(Path.of("java-fallback.json"), """
                {"groups":[{"name":"default","nodes":[{"kind":"permission","key":"fallback.join","value":true}]}]}
                """);
        try (var emergency = PermissionsClient.builder().messaging(bus).server("lobby")
                .offlinePolicy(OfflinePolicy.fallbackFile(fallback)).build()) {
            emergency.playerJoined(id).get(1, TimeUnit.SECONDS);
            check(emergency.check(id, "fallback.join") == Tristate.TRUE, "fallback grant");
            check(emergency.check(id, "java.example") == Tristate.UNDEFINED, "fallback context");
        }
    }

    public static void main(String[] args) throws Exception {
        if (args[0].equals("--prelogin")) {
            UUID id = UUID.fromString(args[1]);
            try (var bus = MessagingClient.builder().fromEnvironment().build();
                    var client = PermissionsClient.builder().messaging(bus).server("lobby").build()) {
                await(client::isAvailable, "pre-login connection");
                System.out.println("LISTENING");
                check(System.in.read() >= 0, "missing pre-login handshake");
                check(client.compiled(id).isEmpty(), "unsolicited grant was visible");
                client.load(id).get(5, TimeUnit.SECONDS);
                client.playerJoined(id).get(5, TimeUnit.SECONDS);
                check(client.check(id, "build.place") == Tristate.TRUE, "pushed grant");
                client.playerLeft(id);
                check(client.compiled(id).isEmpty(), "grant retained after leave");
            }
            return;
        }
        UUID id = UUID.fromString(args[0]);
        Path cache = Path.of("java-cache.json");
        Files.deleteIfExists(cache);
        try (var bus = MessagingClient.builder().fromEnvironment().connectTimeout(Duration.ofSeconds(4)).build();
                var permissions = PermissionsClient.builder().messaging(bus)
                        .server("lobby").groupDirectory(true).requestTimeout(Duration.ofSeconds(4)).build();
                var backup = PermissionsClient.builder().messaging(bus).server("lobby")
                        .offlinePolicy(OfflinePolicy.lastSnapshot(cache)).build()) {
            bus.addListener(new ConnectionListener() {
                @Override public void connectFailed(Throwable cause) { cause.printStackTrace(); }
            });
            bus.connected().get(15, TimeUnit.SECONDS);
            RiftNetwork network = NetworkClient.builder().messaging(bus).server("lobby").build();
            check(network.servers().join().size() == 2, "server directory");
            check(network.players("lobby").join().getFirst().uuid().equals(id), "player list");
            var self = network.player(id).join().orElseThrow();
            check(self.protocol() == 774 && network.player(self.connectionId()).join().orElseThrow().equals(self),
                    "player details");
            check(network.servers(null, 1, 1).join().getFirst().name().equals("lobby")
                    && network.players("lobby", 0, 1).join().equals(List.of(self)), "network paging");
            check(network.player(id).join().orElseThrow().listed(), "public listing");
            check(network.player("absent").join().isEmpty(), "missing player");
            permissions.playerJoined(id).join();
            check(permissions.groups().stream().anyMatch(g -> g.name().equals("builder") && g.weight() == 7),
                    "group table");
            check(permissions.check(id, "build.place") == Tristate.TRUE, "grant");
            check(permissions.check(id, "build.delete") == Tristate.FALSE, "denial");
            check(permissions.check(id, "extra") == Tristate.UNDEFINED, "undefined");
            check(permissions.check(id, "world.edit", ContextSet.of("world", "spawn")) == Tristate.TRUE,
                    "world context");
            check(permissions.check(id, "world.edit") == Tristate.UNDEFINED, "inactive context");
            check(permissions.meta(id).prefix().equals("[Build] "), "prefix");
            check(permissions.command(id, "check Builder build.place").join().accepted(), "player command");
            check(!permissions.command(id, "user Builder permission set owner").join().accepted(), "no escalation");
            var loads = new ArrayList<CompletableFuture<?>>();
            for (int i = 0; i < 35; i++) {
                loads.add(permissions.load(new UUID(0, i + 1)));
            }
            CompletableFuture.allOf(loads.toArray(CompletableFuture[]::new)).join();
            messages(bus, network);
            reports(bus, network);
            edits(bus, permissions, id);
            backup.playerJoined(id).join();
            var report = ContextSet.parse("region=Spawn tag=red tag=event server=lobby private=value").toBuilder()
                    .add("rift:zone", "North Shore").add("tag", "x".repeat(256));
            for (int i = 0; i < 251; i++) report.add("tag", Integer.toString(i));
            ContextSet active = report.build();
            var visibility = new CompletableFuture<RiftEvents.Player>();
            try (var subscription = RiftEvents.subscribe(bus, RiftEvents.PLAYERS, e -> {
                if (e instanceof RiftEvents.Player player && player.kind() == RiftEvents.Kind.VISIBILITY) {
                    visibility.complete(player);
                }
            }).join()) {
                check(permissions.reportContexts(id, active, java.util.Set.of("region", "tag", "rift:zone")).join(),
                        "256 reported context pairs");
                var change = visibility.get(5, TimeUnit.SECONDS);
                check(change.connectionId() == self.connectionId() && change.uuid().equals(id)
                        && change.previousVisibleTo().isEmpty() && change.visibleTo().orElseThrow().equals("staff.see"),
                        "player visibility event");
            }
            var hidden = network.player(id).join().orElseThrow();
            check(!hidden.listed() && hidden.visibleTo().orElseThrow().equals("staff.see"), "hidden player");
            check(permissions.command(id, "check Builder zone.enter").join().text().endsWith(" = true"),
                    "proxy did not apply the reported contexts");
            var rich = permissions.command(id, List.of("check", "Builder", "zone.named")).join();
            check(rich.accepted() && rich.text().endsWith(" = true") && rich.component().contains("green"),
                    "rich command with a spaced context value");
            long before = permissions.revision();
            System.out.println("READY");
            await(() -> permissions.revision() > before && permissions.compiled(id).isPresent()
                    && permissions.check(id, "build.place") == Tristate.FALSE, "permission refresh");
            var movement = new CompletableFuture<RiftEvents.Player>();
            var watch = RiftEvents.players(bus, e -> {
                if (e.kind() == RiftEvents.Kind.SWITCH) movement.complete(e);
            }).join();
            try {
                network.connectToGroup(id, "games").join();
                throw new AssertionError("an ordinary backend was accepted as a group");
            } catch (CompletionException refusal) {
                check(refusal.getCause() instanceof NetworkException failure
                        && failure.reason() == NetworkException.Reason.REFUSED, "invalid group");
            }
            check(network.connect(self.connectionId(), "games").join(), "move");
            System.out.println("MOVING");
            await(() -> network.player(id).join().orElseThrow().server().equals("games"), "routing");
            var event = movement.get(5, TimeUnit.SECONDS);
            check(event.kind() == RiftEvents.Kind.SWITCH && event.uuid().equals(id)
                    && event.server().equals("games") && event.previous().orElseThrow().equals("lobby")
                    && event.connectionId() == self.connectionId(), "player event");
            watch.close();
            await(() -> backup.revision() > before && backup.compiled(id).isPresent()
                    && backup.check(id, "build.place") == Tristate.FALSE, "cache refresh");
            System.out.println("STOP");
            await(() -> !permissions.isAvailable() && permissions.compiled(id).isEmpty(), "disconnect");
            check(permissions.check(id, "build.other") == Tristate.FALSE, "fail closed");
            check(backup.check(id, "java.example") == Tristate.TRUE, "keep last snapshot");
            offline(bus, id, cache);
            System.out.println("OFFLINE");
            await(() -> permissions.isAvailable() && permissions.check(id, "build.place") == Tristate.TRUE, "recovery");
            permissions.playerLeft(id);
            check(permissions.compiled(id).isEmpty(), "leave");
            System.out.println("RECOVERED");
            check(System.in.read() == '\n', "registry recovery confirmation");
        }
    }
}
