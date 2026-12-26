package io.github.jotrorox.rift.permissions.paper;

import io.github.jotrorox.rift.permissions.client.PermissionsClient;
import java.time.Duration;
import java.util.Map;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.Consumer;
import java.util.logging.Level;
import java.util.logging.Logger;
import org.bukkit.entity.Player;
import org.bukkit.event.EventHandler;
import org.bukkit.event.EventPriority;
import org.bukkit.event.Listener;
import org.bukkit.event.player.AsyncPlayerPreLoginEvent;
import org.bukkit.event.player.PlayerChangedWorldEvent;
import org.bukkit.event.player.PlayerGameModeChangeEvent;
import org.bukkit.event.player.PlayerJoinEvent;
import org.bukkit.event.player.PlayerQuitEvent;
import org.bukkit.permissions.PermissibleBase;
import org.bukkit.plugin.Plugin;

/**
 * The player lifecycle: wait for the snapshot during pre-login, install the permissible at join,
 * track who is online, and recompute contexts when the world or game mode changes.
 */
final class PlayerListener implements Listener {
    private final Plugin plugin;
    private final PermissionsClient client;
    private final PaperPlatform platform;
    private final Duration joinTimeout;
    private final Set<String> reportKeys;
    private final Logger logger;
    private final Map<UUID, Injected> injected = new ConcurrentHashMap<>();
    private volatile Consumer<Player> refreshed = player -> {};

    private record Injected(RiftPermissible permissible, PermissibleBase previous) {}

    PlayerListener(Plugin plugin, PermissionsClient client, PaperPlatform platform, Duration joinTimeout,
                   Set<String> reportKeys) {
        this.plugin = plugin;
        this.client = client;
        this.platform = platform;
        this.joinTimeout = joinTimeout;
        this.reportKeys = reportKeys;
        this.logger = plugin.getLogger();
    }

    /** Wait (off the main thread) for the snapshot; on timeout the offline policy answers meanwhile. */
    @EventHandler(priority = EventPriority.LOW)
    public void onPreLogin(AsyncPlayerPreLoginEvent event) {
        if (event.getLoginResult() != AsyncPlayerPreLoginEvent.Result.ALLOWED) {
            return;
        }
        try {
            client.load(event.getUniqueId()).get(joinTimeout.toMillis(), TimeUnit.MILLISECONDS);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } catch (ExecutionException | TimeoutException e) {
            logger.warning("No permission snapshot for " + event.getName() + " within " + joinTimeout.toMillis()
                    + " ms. Applying the offline policy until the next successful refresh");
        }
    }

    void inject(Player player) {
        RiftPermissible permissible = new RiftPermissible(player, client);
        try {
            PermissibleBase previous = PermissibleInjector.inject(player, permissible);
            injected.put(player.getUniqueId(), new Injected(permissible, previous));
        } catch (ReflectiveOperationException | RuntimeException e) {
            logger.log(Level.SEVERE, "Cannot inject Rift permissions for " + player.getName()
                    + ". Bukkit's defaults will apply", e);
        }
    }

    /** Give every player their original permissible back, when the plugin disables. */
    void restoreAll(Iterable<? extends Player> players) {
        for (Player player : players) {
            Injected entry = injected.remove(player.getUniqueId());
            if (entry != null && entry.previous() != null) {
                try {
                    PermissibleInjector.restore(player, entry.permissible(), entry.previous());
                } catch (ReflectiveOperationException | RuntimeException e) {
                    logger.log(Level.WARNING, "Cannot restore the permissible of " + player.getName(), e);
                }
            }
        }
    }

    // Paper disables its reconfiguration APIs if any plugin registers the
    // legacy PlayerLoginEvent. Joining is the first point with a real Player
    // on every supported version. Install before ordinary join listeners.
    @EventHandler(priority = EventPriority.LOWEST)
    public void onJoin(PlayerJoinEvent event) {
        joined(event.getPlayer());
    }

    void joined(Player player) {
        UUID id = player.getUniqueId();
        if (!injected.containsKey(id)) {
            inject(player);
        }
        client.playerJoined(id);
        if (reportKeys.isEmpty()) {
            return;
        }
        // The entity scheduler retires on disconnect. An unavailable server, paused entity
        // or failed calculator cannot renew an old value from the permission snapshot.
        AtomicBoolean pending = new AtomicBoolean();
        player.getScheduler().runAtFixedRate(plugin, task -> {
            if (!player.isOnline()) {
                task.cancel();
                return;
            }
            if (!client.isAvailable() || !pending.compareAndSet(false, true)) {
                return;
            }
            try {
                client.reportContexts(id, platform.contexts(player), reportKeys).whenComplete((ok, error) -> {
                    pending.set(false);
                    if (error != null) {
                        logger.fine(() -> "Rift did not accept the context report for " + id + ": " + error);
                    }
                });
            } catch (RuntimeException error) {
                pending.set(false);
                logger.log(Level.WARNING, "Cannot report Rift contexts for " + id, error);
            }
        }, null, 1, 80);
    }

    @EventHandler(priority = EventPriority.MONITOR)
    public void onQuit(PlayerQuitEvent event) {
        UUID uuid = event.getPlayer().getUniqueId();
        client.playerLeft(uuid);
        platform.invalidate(uuid);
        injected.remove(uuid);
    }

    @EventHandler(priority = EventPriority.MONITOR)
    public void onWorldChange(PlayerChangedWorldEvent event) {
        refresh(event.getPlayer());
    }

    /** The event fires before the change, so recompute on the player's next tick. */
    @EventHandler(priority = EventPriority.MONITOR, ignoreCancelled = true)
    public void onGameModeChange(PlayerGameModeChangeEvent event) {
        Player player = event.getPlayer();
        player.getScheduler().run(plugin, task -> refresh(player), null);
    }

    /** What else follows a player's snapshot and contexts: called on their thread after each refresh. */
    void onRefresh(Consumer<Player> listener) {
        refreshed = listener;
    }

    /** Drop cached contexts and recalculate on the player's own thread (Folia-safe). */
    void refresh(Player player) {
        platform.invalidate(player.getUniqueId());
        player.getScheduler().run(plugin, task -> {
            player.recalculatePermissions();
            refreshed.accept(player);
        }, null);
    }
}
