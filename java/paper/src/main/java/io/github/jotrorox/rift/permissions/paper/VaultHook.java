package io.github.jotrorox.rift.permissions.paper;

import io.github.jotrorox.rift.permissions.GroupInfo;
import io.github.jotrorox.rift.permissions.MetaView;
import io.github.jotrorox.rift.permissions.Resolver;
import java.time.Instant;
import java.util.Optional;
import java.util.function.Function;
import net.milkbowl.vault.chat.Chat;
import net.milkbowl.vault.permission.Permission;
import org.bukkit.OfflinePlayer;
import org.bukkit.entity.Player;
import org.bukkit.plugin.Plugin;
import org.bukkit.plugin.ServicePriority;

/** Vault's synchronous providers. The plugin class loads these only when Vault is installed. */
final class VaultHook {
    private VaultHook() {}

    static void register(Plugin plugin, Lookups lookups) {
        VaultPermission permission = new VaultPermission(plugin, lookups);
        plugin.getServer().getServicesManager().register(Permission.class, permission, plugin, ServicePriority.Highest);
        plugin.getServer().getServicesManager()
                .register(Chat.class, new VaultChat(permission, plugin, lookups), plugin, ServicePriority.Highest);
    }

    private static String user(OfflinePlayer player) {
        return player.getUniqueId().toString();
    }

    private static long now() {
        return Instant.now().getEpochSecond();
    }

    @SuppressWarnings("deprecation")
    private static final class VaultPermission extends Permission {
        private final Lookups lookups;

        VaultPermission(Plugin plugin, Lookups lookups) {
            this.plugin = plugin;
            this.lookups = lookups;
        }

        @Override
        public String getName() {
            return plugin.getName();
        }

        @Override
        public boolean isEnabled() {
            return plugin.isEnabled();
        }

        @Override
        public boolean hasSuperPermsCompat() {
            return true;
        }

        @Override
        public boolean hasGroupSupport() {
            return true;
        }

        @Override
        public boolean playerHas(String world, OfflinePlayer player, String permission) {
            Player online = player.getPlayer();
            if (online != null && (world == null || online.getWorld().getName().equalsIgnoreCase(world))) {
                return online.hasPermission(permission);
            }
            return lookups.load(player.getUniqueId()) && lookups.client()
                    .check(player.getUniqueId(), permission, lookups.contexts(player, world)).asBoolean(false);
        }

        @Override
        public boolean playerHas(String world, String player, String permission) {
            return playerHas(world, Lookups.player(player), permission);
        }

        @Override
        public boolean playerAdd(String world, OfflinePlayer player, String permission) {
            return lookups.apply(world, "user", user(player), "permission", "set", permission, "true");
        }

        @Override
        public boolean playerAdd(String world, String player, String permission) {
            return playerAdd(world, Lookups.player(player), permission);
        }

        @Override
        public boolean playerRemove(String world, OfflinePlayer player, String permission) {
            return lookups.apply(world, "user", user(player), "permission", "unset", permission);
        }

        @Override
        public boolean playerRemove(String world, String player, String permission) {
            return playerRemove(world, Lookups.player(player), permission);
        }

        @Override
        public boolean groupHas(String world, String group, String permission) {
            return lookups.group(group)
                    .map(g -> Resolver.check(g, permission, lookups.contexts(world), now()).asBoolean(false))
                    .orElse(false);
        }

        @Override
        public boolean groupAdd(String world, String group, String permission) {
            return lookups.apply(world, "group", group, "permission", "set", permission, "true");
        }

        @Override
        public boolean groupRemove(String world, String group, String permission) {
            return lookups.apply(world, "group", group, "permission", "unset", permission);
        }

        @Override
        public boolean playerInGroup(String world, OfflinePlayer player, String group) {
            return lookups.load(player.getUniqueId())
                    && lookups.client().inGroup(player.getUniqueId(), group, lookups.contexts(player, world));
        }

        @Override
        public boolean playerInGroup(String world, String player, String group) {
            return playerInGroup(world, Lookups.player(player), group);
        }

        @Override
        public boolean playerAddGroup(String world, OfflinePlayer player, String group) {
            return lookups.apply(world, "user", user(player), "parent", "add", group);
        }

        @Override
        public boolean playerAddGroup(String world, String player, String group) {
            return playerAddGroup(world, Lookups.player(player), group);
        }

        @Override
        public boolean playerRemoveGroup(String world, OfflinePlayer player, String group) {
            return lookups.apply(world, "user", user(player), "parent", "remove", group);
        }

        @Override
        public boolean playerRemoveGroup(String world, String player, String group) {
            return playerRemoveGroup(world, Lookups.player(player), group);
        }

        /** Every group the player is in for these contexts, inherited ones included, in rank order. */
        @Override
        public String[] getPlayerGroups(String world, OfflinePlayer player) {
            if (!lookups.load(player.getUniqueId())) {
                return new String[0];
            }
            return lookups.client().groupsOf(player.getUniqueId(), lookups.contexts(player, world)).toArray(String[]::new);
        }

        @Override
        public String[] getPlayerGroups(String world, String player) {
            return getPlayerGroups(world, Lookups.player(player));
        }

        @Override
        public String getPrimaryGroup(String world, OfflinePlayer player) {
            lookups.load(player.getUniqueId());
            return lookups.client().meta(player.getUniqueId(), lookups.contexts(player, world)).primaryGroup();
        }

        @Override
        public String getPrimaryGroup(String world, String player) {
            return getPrimaryGroup(world, Lookups.player(player));
        }

        @Override
        public String[] getGroups() {
            return lookups.client().groups().stream().map(GroupInfo::name).toArray(String[]::new);
        }
    }

    @SuppressWarnings("deprecation")
    private static final class VaultChat extends Chat {
        private final Plugin plugin;
        private final Lookups lookups;

        VaultChat(Permission permission, Plugin plugin, Lookups lookups) {
            super(permission);
            this.plugin = plugin;
            this.lookups = lookups;
        }

        @Override
        public String getName() {
            return plugin.getName();
        }

        @Override
        public boolean isEnabled() {
            return plugin.isEnabled();
        }

        private <T> T meta(String world, OfflinePlayer player, Function<MetaView, T> read) {
            lookups.load(player.getUniqueId());
            return read.apply(lookups.client().meta(player.getUniqueId(), lookups.contexts(player, world)));
        }

        private Optional<String> metaValue(String world, OfflinePlayer player, String key) {
            return meta(world, player, view -> view.value(key.toLowerCase(java.util.Locale.ROOT)));
        }

        private Optional<MetaView> groupView(String world, String group) {
            return lookups.group(group).map(g -> Resolver.meta(g, lookups.contexts(world), now()));
        }

        private Optional<String> groupMeta(String world, String group, String key) {
            return groupView(world, group).flatMap(meta -> meta.value(key.toLowerCase(java.util.Locale.ROOT)));
        }

        // The proxy computes the winning priority and replaces Vault's previous entry
        // together, so even back-to-back setters never race a stale local snapshot.
        private void decorate(String world, String kind, String subject, String field, String text) {
            String priority = Integer.toString(lookups.decorationPriority());
            if (text == null || text.isEmpty()) {
                lookups.apply(world, kind, subject, "meta", "remove" + field, priority, "--vault");
            } else {
                lookups.apply(world, kind, subject, "meta", "set" + field, priority, text, "--vault");
            }
        }

        @Override
        public String getPlayerPrefix(String world, OfflinePlayer player) {
            return meta(world, player, view -> view.prefix() == null ? "" : view.prefix());
        }

        @Override
        public String getPlayerPrefix(String world, String player) {
            return getPlayerPrefix(world, Lookups.player(player));
        }

        @Override
        public void setPlayerPrefix(String world, OfflinePlayer player, String prefix) {
            decorate(world, "user", user(player), "prefix", prefix);
        }

        @Override
        public void setPlayerPrefix(String world, String player, String prefix) {
            setPlayerPrefix(world, Lookups.player(player), prefix);
        }

        @Override
        public String getPlayerSuffix(String world, OfflinePlayer player) {
            return meta(world, player, view -> view.suffix() == null ? "" : view.suffix());
        }

        @Override
        public String getPlayerSuffix(String world, String player) {
            return getPlayerSuffix(world, Lookups.player(player));
        }

        @Override
        public void setPlayerSuffix(String world, OfflinePlayer player, String suffix) {
            decorate(world, "user", user(player), "suffix", suffix);
        }

        @Override
        public void setPlayerSuffix(String world, String player, String suffix) {
            setPlayerSuffix(world, Lookups.player(player), suffix);
        }

        @Override
        public String getGroupPrefix(String world, String group) {
            return groupView(world, group).map(MetaView::prefix).orElse("");
        }

        @Override
        public void setGroupPrefix(String world, String group, String prefix) {
            decorate(world, "group", group, "prefix", prefix);
        }

        @Override
        public String getGroupSuffix(String world, String group) {
            return groupView(world, group).map(MetaView::suffix).orElse("");
        }

        @Override
        public void setGroupSuffix(String world, String group, String suffix) {
            decorate(world, "group", group, "suffix", suffix);
        }

        private void setPlayerMeta(String world, OfflinePlayer player, String key, Object value) {
            setMeta(world, "user", user(player), key, value);
        }

        private void setGroupMeta(String world, String group, String key, Object value) {
            setMeta(world, "group", group, key, value);
        }

        private void setMeta(String world, String kind, String subject, String key, Object value) {
            if (value == null) {
                lookups.apply(world, kind, subject, "meta", "unset", key);
            } else {
                lookups.apply(world, kind, subject, "meta", "set", key, value.toString());
            }
        }

        private static int parseInt(Optional<String> value, int fallback) {
            try {
                return value.map(Integer::parseInt).orElse(fallback);
            } catch (NumberFormatException e) {
                return fallback;
            }
        }

        private static double parseDouble(Optional<String> value, double fallback) {
            try {
                return value.map(Double::parseDouble).orElse(fallback);
            } catch (NumberFormatException e) {
                return fallback;
            }
        }

        private static boolean parseBoolean(Optional<String> value, boolean fallback) {
            return value.filter(v -> v.equalsIgnoreCase("true") || v.equalsIgnoreCase("false"))
                    .map(Boolean::parseBoolean).orElse(fallback);
        }

        @Override
        public int getPlayerInfoInteger(String world, OfflinePlayer player, String node, int defaultValue) {
            return parseInt(metaValue(world, player, node), defaultValue);
        }

        @Override
        public int getPlayerInfoInteger(String world, String player, String node, int defaultValue) {
            return getPlayerInfoInteger(world, Lookups.player(player), node, defaultValue);
        }

        @Override
        public void setPlayerInfoInteger(String world, OfflinePlayer player, String node, int value) {
            setPlayerMeta(world, player, node, value);
        }

        @Override
        public void setPlayerInfoInteger(String world, String player, String node, int value) {
            setPlayerInfoInteger(world, Lookups.player(player), node, value);
        }

        @Override
        public int getGroupInfoInteger(String world, String group, String node, int defaultValue) {
            return parseInt(groupMeta(world, group, node), defaultValue);
        }

        @Override
        public void setGroupInfoInteger(String world, String group, String node, int value) {
            setGroupMeta(world, group, node, value);
        }

        @Override
        public double getPlayerInfoDouble(String world, OfflinePlayer player, String node, double defaultValue) {
            return parseDouble(metaValue(world, player, node), defaultValue);
        }

        @Override
        public double getPlayerInfoDouble(String world, String player, String node, double defaultValue) {
            return getPlayerInfoDouble(world, Lookups.player(player), node, defaultValue);
        }

        @Override
        public void setPlayerInfoDouble(String world, OfflinePlayer player, String node, double value) {
            setPlayerMeta(world, player, node, value);
        }

        @Override
        public void setPlayerInfoDouble(String world, String player, String node, double value) {
            setPlayerInfoDouble(world, Lookups.player(player), node, value);
        }

        @Override
        public double getGroupInfoDouble(String world, String group, String node, double defaultValue) {
            return parseDouble(groupMeta(world, group, node), defaultValue);
        }

        @Override
        public void setGroupInfoDouble(String world, String group, String node, double value) {
            setGroupMeta(world, group, node, value);
        }

        @Override
        public boolean getPlayerInfoBoolean(String world, OfflinePlayer player, String node, boolean defaultValue) {
            return parseBoolean(metaValue(world, player, node), defaultValue);
        }

        @Override
        public boolean getPlayerInfoBoolean(String world, String player, String node, boolean defaultValue) {
            return getPlayerInfoBoolean(world, Lookups.player(player), node, defaultValue);
        }

        @Override
        public void setPlayerInfoBoolean(String world, OfflinePlayer player, String node, boolean value) {
            setPlayerMeta(world, player, node, value);
        }

        @Override
        public void setPlayerInfoBoolean(String world, String player, String node, boolean value) {
            setPlayerInfoBoolean(world, Lookups.player(player), node, value);
        }

        @Override
        public boolean getGroupInfoBoolean(String world, String group, String node, boolean defaultValue) {
            return parseBoolean(groupMeta(world, group, node), defaultValue);
        }

        @Override
        public void setGroupInfoBoolean(String world, String group, String node, boolean value) {
            setGroupMeta(world, group, node, value);
        }

        @Override
        public String getPlayerInfoString(String world, OfflinePlayer player, String node, String defaultValue) {
            return metaValue(world, player, node).orElse(defaultValue);
        }

        @Override
        public String getPlayerInfoString(String world, String player, String node, String defaultValue) {
            return getPlayerInfoString(world, Lookups.player(player), node, defaultValue);
        }

        @Override
        public void setPlayerInfoString(String world, OfflinePlayer player, String node, String value) {
            setPlayerMeta(world, player, node, value);
        }

        @Override
        public void setPlayerInfoString(String world, String player, String node, String value) {
            setPlayerInfoString(world, Lookups.player(player), node, value);
        }

        @Override
        public String getGroupInfoString(String world, String group, String node, String defaultValue) {
            return groupMeta(world, group, node).orElse(defaultValue);
        }

        @Override
        public void setGroupInfoString(String world, String group, String node, String value) {
            setGroupMeta(world, group, node, value);
        }
    }
}
