package io.github.jotrorox.rift;

import io.github.jotrorox.rift.control.RiftEvents;
import io.github.jotrorox.rift.messaging.ConnectionListener;
import io.github.jotrorox.rift.messaging.ConsumerConfig;
import io.github.jotrorox.rift.messaging.MessagingClient;
import io.github.jotrorox.rift.network.RiftNetwork;
import io.github.jotrorox.rift.network.client.NetworkClient;
import io.github.jotrorox.rift.permissions.ContextSet;
import io.github.jotrorox.rift.permissions.Tristate;
import io.github.jotrorox.rift.permissions.client.PermissionsClient;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import java.util.function.BooleanSupplier;

/** Started by tests/permissions_backends.py using both the client and the shaded plugin jar. */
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
        var received = new CompletableFuture<byte[]>();
        var subscription = network.messages().subscribe("game.chat", msg -> received.complete(msg.payload())).join();
        try {
            network.messages().publish("game.chat", body).join();
            check(Arrays.equals(body, received.get(5, TimeUnit.SECONDS)), "publish");
        } finally {
            subscription.close();
        }
        var record = bus.streamPublish("jobs", "game.jobs.batch", body).join();
        var consumer = bus.consumer("jobs", "worker", ConsumerConfig.of("game.jobs.>")).join();
        var delivery = consumer.fetch(64).join().getFirst();
        check(record.sequence() == delivery.sequence() && Arrays.equals(delivery.message().payload(), body), "fetch");
        consumer.ack(delivery).join();
        check(consumer.fetch(1).join().isEmpty(), "ack");
        consumer.delete().join();
    }

    public static void main(String[] args) throws Exception {
        UUID id = UUID.fromString(args[0]);
        try (var bus = MessagingClient.builder().fromEnvironment().connectTimeout(Duration.ofSeconds(4)).build();
                var permissions = PermissionsClient.builder().messaging(bus)
                        .server("lobby").groupDirectory(true).requestTimeout(Duration.ofSeconds(4)).build()) {
            bus.addListener(new ConnectionListener() {
                @Override public void connectFailed(Throwable cause) { cause.printStackTrace(); }
            });
            bus.connected().get(15, TimeUnit.SECONDS);
            RiftNetwork network = NetworkClient.builder().messaging(bus).server("lobby").build();
            check(network.servers().join().size() == 2, "server directory");
            check(network.players("lobby").join().getFirst().uuid().equals(id), "player list");
            check(network.player(id).join().orElseThrow().protocol() == 774, "player details");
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
            ContextSet active = ContextSet.parse("region=Spawn tag=red tag=event server=lobby private=value");
            check(permissions.reportContexts(id, active, java.util.Set.of("region", "tag")).join(), "contexts");
            var hidden = network.player(id).join().orElseThrow();
            check(!hidden.listed() && hidden.visibleTo().orElseThrow().equals("staff.see"), "hidden player");
            check(permissions.command(id, "check Builder zone.enter").join().text().endsWith(" = true"),
                    "proxy did not apply the reported contexts");
            long before = permissions.revision();
            System.out.println("READY");
            await(() -> permissions.revision() > before && permissions.compiled(id).isPresent()
                    && permissions.check(id, "build.place") == Tristate.FALSE, "permission refresh");
            var movement = new CompletableFuture<RiftEvents.Player>();
            var watch = RiftEvents.players(bus, movement::complete).join();
            check(network.connect(id, "games").join(), "move");
            System.out.println("MOVING");
            await(() -> network.player(id).join().orElseThrow().server().equals("games"), "routing");
            var event = movement.get(5, TimeUnit.SECONDS);
            check(event.kind() == RiftEvents.Kind.SWITCH && event.uuid().equals(id)
                    && event.server().equals("games"), "player event");
            watch.close();
            System.out.println("STOP");
            await(() -> !permissions.isAvailable() && permissions.compiled(id).isEmpty(), "disconnect");
            check(permissions.check(id, "build.other") == Tristate.FALSE, "fail closed");
            System.out.println("OFFLINE");
            await(() -> permissions.isAvailable() && permissions.check(id, "build.place") == Tristate.TRUE, "recovery");
            permissions.playerLeft(id);
            check(permissions.compiled(id).isEmpty(), "leave");
            System.out.println("RECOVERED");
        }
    }
}
