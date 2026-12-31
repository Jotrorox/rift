package io.github.jotrorox.rift.network.client;

import io.github.jotrorox.rift.network.NetworkPlayer;
import io.github.jotrorox.rift.network.ServerInfo;
import io.github.jotrorox.rift.network.ServerReport;
import io.github.jotrorox.rift.network.ServerState;
import io.github.jotrorox.rift.messaging.Json;
import java.util.ArrayList;
import java.util.List;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Optional;
import java.util.OptionalInt;
import java.util.UUID;
import java.util.function.Function;

/**
 * The JSON of {@code rift.network} replies. Unknown members are ignored, so the proxy can add
 * some; a missing or mistyped one is an {@link IllegalArgumentException}.
 */
public final class NetworkCodec {
    private NetworkCodec() {}

    /** A session ID is distinct from a player with a numeric user name. */
    public static Json.Num session(long connectionId) {
        if (connectionId < 1) throw new IllegalArgumentException("Expected a positive connection ID");
        return Json.Num.of(connectionId);
    }

    static Json.Obj object(Json json) {
        if (json instanceof Json.Obj object) {
            return object;
        }
        throw new IllegalArgumentException("expected an object");
    }

    public static <T> List<T> list(Json json, Function<Json, T> item) {
        if (!(json instanceof Json.Arr array)) {
            throw new IllegalArgumentException("expected an array");
        }
        List<T> out = new ArrayList<>(array.items().size());
        for (Json element : array.items()) {
            out.add(item.apply(element));
        }
        return List.copyOf(out);
    }

    private static String string(Json.Obj object, String name) {
        if (object.get(name) instanceof Json.Str text) {
            return text.value();
        }
        throw new IllegalArgumentException(name + " must be a string");
    }

    private static Optional<String> optionalString(Json.Obj object, String name) {
        Json value = object.get(name);
        if (value == null || value instanceof Json.Null) {
            return Optional.empty();
        }
        return Optional.of(string(object, name));
    }

    private static int count(Json.Obj object, String name) {
        if (object.get(name) instanceof Json.Num number) {
            try {
                int value = number.value().intValueExact();
                if (value >= 0) {
                    return value;
                }
            } catch (ArithmeticException e) {
                // Reported below.
            }
        }
        throw new IllegalArgumentException(name + " must be a non-negative integer");
    }

    static boolean bool(Json json) {
        if (json instanceof Json.Bool value) {
            return value.value();
        }
        throw new IllegalArgumentException("expected a boolean");
    }

    public static List<ServerInfo> servers(Json json) {
        return list(json, NetworkCodec::server);
    }

    private static Map<String, String> properties(Json.Obj data) {
        if (data.get("properties") == null || data.get("properties") instanceof Json.Null) return Map.of();
        Map<String, String> values = new LinkedHashMap<>();
        object(data.get("properties")).members().forEach((key, value) -> values.put(key, Json.text(value)));
        return Map.copyOf(values);
    }

    static ServerReport report(Json json) {
        Json.Obj data = object(json);
        return new ServerReport(string(data, "server"), optionalString(data, "state"), properties(data),
                bool(data.get("self_draining")), bool(data.get("draining")));
    }

    private static ServerInfo server(Json json) {
        Json.Obj object = object(json);
        int limit = count(object, "max_players");
        ServerState state = switch (string(object, "state")) {
            case "running" -> ServerState.RUNNING;
            case "draining" -> ServerState.DRAINING;
            case "offline" -> ServerState.OFFLINE;
            default -> ServerState.UNKNOWN;
        };
        return new ServerInfo(
                string(object, "name"),
                optionalString(object, "group"),
                state,
                optionalString(object, "service_state").filter(value -> !value.isEmpty()),
                properties(object),
                count(object, "players"),
                limit == 0 ? OptionalInt.empty() : OptionalInt.of(limit),
                bool(object.get("self_draining")), bool(object.get("operator_draining")));
    }

    public static List<NetworkPlayer> players(Json json) {
        return list(json, NetworkCodec::player);
    }

    public static Optional<NetworkPlayer> optionalPlayer(Json json) {
        return json == null || json instanceof Json.Null ? Optional.empty() : Optional.of(player(json));
    }

    private static NetworkPlayer player(Json json) {
        Json.Obj object = object(json);
        return new NetworkPlayer(
                uuid(string(object, "uuid")),
                string(object, "name"),
                string(object, "server"),
                optionalString(object, "peer"), count(object, "protocol"),
                bool(object.get("listed")), optionalString(object, "visible_to"),
                Json.number(object.get("connection_id")), optionalString(object, "locale"));
    }

    static String hex(UUID uuid) {
        return io.github.jotrorox.rift.permissions.Uuids.toHex(uuid);
    }

    static UUID uuid(String text) {
        return io.github.jotrorox.rift.permissions.Uuids.parse(text);
    }
}
