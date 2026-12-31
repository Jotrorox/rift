package io.github.jotrorox.rift.network;

import java.util.Map;
import java.util.Objects;
import java.util.Optional;

/**
 * The accepted backend report. An operator or another source can keep a server draining
 * after the backend withdraws its own request.
 */
public record ServerReport(String server, Optional<String> state, Map<String, String> properties,
                           boolean selfDraining, boolean draining) {
    public ServerReport {
        Objects.requireNonNull(server);
        Objects.requireNonNull(state);
        properties = Map.copyOf(properties);
    }
}
