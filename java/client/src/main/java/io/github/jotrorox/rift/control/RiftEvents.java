package io.github.jotrorox.rift.control;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.messaging.Message;
import io.github.jotrorox.rift.messaging.MessagingClient;
import io.github.jotrorox.rift.messaging.Subscription;
import io.github.jotrorox.rift.permissions.PermissionChangeEvent;
import io.github.jotrorox.rift.permissions.Uuids;
import io.github.jotrorox.rift.permissions.client.Codec;
import java.math.BigInteger;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.function.Consumer;
import java.util.function.Function;

/**
 * Live proxy notifications. Grant subscribe access to each desired subject. A reconnect
 * restores the subscription, but callers should query the directory for missed events.
 */
public final class RiftEvents {
    public static final String ALL = "rift.events.>";
    public static final String PLAYERS = "rift.events.players";
    public static final String CONTROL = "rift.events.control";
    public static final String LIFECYCLE = "rift.events.lifecycle";
    public static final String RELOAD = "rift.events.reload";
    public static final String SERVERS = "rift.events.servers";
    public static final String INSTANCES = "rift.events.instances";
    public static final String PLUGINS = "rift.events.plugins";
    public static final String PERMISSIONS = "rift.events.permissions";
    public static final String CLUSTER = "rift.events.cluster";

    public sealed interface Event permits Player, Control, Lifecycle, Reload, Server, Instance, Plugin,
            Permissions, Cluster {}

    public enum Kind { JOIN, SWITCH, LEAVE, VISIBILITY }

    /** A player's session may switch backends or change visibility without reconnecting. */
    public record Player(Kind kind, long connectionId, UUID uuid, String name, String server, Optional<String> previous,
                         Optional<String> visibleTo, Optional<String> previousVisibleTo) implements Event {
        public Player {
            if (connectionId < 1) throw new IllegalArgumentException("Invalid connection ID");
        }
        public boolean hidden() { return visibleTo.isPresent(); }
    }

    public record Control(String command, boolean ok) implements Event {}
    public record Lifecycle(String state) implements Event {
        public boolean isReady() { return state.equals("ready"); }
        public boolean isDraining() { return state.equals("draining"); }
    }
    public record Reload(long revision) implements Event {}
    public record Permissions(PermissionChangeEvent change) implements Event {}
    public record Server(String server, Optional<String> state, Map<String, String> properties,
                         boolean draining) implements Event {
        public Server {
            properties = Map.copyOf(properties);
        }
    }

    public record Move(String from, String to, long copied) {}
    public record Instance(String event, String name, Optional<String> group, String node,
                           Optional<String> storage, String address, int port, Optional<Move> move) implements Event {}
    public record Plugin(String event, String plugin, String version, long restarts,
                         Optional<String> actor, Optional<String> error) implements Event {}

    public sealed interface Cluster extends Event permits Leader, Membership, Peer {}
    public record Leader(BigInteger term, Optional<String> leader, String peer) implements Cluster {}
    public record Membership(List<String> voters, List<String> learners) implements Cluster {
        public Membership {
            voters = List.copyOf(voters);
            learners = List.copyOf(learners);
        }
    }
    public record Peer(String event, String name, Optional<BigInteger> incarnation) implements Cluster {}

    private RiftEvents() {}

    /** Receive matching events in one subscription. Unknown subjects and malformed messages are skipped. */
    public static CompletableFuture<Subscription> subscribe(MessagingClient bus, String pattern, Consumer<Event> listener) {
        Objects.requireNonNull(listener, "listener");
        if (!pattern.startsWith("rift.events.")) throw new IllegalArgumentException("Expected a Rift event subject");
        return bus.subscribe(pattern, null, message -> parse(message).ifPresent(listener));
    }

    /** Decode one bus message, including messages received through wildcard subscriptions. */
    public static Optional<Event> parse(Message message) {
        if (!message.subject().startsWith("rift.events.")) return Optional.empty();
        try {
            Json.Obj object = Json.object(Json.parse(message.text()));
            return Optional.ofNullable(switch (message.subject()) {
                case PLAYERS -> player(object);
                case CONTROL -> control(object);
                case LIFECYCLE -> lifecycle(object);
                case RELOAD -> reload(object);
                case SERVERS -> server(object);
                case INSTANCES -> instance(object);
                case PLUGINS -> plugin(object);
                case PERMISSIONS -> new Permissions(Codec.readChangeEvent(object));
                case CLUSTER -> cluster(object);
                default -> null;
            });
        } catch (IllegalArgumentException | ArithmeticException error) {
            return Optional.empty();
        }
    }

    private static <T> CompletableFuture<Subscription> listen(MessagingClient bus, String subject,
            Function<Json.Obj, T> decode, Consumer<T> listener) {
        Objects.requireNonNull(listener, "listener");
        return bus.subscribe(subject, null, message ->
                listener.accept(decode.apply(Json.object(Json.parse(message.text())))));
    }

    public static CompletableFuture<Subscription> players(MessagingClient bus, Consumer<Player> listener) {
        return listen(bus, PLAYERS, RiftEvents::player, listener);
    }

    public static CompletableFuture<Subscription> control(MessagingClient bus, Consumer<Control> listener) {
        return listen(bus, CONTROL, RiftEvents::control, listener);
    }

    public static CompletableFuture<Subscription> lifecycle(MessagingClient bus, Consumer<Lifecycle> listener) {
        return listen(bus, LIFECYCLE, RiftEvents::lifecycle, listener);
    }

    public static CompletableFuture<Subscription> reload(MessagingClient bus, Consumer<Reload> listener) {
        return listen(bus, RELOAD, RiftEvents::reload, listener);
    }

    public static CompletableFuture<Subscription> servers(MessagingClient bus, Consumer<Server> listener) {
        return listen(bus, SERVERS, RiftEvents::server, listener);
    }

    public static CompletableFuture<Subscription> instances(MessagingClient bus, Consumer<Instance> listener) {
        return listen(bus, INSTANCES, RiftEvents::instance, listener);
    }

    public static CompletableFuture<Subscription> plugins(MessagingClient bus, Consumer<Plugin> listener) {
        return listen(bus, PLUGINS, RiftEvents::plugin, listener);
    }

    public static CompletableFuture<Subscription> permissions(MessagingClient bus, Consumer<PermissionChangeEvent> listener) {
        return listen(bus, PERMISSIONS, Codec::readChangeEvent, listener);
    }

    public static CompletableFuture<Subscription> cluster(MessagingClient bus, Consumer<Cluster> listener) {
        return listen(bus, CLUSTER, RiftEvents::cluster, listener);
    }

    private static Lifecycle lifecycle(Json.Obj e) { return new Lifecycle(text(e, "state")); }
    private static Reload reload(Json.Obj e) { return new Reload(Json.number(e.get("revision"))); }
    private static Control control(Json.Obj e) { return new Control(text(e, "command"), Json.bool(e.get("ok"))); }

    static Player player(Json.Obj e) {
        Kind kind = switch (text(e, "event")) {
            case "join" -> Kind.JOIN;
            case "switch" -> Kind.SWITCH;
            case "leave" -> Kind.LEAVE;
            case "visibility" -> Kind.VISIBILITY;
            default -> throw new IllegalArgumentException("Unknown player event");
        };
        return new Player(kind, Json.number(e.get("connection_id")), Uuids.parse(text(e, "uuid")),
                text(e, "name"), text(e, "server"), optional(e, "previous"),
                optional(e, "visible_to"), optional(e, "previous_visible_to"));
    }

    static Server server(Json.Obj e) {
        Map<String, String> properties = new LinkedHashMap<>();
        Json.object(e.get("properties")).members().forEach((key, value) -> properties.put(key, Json.text(value)));
        return new Server(text(e, "server"), optional(e, "state"), properties, Json.bool(e.get("draining")));
    }

    static Instance instance(Json.Obj e) {
        String kind = text(e, "event");
        Optional<Move> move = kind.equals("moved")
                ? Optional.of(new Move(text(e, "from"), text(e, "to"), Json.number(e.get("copied"))))
                : Optional.empty();
        return new Instance(kind, text(e, "name"), optional(e, "group"), text(e, "node"), optional(e, "storage"),
                text(e, "address"), Math.toIntExact(Json.number(e.get("port"))), move);
    }

    static Plugin plugin(Json.Obj e) {
        return new Plugin(text(e, "event"), text(e, "plugin"), text(e, "version"),
                Json.number(e.get("restarts")), optional(e, "actor"), optional(e, "error"));
    }

    static Cluster cluster(Json.Obj e) {
        String kind = text(e, "event");
        return switch (kind) {
            case "leader" -> new Leader(unsigned(e, "term"), optional(e, "leader").filter(s -> !s.isEmpty()),
                    text(e, "peer"));
            case "membership" -> new Membership(names(e, "voters"), names(e, "learners"));
            case "peer_added", "peer_joined", "peer_expired" ->
                    new Peer(kind, text(e, "name"), Optional.of(unsigned(e, "incarnation")));
            case "peer_removed" -> new Peer(kind, text(e, "name"), Optional.empty());
            default -> throw new IllegalArgumentException("Unknown cluster event");
        };
    }

    private static String text(Json.Obj e, String field) {
        return Json.text(e.get(field));
    }

    private static Optional<String> optional(Json.Obj e, String field) {
        Json value = e.get(field);
        return value == null || value instanceof Json.Null ? Optional.empty() : Optional.of(Json.text(value));
    }

    private static List<String> names(Json.Obj e, String field) {
        if (e.get(field) instanceof Json.Arr array) {
            return array.items().stream().map(Json::text).toList();
        }
        throw new IllegalArgumentException("Expected a list of names in " + field);
    }

    private static BigInteger unsigned(Json.Obj e, String field) {
        if (e.get(field) instanceof Json.Num n) {
            try {
                BigInteger value = n.value().toBigIntegerExact();
                if (value.signum() >= 0 && value.bitLength() <= 64) return value;
            } catch (ArithmeticException ignored) {
                // Fractional value.
            }
        }
        throw new IllegalArgumentException("Expected an unsigned 64-bit number in " + field);
    }
}
