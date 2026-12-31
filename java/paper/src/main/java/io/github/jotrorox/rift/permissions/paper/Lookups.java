package io.github.jotrorox.rift.permissions.paper;

import io.github.jotrorox.rift.permissions.CommandReply;
import io.github.jotrorox.rift.permissions.CompiledGroup;
import io.github.jotrorox.rift.permissions.ContextSet;
import io.github.jotrorox.rift.permissions.client.PermissionsClient;
import java.time.Duration;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.logging.Level;
import java.util.logging.Logger;
import org.bukkit.Bukkit;
import org.bukkit.OfflinePlayer;
import org.bukkit.entity.Player;

/**
 * Blocking reads and writes for the synchronous integrations (Vault, PlaceholderAPI): contexts for
 * a player and an optional world, snapshots of offline players fetched on demand, and writes that
 * wait for the proxy with the configured timeout.
 */
final class Lookups {
    private final PermissionsClient client;
    private final PaperPlatform platform;
    private final String server;
    private final Duration timeout;
    private final Logger logger;
    private final PaperConfig.Vault vault;

    Lookups(PermissionsClient client, PaperPlatform platform, String server, Duration timeout,
            Logger logger, PaperConfig.Vault vault) {
        this.client = client;
        this.platform = platform;
        this.server = server;
        this.timeout = timeout;
        this.logger = logger;
        this.vault = vault;
    }

    PermissionsClient client() {
        return client;
    }

    /** The player's live contexts when online in {@code world} (or any world for null). */
    ContextSet contexts(OfflinePlayer player, String world) {
        Player online = player.getPlayer();
        if (online != null && (world == null || online.getWorld().getName().equalsIgnoreCase(world))) {
            return platform.contexts(online);
        }
        return contexts(world);
    }

    /**
     * {@code server} and this backend's {@code group}, plus {@code world} when given: the contexts of
     * an offline read, as a player here would have them.
     */
    ContextSet contexts(String world) {
        ContextSet.Builder contexts = ContextSet.builder().add(ContextSet.SERVER, server);
        client.group().ifPresent(group -> contexts.add(ContextSet.GROUP, group));
        if (world != null) {
            contexts.add(ContextSet.WORLD, world);
        }
        return contexts.build();
    }

    /** Make sure the replica holds the player, fetching an offline player's snapshot. */
    boolean load(UUID uuid) {
        return client.compiled(uuid).isPresent() || await(client.load(uuid), "load " + uuid) != null;
    }

    Optional<CompiledGroup> group(String name) {
        Optional<CompiledGroup> group = await(client.fetchGroup(name), "fetch group " + name);
        return group == null ? Optional.empty() : group;
    }

    int decorationPriority() {
        return vault.decorationPriority();
    }

    // The proxy accepts one command, using double quotes with backslash escaping.
    // Always quote every argument, including group names, world names and meta text.
    static String line(String server, String world, String... words) {
        StringBuilder out = new StringBuilder();
        for (String word : words) {
            argument(out, word);
        }
        if (world != null) {
            argument(out, "server=" + server);
            argument(out, "world=" + world);
        }
        return out.toString();
    }

    private static void argument(StringBuilder out, String word) {
        if (!out.isEmpty()) {
            out.append(' ');
        }
        out.append('"').append(word.replace("\\", "\\\\").replace("\"", "\\\"")).append('"');
    }

    boolean apply(String world, String... words) {
        if (!vault.writes()) {
            return false;
        }
        CommandReply reply = await(client.command(null, line(server, world, words)), "apply Vault change");
        if (reply == null) {
            return false;
        }
        if (!reply.accepted()) {
            logger.warning("Rift refused a Vault change. " + reply.text());
        }
        return reply.accepted();
    }

    @SuppressWarnings("deprecation")
    static OfflinePlayer player(String name) {
        Player online = Bukkit.getPlayerExact(name);
        return online != null ? online : Bukkit.getOfflinePlayer(name);
    }

    private <T> T await(Future<T> future, String what) {
        try {
            return future.get(timeout.toMillis() + 1000, TimeUnit.MILLISECONDS);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return null;
        } catch (ExecutionException | TimeoutException e) {
            Throwable cause = e instanceof ExecutionException && e.getCause() != null ? e.getCause() : e;
            logger.log(Level.WARNING, "Rift permissions: cannot " + what + ": " + cause.getMessage());
            return null;
        }
    }
}
