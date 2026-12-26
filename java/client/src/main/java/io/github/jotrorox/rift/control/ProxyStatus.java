package io.github.jotrorox.rift.control;

import io.github.jotrorox.rift.messaging.Json;

/** Status of the receiving proxy. The player total includes connected peers. */
public record ProxyStatus(int players, int backends, boolean maintenance, boolean draining, long generation) {
    static ProxyStatus read(Json data) {
        Json.Obj status = Json.object(data);
        return new ProxyStatus(count(status, "players"), count(status, "backends"),
                Json.bool(status.get("maintenance")), Json.bool(status.get("draining")),
                Json.number(status.get("generation")));
    }

    static int count(Json.Obj value, String key) {
        long count = Json.number(value.get(key));
        if (count < 0 || count > Integer.MAX_VALUE) {
            throw new IllegalArgumentException("Invalid count for " + key);
        }
        return (int) count;
    }
}
