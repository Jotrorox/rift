package io.github.jotrorox.rift.control;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.messaging.MessagingClient;
import io.github.jotrorox.rift.network.NetworkPlayer;
import io.github.jotrorox.rift.network.client.NetworkCodec;
import io.github.jotrorox.rift.permissions.Uuids;
import java.time.Duration;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;

/**
 * Privileged player operations on rift.players.*. For online actions, use a string
 * for a name or UUID, or a long to identify a specific session even when a player
 * has a numeric name. Plain strings and JSON text components use distinct subjects.
 * The caller owns the bus. The client never retries a mutation automatically.
 */
public final class RiftPlayers {
    private final MessagingClient bus;
    private final Duration timeout;

    public RiftPlayers(MessagingClient bus) { this(bus, Duration.ofSeconds(5)); }

    private RiftPlayers(MessagingClient bus, Duration timeout) {
        this.bus = Objects.requireNonNull(bus);
        if (timeout.toMillis() < 1 || timeout.toMillis() > 120_000) {
            throw new IllegalArgumentException("Expected a timeout between 1 ms and 120 s");
        }
        this.timeout = timeout;
    }

    public RiftPlayers withTimeout(Duration value) { return new RiftPlayers(bus, value); }

    /** The most recent recorded details, which may belong to a player who is offline. */
    public record History(UUID uuid, String name, long firstSeen, long lastSeen, boolean online,
                          Optional<String> lastIp, Optional<String> lastServer, Optional<String> language) {
        static History read(Json data) {
            Json.Obj row = Json.object(data);
            return new History(Uuids.parse(Json.text(row.get("uuid"))), Json.text(row.get("name")),
                    Json.number(row.get("first_seen")), Json.number(row.get("last_seen")),
                    Json.bool(row.get("online")), optional(row.get("last_ip")), optional(row.get("last_server")),
                    optional(row.get("language")));
        }

        private static Optional<String> optional(Json value) {
            if (value == null || value instanceof Json.Null) return Optional.empty();
            return Optional.of(Json.text(value)).filter(s -> !s.isEmpty());
        }
    }

    /** Display times in game ticks. Passing null for timings uses the proxy defaults. */
    public record Timing(int fadeIn, int stay, int fadeOut) {
        public Timing {
            if (fadeIn < 0 || stay < 0 || fadeOut < 0 || fadeIn > 1200 || stay > 1200 || fadeOut > 1200) {
                throw new IllegalArgumentException("Expected 0 to 1200 ticks per title interval");
            }
        }
    }

    public CompletableFuture<List<NetworkPlayer>> list() { return list(null); }
    public CompletableFuture<List<NetworkPlayer>> list(String serverOrGroup) {
        return request("list", scope(serverOrGroup)).thenApply(NetworkCodec::players);
    }

    /** A slice of the online roster. Pass an empty prefix and null scope for all players. */
    public CompletableFuture<List<NetworkPlayer>> list(String prefix, String serverOrGroup, int offset, int limit) {
        return request("list", page(prefix, serverOrGroup, offset, limit)).thenApply(NetworkCodec::players);
    }

    public CompletableFuture<Optional<NetworkPlayer>> get(String target) {
        return request("get", Map.of("target", target(target))).thenApply(NetworkCodec::optionalPlayer);
    }

    public CompletableFuture<Optional<NetworkPlayer>> get(UUID uuid) { return get(uuid.toString()); }
    public CompletableFuture<Optional<NetworkPlayer>> get(long connectionId) {
        return request("get", Map.of("connection_id", NetworkCodec.session(connectionId)))
                .thenApply(NetworkCodec::optionalPlayer);
    }

    public CompletableFuture<List<String>> names() { return names(""); }
    public CompletableFuture<List<String>> names(String prefix) {
        return request("names", Map.of("prefix", new Json.Str(prefix)))
                .thenApply(data -> NetworkCodec.list(data, Json::text));
    }

    /** A slice of the matching names in sorted order. */
    public CompletableFuture<List<String>> names(String prefix, String serverOrGroup, int offset, int limit) {
        return request("names", page(prefix, serverOrGroup, offset, limit))
                .thenApply(data -> NetworkCodec.list(data, Json::text));
    }

    private static Map<String, Json> page(String prefix, String server, int offset, int limit) {
        var fields = new LinkedHashMap<>(RiftControl.page(offset, limit));
        fields.put("prefix", new Json.Str(prefix));
        fields.putAll(scope(server));
        return fields;
    }

    public CompletableFuture<Optional<History>> lookup(String nameOrUuid) {
        return request("lookup", Map.of("target", target(nameOrUuid)))
                .thenApply(reply -> reply instanceof Json.Null ? Optional.empty() : Optional.of(History.read(reply)));
    }

    public CompletableFuture<List<History>> search(String prefix, int limit) {
        if (limit < 1 || limit > 100) throw new IllegalArgumentException("Expected a limit between 1 and 100");
        return request("search", Map.of("prefix", new Json.Str(prefix), "limit", Json.Num.of(limit)))
                .thenApply(reply -> NetworkCodec.list(reply, History::read));
    }

    /** Set the stored language override, or clear it by passing null. */
    public CompletableFuture<Boolean> setLanguage(String nameOrUuid, String language) {
        Json tag = language == null ? Json.Null.INSTANCE : new Json.Str(language);
        return request("set_language", Map.of("target", target(nameOrUuid), "language", tag)).thenApply(Json::bool);
    }

    public CompletableFuture<Boolean> message(String target, String text) {
        return send("message", target(target), "text", new Json.Str(text));
    }

    public CompletableFuture<Boolean> message(long connectionId, String text) {
        return send("message", NetworkCodec.session(connectionId), "text", new Json.Str(text));
    }

    public CompletableFuture<Boolean> messageJson(String target, Json component) {
        return send("message-json", target(target), "text", component);
    }

    public CompletableFuture<Boolean> messageJson(long connectionId, Json component) {
        return send("message-json", NetworkCodec.session(connectionId), "text", component);
    }

    public CompletableFuture<Boolean> actionBar(String target, String text) {
        return send("action-bar", target(target), "text", new Json.Str(text));
    }

    public CompletableFuture<Boolean> actionBar(long connectionId, String text) {
        return send("action-bar", NetworkCodec.session(connectionId), "text", new Json.Str(text));
    }

    public CompletableFuture<Boolean> actionBarJson(String target, Json component) {
        return send("action-bar-json", target(target), "text", component);
    }

    public CompletableFuture<Boolean> actionBarJson(long connectionId, Json component) {
        return send("action-bar-json", NetworkCodec.session(connectionId), "text", component);
    }

    public CompletableFuture<Boolean> kick(String target, String reason) {
        return send("kick", target(target), "reason", new Json.Str(reason));
    }

    public CompletableFuture<Boolean> kick(long connectionId, String reason) {
        return send("kick", NetworkCodec.session(connectionId), "reason", new Json.Str(reason));
    }

    public CompletableFuture<Boolean> kickJson(String target, Json reason) {
        return send("kick-json", target(target), "reason", reason);
    }

    public CompletableFuture<Boolean> kickJson(long connectionId, Json reason) {
        return send("kick-json", NetworkCodec.session(connectionId), "reason", reason);
    }

    public CompletableFuture<Boolean> transfer(String target, String server) {
        return send("transfer", target(target), "server", target(server));
    }

    public CompletableFuture<Boolean> transfer(long connectionId, String server) {
        return send("transfer", NetworkCodec.session(connectionId), "server", target(server));
    }

    public CompletableFuture<Boolean> title(String target, String title, String subtitle, Timing timing) {
        return plainTitle(target(target), title, subtitle, timing);
    }

    public CompletableFuture<Boolean> title(long connectionId, String title, String subtitle, Timing timing) {
        return plainTitle(NetworkCodec.session(connectionId), title, subtitle, timing);
    }

    private CompletableFuture<Boolean> plainTitle(Json target, String title, String subtitle, Timing timing) {
        return request("title", titleFields(target, title == null ? null : new Json.Str(title),
                subtitle == null ? null : new Json.Str(subtitle), timing)).thenApply(Json::bool);
    }

    public CompletableFuture<Boolean> titleJson(String target, Json title, Json subtitle, Timing timing) {
        return request("title-json", titleFields(target(target), title, subtitle, timing)).thenApply(Json::bool);
    }

    public CompletableFuture<Boolean> titleJson(long connectionId, Json title, Json subtitle, Timing timing) {
        return request("title-json", titleFields(NetworkCodec.session(connectionId), title, subtitle, timing))
                .thenApply(Json::bool);
    }

    public CompletableFuture<Integer> broadcast(String text) { return broadcast(text, null); }
    public CompletableFuture<Integer> broadcast(String text, String serverOrGroup) {
        return broadcast("broadcast", new Json.Str(text), serverOrGroup);
    }

    public CompletableFuture<Integer> broadcastJson(Json component) { return broadcastJson(component, null); }
    public CompletableFuture<Integer> broadcastJson(Json component, String serverOrGroup) {
        return broadcast("broadcast-json", component, serverOrGroup);
    }

    private CompletableFuture<Integer> broadcast(String verb, Json value, String scope) {
        var fields = new LinkedHashMap<>(scope(scope));
        fields.put("text", Objects.requireNonNull(value));
        return request(verb, fields).thenApply(result -> Math.toIntExact(Json.number(result)));
    }

    static Map<String, Json> titleFields(Json target, Json title, Json subtitle, Timing timing) {
        Map<String, Json> fields = new LinkedHashMap<>();
        fields.put(targetKey(target), target);
        if (title != null && !(title instanceof Json.Null)) fields.put("title", title);
        if (subtitle != null && !(subtitle instanceof Json.Null)) fields.put("subtitle", subtitle);
        if (fields.size() == 1) throw new IllegalArgumentException("Supply a title, subtitle or both");
        if (timing != null) {
            fields.put("fade_in", Json.Num.of(timing.fadeIn()));
            fields.put("stay", Json.Num.of(timing.stay()));
            fields.put("fade_out", Json.Num.of(timing.fadeOut()));
        }
        return fields;
    }

    private static Map<String, Json> scope(String server) {
        return server == null ? Map.of() : Map.of("server", target(server));
    }

    private static Json.Str target(String value) {
        if (value.isBlank()) throw new IllegalArgumentException("Expected a non-empty target");
        return new Json.Str(value);
    }

    private static String targetKey(Json target) {
        return target instanceof Json.Num ? "connection_id" : "target";
    }

    private CompletableFuture<Boolean> send(String verb, Json target, String key, Json value) {
        return request(verb, Map.of(targetKey(target), target, key, value)).thenApply(Json::bool);
    }

    private CompletableFuture<Json> request(String verb, Map<String, Json> fields) {
        return RiftControl.send(bus, timeout, "rift.players." + verb, verb, fields,
                verb.endsWith("-json") ? 1_048_576 : 16_384);
    }
}
