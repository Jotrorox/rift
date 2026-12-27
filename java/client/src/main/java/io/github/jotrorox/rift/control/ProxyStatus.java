package io.github.jotrorox.rift.control;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.network.NetworkPlayer;
import io.github.jotrorox.rift.network.ServerInfo;
import io.github.jotrorox.rift.network.client.NetworkCodec;
import java.util.List;
import java.util.Optional;
import java.util.OptionalInt;

/** A page of the proxy's status. Counts include entries beyond the returned page. */
public record ProxyStatus(int players, int backends, boolean maintenance, boolean draining, long generation,
                          List<ServerInfo> backendStates, List<NetworkPlayer> connections,
                          boolean connectionsTruncated, OptionalInt nextOffset, OptionalInt nextBackendOffset,
                          Json.Obj raw) {
    public ProxyStatus {
        backendStates = List.copyOf(backendStates);
        connections = List.copyOf(connections);
    }

    /** Find a player on this page, ignoring ASCII name case. */
    public Optional<NetworkPlayer> player(String name) {
        return connections.stream().filter(p -> p.name().equalsIgnoreCase(name)).findFirst();
    }

    public Optional<ServerInfo> backend(String name) {
        return backendStates.stream().filter(b -> b.name().equalsIgnoreCase(name)).findFirst();
    }

    public List<NetworkPlayer> playersOn(String name) {
        return connections.stream().filter(p -> p.server().equalsIgnoreCase(name)).toList();
    }

    static ProxyStatus read(Json data) {
        Json.Obj status = Json.object(data);
        return new ProxyStatus(count(status, "players"), count(status, "backends"),
                Json.bool(status.get("maintenance")), Json.bool(status.get("draining")),
                Json.number(status.get("generation")), NetworkCodec.servers(status.get("backend_states")),
                NetworkCodec.players(status.get("connections")), Json.bool(status.get("connections_truncated")),
                offset(status, "next_offset"), offset(status, "next_backend_offset"), status);
    }

    private static OptionalInt offset(Json.Obj value, String key) {
        Json item = value.get(key);
        return item == null || item instanceof Json.Null ? OptionalInt.empty() : OptionalInt.of(count(value, key));
    }

    static int count(Json.Obj value, String key) {
        long count = Json.number(value.get(key));
        if (count < 0 || count > Integer.MAX_VALUE) {
            throw new IllegalArgumentException("Invalid count for " + key);
        }
        return (int) count;
    }
}
