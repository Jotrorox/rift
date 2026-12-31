package io.github.jotrorox.rift.control;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.network.client.NetworkCodec;
import java.util.List;
import java.util.OptionalLong;

/** A permanent membership identity. Retired entries remain visible after their addresses are reused. */
public record ClusterMember(String name, String address, long id, int slot, String role, boolean initialVoter,
                            boolean voter, boolean witness, OptionalLong matched, OptionalLong lag) {
    static List<ClusterMember> list(Json.Obj ledger) {
        return NetworkCodec.list(ledger.get("members"), item -> {
            Json.Obj entry = Json.object(item);
            return new ClusterMember(Json.text(entry.get("name")), Json.text(entry.get("address")),
                    Json.number(entry.get("id")), ProxyStatus.count(entry, "slot"), Json.text(entry.get("role")),
                    Json.bool(entry.get("initial_voter")), Json.bool(entry.get("voter")), Json.bool(entry.get("witness")),
                    number(entry.get("matched")), number(entry.get("lag")));
        });
    }

    private static OptionalLong number(Json value) {
        return value == null ? OptionalLong.empty() : OptionalLong.of(Json.number(value));
    }
}
