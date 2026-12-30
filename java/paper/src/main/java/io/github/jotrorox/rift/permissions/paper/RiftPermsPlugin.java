package io.github.jotrorox.rift.permissions.paper;

import io.github.jotrorox.rift.messaging.MessagingClient;
import io.github.jotrorox.rift.network.RiftNetwork;
import io.github.jotrorox.rift.network.RiftNetworkProvider;
import io.github.jotrorox.rift.network.client.NetworkClient;
import io.github.jotrorox.rift.permissions.RiftPermissions;
import io.github.jotrorox.rift.permissions.RiftPermissionsProvider;
import io.github.jotrorox.rift.permissions.client.PermissionsClient;
import java.io.IOException;
import java.nio.file.Path;
import java.time.Duration;
import java.util.Objects;
import java.util.logging.Level;
import org.bukkit.command.PluginCommand;
import org.bukkit.entity.Player;
import org.bukkit.plugin.ServicePriority;
import org.bukkit.plugin.java.JavaPlugin;

/**
 * RiftPerms: Rift's permission service on Paper, Folia and Purpur. It follows the proxy over the
 * messaging bus, answers {@code hasPermission} from the replica through an injected permissible,
 * registers {@link RiftPermissions} with the services manager, and bridges
 * {@code /perms}. When the configuration asks for it, it also formats chat and the tab list with
 * prefixes and suffixes. The same bus connection serves {@link RiftNetwork}, the network API for
 * other plugins.
 */
public class RiftPermsPlugin extends JavaPlugin {
    private MessagingClient bus;
    private PermissionsClient client;
    private NetworkClient network;
    private PlayerListener players;
    private TabList tab;
    private Runnable removePlaceholders;

    @Override
    public void onEnable() {
        saveDefaultConfig();
        Path folder = getDataFolder().toPath();
        PaperConfig config;
        try {
            config = PaperConfig.load(getConfig(), folder);
        } catch (IllegalArgumentException e) {
            getLogger().severe("Invalid config.yml: " + e.getMessage() + "; RiftPerms stays disabled");
            getServer().getPluginManager().disablePlugin(this);
            return;
        }
        String token = System.getenv(config.tokenEnv());
        if (token == null || token.isEmpty()) {
            getLogger().severe("Set the bus token in the environment variable " + config.tokenEnv()
                    + "; RiftPerms stays disabled");
            getServer().getPluginManager().disablePlugin(this);
            return;
        }
        boolean vault = config.vault().enabled() && getServer().getPluginManager().isPluginEnabled("Vault");
        try {
            var connection = MessagingClient.builder()
                    .address(config.host(), config.port())
                    .serverName(config.serverName())
                    .trust(config.certificate())
                    .token(token);
            for (var peer : config.peers()) connection.addAddress(peer.host(), peer.port());
            // A kept server can outlive its local broker. Detect a lost QUIC
            // session quickly without shortening deadlines across the network.
            if (config.peers().isEmpty() && config.host().equals("127.0.0.1")) {
                connection.idleTimeout(Duration.ofSeconds(3))
                        .connectTimeout(Duration.ofSeconds(2))
                        .reconnectDelay(Duration.ofMillis(200), Duration.ofSeconds(2));
            }
            bus = connection.build();
            var permissionsBuilder = PermissionsClient.builder()
                    .messaging(bus)
                    .server(config.server())
                    .group(config.group())
                    .requestTimeout(config.requestTimeout())
                    .offlinePolicy(config.offlinePolicy())
                    .groupDirectory(true) // /rp group completion also uses this directory
                    .logger(getLogger())
                    .platform(permissions -> new PaperPlatform(permissions, config.server(), getLogger()));
            if (config.registerPermissions()) {
                permissionsBuilder.permissions(PermissionRegistrar.collect(getServer().getPluginManager().getPlugins()));
            }
            client = permissionsBuilder.build();
        } catch (IOException | RuntimeException e) {
            getLogger().log(Level.SEVERE, "Cannot start Rift permissions; RiftPerms stays disabled", e);
            if (bus != null) {
                bus.close();
            }
            getServer().getPluginManager().disablePlugin(this);
            return;
        }
        PaperPlatform paper = (PaperPlatform) client.platform();

        getServer().getServicesManager().register(RiftPermissions.class, client, this, ServicePriority.Highest);
        RiftPermissionsProvider.register(client);
        network = NetworkClient.builder()
                .messaging(bus)
                .server(config.server())
                .group(config.group())
                .requestTimeout(config.requestTimeout())
                .build();
        getServer().getServicesManager().register(RiftNetwork.class, network, this, ServicePriority.Highest);
        RiftNetworkProvider.register(network);

        players = new PlayerListener(this, client, paper, config.joinTimeout(), config.reportContexts());
        getServer().getPluginManager().registerEvents(players, this);
        for (Player online : getServer().getOnlinePlayers()) {
            players.joined(online);
        }
        client.onUpdate(uuid -> {
            Player player = getServer().getPlayer(uuid);
            if (player != null) {
                players.refresh(player);
            }
        });

        Lookups lookups = new Lookups(client, paper, config.server(), config.requestTimeout(), getLogger(), config.vault());
        if (vault) {
            VaultHook.register(this, lookups);
        }
        if (config.placeholders() && getServer().getPluginManager().isPluginEnabled("PlaceholderAPI")) {
            removePlaceholders = PlaceholderHook.install(this, client, lookups);
        }

        if (config.chat().enabled()) {
            getServer().getPluginManager().registerEvents(new ChatFormatter(client, config.chat().format()), this);
            getLogger().info("Formatting chat with Rift prefixes and suffixes");
        }
        if (config.tab().enabled()) {
            tab = new TabList(this, client, config.tab());
            getServer().getPluginManager().registerEvents(tab, this);
            players.onRefresh(tab::apply);
            if (config.tab().sort()) client.onGroups(tab::refreshAll);
            tab.refreshAll();
            getLogger().info("Decorating the tab list with Rift prefixes and suffixes");
        }

        PermsCommand perms = new PermsCommand(this, client);
        PluginCommand command = Objects.requireNonNull(getCommand("perms"), "perms is declared in plugin.yml");
        command.setExecutor(perms);
        command.setTabCompleter(perms);
    }

    @Override
    public void onDisable() {
        if (client == null) {
            return;
        }
        if (players != null) {
            players.restoreAll(getServer().getOnlinePlayers());
        }
        if (removePlaceholders != null) {
            removePlaceholders.run();
            removePlaceholders = null;
        }
        if (tab != null) {
            tab.restoreAll(getServer().getOnlinePlayers());
            tab = null;
        }
        getServer().getServicesManager().unregisterAll(this);
        RiftPermissionsProvider.unregister(client);
        RiftNetworkProvider.unregister(network);
        client.close();
        bus.close();
        client = null;
    }
}
