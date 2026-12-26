package io.github.jotrorox.rift.control;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.messaging.MessagingClient;
import io.github.jotrorox.rift.messaging.Subscription;
import io.github.jotrorox.rift.permissions.Uuids;
import java.util.Objects;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.function.Consumer;

/** Live player events. Query the directory after a reconnect to resynchronize. */
public final class RiftEvents {
    public static final String PLAYERS = "rift.events.players";

    public enum Kind { JOIN, SWITCH, LEAVE }

    public record Player(Kind kind, UUID uuid, String name, String server) {}

    private RiftEvents() {}

    public static CompletableFuture<Subscription> players(MessagingClient bus, Consumer<Player> listener) {
        Objects.requireNonNull(listener);
        return bus.subscribe(PLAYERS, null, message -> listener.accept(player(message.text())));
    }

    static Player player(String payload) {
        Json.Obj event = Json.object(Json.parse(payload));
        Kind kind = switch (Json.text(event.get("event"))) {
            case "join" -> Kind.JOIN;
            case "switch" -> Kind.SWITCH;
            case "leave" -> Kind.LEAVE;
            default -> throw new IllegalArgumentException("Unknown player event");
        };
        return new Player(kind, Uuids.parse(Json.text(event.get("uuid"))),
                Json.text(event.get("name")), Json.text(event.get("server")));
    }
}
