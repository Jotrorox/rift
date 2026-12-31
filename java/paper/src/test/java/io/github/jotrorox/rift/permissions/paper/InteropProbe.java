package io.github.jotrorox.rift.permissions.paper;

import io.github.jotrorox.rift.control.ControlException;
import io.github.jotrorox.rift.control.RiftControl;
import io.github.jotrorox.rift.control.RiftEvents;
import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.messaging.MessagingClient;
import io.github.jotrorox.rift.network.RiftNetwork;
import io.github.jotrorox.rift.permissions.ContextSet;
import io.github.jotrorox.rift.permissions.RiftPermissions;
import io.github.jotrorox.rift.permissions.client.PermissionsClient;
import java.net.InetAddress;
import java.time.Duration;
import java.util.Arrays;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import java.util.function.BooleanSupplier;
import net.milkbowl.vault.chat.Chat;
import net.milkbowl.vault.permission.Permission;
import org.bukkit.configuration.file.YamlConfiguration;
import org.bukkit.entity.Player;
import org.bukkit.event.EventPriority;
import org.bukkit.event.Listener;
import org.bukkit.event.player.PlayerLoginEvent;
import org.bukkit.event.server.ServerLoadEvent;
import org.bukkit.permissions.PermissibleBase;
import org.mockbukkit.mockbukkit.MockBukkit;
import org.mockbukkit.mockbukkit.ServerMock;
import org.mockbukkit.mockbukkit.entity.PlayerMock;
import org.spigotmc.event.player.PlayerSpawnLocationEvent;

/** Real Rift backend with MockBukkit, Vault's services and a PlaceholderAPI expansion. */
public final class InteropProbe {
    private InteropProbe() {}

    private static void check(boolean value, String test) {
        if (!value) {
            throw new AssertionError(test);
        }
    }

    private static void await(BooleanSupplier predicate, String test) throws InterruptedException {
        long end = System.nanoTime() + TimeUnit.SECONDS.toNanos(12);
        while (!predicate.getAsBoolean()) {
            check(System.nanoTime() < end, test);
            Thread.sleep(25);
        }
    }

    // MockBukkit calls this field "perms". Expose the field name the injector sees
    // on CraftHumanEntity so the exact install and restore path runs in the test.
    private static final class PaperPlayer extends PlayerMock {
        private PermissibleBase perm = new PermissibleBase(this);

        PaperPlayer(ServerMock server, UUID id) {
            super(server, "Builder", id);
        }

        @Override public boolean hasPermission(String node) {
            return perm == null ? super.hasPermission(node) : perm.hasPermission(node);
        }
    }

    @SuppressWarnings({"deprecation", "removal"})
    private static void lifecycle(UUID id) throws Exception {
        var server = MockBukkit.mock();
        try {
            var config = new YamlConfiguration();
            config.loadFromString("bus:\n  token_env: RIFT_BACKEND_TOKEN\nreport_contexts: [region, tag]\n");
            var plugin = MockBukkit.loadWithConfig(RiftPermsPlugin.class, config);
            var services = server.getServicesManager();
            var client = RiftPermissions.get();
            check(services.load(RiftPermissions.class) == client, "permission service");
            check(services.load(RiftNetwork.class) == RiftNetwork.get(), "network service");
            var player = new PaperPlayer(server, id);
            var original = player.perm;
            var calculator = client.contexts().register((Player p, ContextSet.Builder values) ->
                    values.add("region", "spawn").add("tag", "red").add("tag", "event")
                            .add("private", "no").add("server", "wrong"));
            client.load(id).get(10, TimeUnit.SECONDS);
            var manager = server.getPluginManager();
            manager.callEvent(new ServerLoadEvent(ServerLoadEvent.LoadType.STARTUP));
            check(PlayerLoginEvent.getHandlerList().getRegisteredListeners().length == 0
                    && PlayerSpawnLocationEvent.getHandlerList().getRegisteredListeners().length == 0,
                    "no legacy hooks on a modern server");
            manager.registerEvent(PlayerLoginEvent.class, new Listener() {}, EventPriority.NORMAL,
                    (listener, event) -> check(player.hasPermission("build.place"), "legacy login check"), plugin);
            manager.registerEvent(PlayerSpawnLocationEvent.class, new Listener() {}, EventPriority.NORMAL,
                    (listener, event) -> check(player.hasPermission("build.place"), "spawn check"), plugin);
            manager.callEvent(new ServerLoadEvent(ServerLoadEvent.LoadType.STARTUP));
            manager.callEvent(new PlayerLoginEvent(player, "localhost", InetAddress.getLoopbackAddress()));
            check(player.perm != original && player.hasPermission("build.place"), "legacy login injection");
            var injected = player.perm;
            manager.callEvent(new PlayerSpawnLocationEvent(player, player.getLocation()));
            server.addPlayer(player);
            check(player.perm == injected, "no double injection at spawn or join");
            await(() -> client.compiled(id).isPresent(), "player snapshot");
            check(player.perm != original && player.hasPermission("build.place"), "injected grant");
            check(!player.hasPermission("build.delete"), "injected denial");
            check(player.hasPermission("zone.enter"), "local calculator");
            check(client.contexts().of(player).contains("server", "lobby"), "reserved context");
            server.getScheduler().performTicks(82);
            await(() -> client.command(id, "check Builder zone.enter").join().text().endsWith(" = true"),
                    "Paper calculator report");
            calculator.close();
            await(() -> !player.hasPermission("zone.enter"), "removed calculator");
            server.getScheduler().performTicks(82);
            await(() -> client.command(id, "check Builder zone.enter").join().text().endsWith(" = undefined"),
                    "removed Paper calculator report");
            server.getPluginManager().disablePlugin(plugin);
            check(player.perm == original, "permissible restored");
            check(services.load(RiftPermissions.class) == null, "permission service removed");
            check(services.load(RiftNetwork.class) == null, "network service removed");
        } finally {
            MockBukkit.unmock();
        }
    }

    public static void main(String[] args) throws Exception {
        UUID id = UUID.fromString(System.getenv("RIFT_TEST_PLAYER"));
        lifecycle(id);
        var server = MockBukkit.mock();
        var plugin = MockBukkit.createMockPlugin();
        var logger = plugin.getLogger();
        var player = server.getOfflinePlayer(id);
        try (var bus = MessagingClient.builder().fromEnvironment().build();
                var client = PermissionsClient.builder().messaging(bus).server("lobby").groupDirectory(true)
                        .platform(p -> new PaperPlatform(p, "lobby", logger)).build()) {
            bus.connected().get(15, TimeUnit.SECONDS);
            var control = new RiftControl(bus);
            check(control.status().join().backends() == 2, "control status");
            check(control.nodes().join().isEmpty(), "managed hosts");
            check(control.peers().join().isEmpty() && control.members().join().isEmpty(), "cluster peers");
            check(control.components().join().isEmpty() && !control.restartPlugin("missing").join(), "component list");
            check(control.plugins().join().get("plugins") instanceof Json.Arr, "plugin directory");
            check(control.servers().join().get("servers") instanceof Json.Arr, "managed servers");
            check(control.groups().join().get("groups") instanceof Json.Arr, "managed groups");
            check(control.templates().join().get("sources") instanceof Json.Arr, "software and Git sources");
            check(!control.sync("missing").join() && !control.download("missing", true).join(), "unknown sources");
            var change = new CompletableFuture<RiftEvents.Control>();
            var stream = RiftEvents.control(bus, change::complete).join();
            check(control.maintenance(true).join() && control.status().join().maintenance(), "maintenance on");
            check(new RiftEvents.Control("maintenance", true).equals(change.get(5, TimeUnit.SECONDS)), "control event");
            stream.close();
            check(control.maintenance(false).join() && !control.status().join().maintenance(), "maintenance off");
            check(control.drain("games", true).join() && control.drain("games", false).join(), "drain");
            try {
                control.drain("absent", true).join();
                throw new AssertionError("Invalid backend accepted");
            } catch (java.util.concurrent.CompletionException expected) {
                check(expected.getCause() instanceof ControlException, "control refusal");
            }
            client.load(id).get(10, TimeUnit.SECONDS);
            var paper = (PaperPlatform) client.platform();
            var timeout = Duration.ofSeconds(5);
            var readOnly = new Lookups(client, paper, "lobby", timeout, logger, new PaperConfig.Vault(true, false, 100));
            check(!readOnly.apply(null, "group", "test", "create"), "Vault writes default to off");
            var lookups = new Lookups(client, paper, "lobby", timeout, logger, new PaperConfig.Vault(true, true, 100));
            VaultHook.register(plugin, lookups);
            var permissions = server.getServicesManager().load(Permission.class);
            var chat = server.getServicesManager().load(Chat.class);
            check(permissions != null && chat != null, "Vault provider registration");
            check(permissions.playerHas("spawn", player, "world.edit"), "scoped player permission");
            check(!permissions.playerHas("nether", player, "world.edit"), "scope isolation");
            check(permissions.groupHas("spawn", "builder", "build.place"), "group wildcard");
            check(!permissions.groupHas("spawn", "builder", "build.delete"), "group denial");
            check(permissions.playerInGroup("spawn", player, "builder"), "membership");
            check(Arrays.asList(permissions.getGroups()).contains("builder"), "directory");
            check("[Build] ".equals(chat.getGroupPrefix("spawn", "builder")), "group prefix");
            var expansion = new PlaceholderHook(plugin, client, lookups);
            check("[Build] ".equals(expansion.onRequest(player, "prefix")), "prefix placeholder");
            check("builder".equals(expansion.onRequest(player, "primary_group")), "primary group placeholder");
            check("true".equals(expansion.onRequest(player, "in_group_BUILDER")), "group placeholder");
            check("false".equals(expansion.onRequest(player, "has_permission_build.delete")), "check placeholder");
            check(expansion.onRequest(player, "unknown") == null, "unknown placeholder");
            var groupsReady = new CompletableFuture<Boolean>();
            var listener = client.onGroups(() -> groupsReady.complete(client.groups().stream()
                    .anyMatch(group -> group.name().equals("builder") && group.weight() == 7)));
            check(lookups.apply("spawn", "group", "builder", "meta", "setprefix", "850", "[VIP]"),
                    "higher-priority group prefix");
            check(groupsReady.get(10, TimeUnit.SECONDS), "group directory callback");
            listener.close();
            String prefix = "A \"quoted\" value \\...";
            chat.setPlayerPrefix("spawn", player, "[Previous]");
            chat.setPlayerPrefix("spawn", player, prefix);
            await(() -> prefix.equals(chat.getPlayerPrefix("spawn", player)), "Vault prefix write");
            check(client.compiled(id).orElseThrow().prefix().stream()
                    .anyMatch(entry -> entry.priority() == 860 && entry.text().equals(prefix)),
                    "Vault beats inherited priority without increasing it on each write");
            check("[Build] ".equals(chat.getPlayerPrefix("nether", player)), "cross-world prefix");
            chat.setPlayerPrefix("spawn", player, "");
            await(() -> "[VIP]".equals(chat.getPlayerPrefix("spawn", player)), "clear Vault priority");
            chat.setGroupPrefix("spawn", "builder", "[Group]");
            check("[Group]".equals(chat.getGroupPrefix("spawn", "builder")), "Vault beats direct group prefix");
            chat.setGroupPrefix("spawn", "builder", null);
            check("[VIP]".equals(chat.getGroupPrefix("spawn", "builder")), "preserve non-Vault group prefix");
            check(lookups.apply("spawn", "group", "builder", "meta", "removeprefix", "850"),
                    "remove higher-priority group prefix");
            chat.setGroupSuffix("spawn", "builder", "!");
            check("!".equals(chat.getGroupSuffix("spawn", "builder")), "group suffix");
            chat.setGroupSuffix("spawn", "builder", null);
            check("".equals(chat.getGroupSuffix("spawn", "builder")), "clear group suffix");
            check(permissions.playerAdd("spawn", player, "games.chat"), "Vault permission write");
            await(() -> permissions.playerHas("spawn", player, "games.chat"), "Vault permission sync");
            check(permissions.playerRemove("spawn", player, "games.chat"), "Vault permission removal");
            await(() -> !permissions.playerHas("spawn", player, "games.chat"), "Vault permission removed");
            chat.setGroupInfoInteger("spawn", "builder", "max_homes", 12);
            check(chat.getGroupInfoInteger("spawn", "builder", "max_homes", -1) == 12, "group metadata");
            chat.setPlayerInfoString((String) null, player, "title", "Builder in Chief");
            await(() -> "Builder in Chief".equals(expansion.onRequest(player, "meta_title")), "meta placeholder");
            server.getServicesManager().unregisterAll(plugin);
        } finally {
            MockBukkit.unmock();
        }
    }
}
