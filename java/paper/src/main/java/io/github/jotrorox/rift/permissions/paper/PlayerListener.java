package io.github.jotrorox.rift.permissions.paper;

import io.github.jotrorox.rift.permissions.client.PermissionsClient;
import java.time.Duration;
import java.util.Set;
import java.util.UUID;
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
import org.bukkit.event.player.PlayerLoginEvent;
import org.bukkit.event.player.PlayerQuitEvent;
import org.bukkit.event.server.ServerLoadEvent;
import org.bukkit.plugin.Plugin;
import org.spigotmc.event.player.PlayerSpawnLocationEvent;

/**
 * Wait for the snapshot during pre-login, install the permissible before join,
 * track who is online, and recompute contexts when the world or game mode changes.
 */
final class PlayerListener implements Listener {
    private final Plugin plugin;
    private final PermissionsClient client;
    private final PaperPlatform platform;
    private final Duration joinTimeout;
    private final Set<String> reportKeys;
    private final Logger logger;
    private volatile Consumer<Player> refreshed = player -> {};
    private boolean listeningAtLogin;
    private boolean listeningAtSpawn;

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

    // Modern configuration events expose a connection or profile. Registering the older
    // hooks forces early player creation or disables reconfiguration, so install each
    // only when another plugin already needs that event and may check permissions there.
    @EventHandler(priority = EventPriority.MONITOR)
    @SuppressWarnings({"deprecation", "removal"})
    public void onServerLoad(ServerLoadEvent event) {
        var manager = plugin.getServer().getPluginManager();
        if (!listeningAtLogin && PlayerLoginEvent.getHandlerList().getRegisteredListeners().length > 0) {
            manager.registerEvent(PlayerLoginEvent.class, this, EventPriority.LOWEST,
                    (listener, login) -> inject(((PlayerLoginEvent) login).getPlayer()), plugin);
            listeningAtLogin = true;
        }
        if (!listeningAtSpawn && PlayerSpawnLocationEvent.getHandlerList().getRegisteredListeners().length > 0) {
            manager.registerEvent(PlayerSpawnLocationEvent.class, this, EventPriority.LOWEST,
                    (listener, spawn) -> inject(((PlayerSpawnLocationEvent) spawn).getPlayer()), plugin);
            listeningAtSpawn = true;
        }
    }

    private void inject(Player player) {
        try {
            PermissibleInjector.inject(player, client);
        } catch (ReflectiveOperationException | RuntimeException e) {
            logger.log(Level.SEVERE, "Cannot inject Rift permissions for " + player.getName()
                    + ". Bukkit's defaults will apply", e);
        }
    }

    /** Give every player their original permissible back, when the plugin disables. */
    void restoreAll(Iterable<? extends Player> players) {
        for (Player player : players) {
            try {
                PermissibleInjector.restore(player, client);
            } catch (ReflectiveOperationException | RuntimeException e) {
                logger.log(Level.WARNING, "Cannot restore the permissible of " + player.getName(), e);
            }
        }
    }

    // A server can skip spawn preparation or supply a replacement player at join.
    @EventHandler(priority = EventPriority.LOWEST)
    public void onJoin(PlayerJoinEvent event) {
        joined(event.getPlayer());
    }

    void joined(Player player) {
        UUID id = player.getUniqueId();
        platform.invalidate(id);
        inject(player);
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
