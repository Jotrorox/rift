package io.github.jotrorox.rift.network;

import java.util.Objects;
import java.util.Optional;
import java.util.UUID;
import java.util.function.Predicate;

/**
 * An online player.
 *
 * @param uuid the player's UUID
 * @param name the player's name
 * @param server the server they are on
 * @param peer the owning proxy, empty in standalone deployments
 * @param protocol the Minecraft Java protocol number
 * @param listed whether a public listing may show this player
 * @param visibleTo optional permission allowing a viewer to see this hidden player
 * @param connectionId the current session on the owning peer
 * @param locale the language reported by the game client, empty until client settings arrive
 */
public record NetworkPlayer(UUID uuid, String name, String server, Optional<String> peer, int protocol,
                            boolean listed, Optional<String> visibleTo, long connectionId, Optional<String> locale) {
    public NetworkPlayer {
        Objects.requireNonNull(uuid, "uuid");
        Objects.requireNonNull(name, "name");
        Objects.requireNonNull(server, "server");
        Objects.requireNonNull(peer, "peer");
        Objects.requireNonNull(visibleTo, "visibleTo");
        Objects.requireNonNull(locale, "locale");
        if (connectionId < 1) throw new IllegalArgumentException("Invalid connection ID");
    }

    public boolean hidden() { return !listed; }

    /** A player can see themselves. If the restriction is unavailable, hide them from other viewers. */
    public boolean isVisibleTo(UUID viewer, Predicate<String> hasPermission) {
        return listed || uuid.equals(viewer) || visibleTo.filter(hasPermission).isPresent();
    }
}
