package io.github.jotrorox.rift.permissions.paper;

import io.github.jotrorox.rift.permissions.ContextSet;
import io.github.jotrorox.rift.permissions.client.OfflinePolicy;
import java.nio.file.Path;
import java.util.ArrayList;
import java.time.Duration;
import java.util.HashSet;
import java.util.List;
import java.util.Objects;
import java.util.Set;
import java.util.function.Function;
import org.bukkit.configuration.ConfigurationSection;

/**
 * {@code plugins/RiftPerms/config.yml}.
 *
 * <p>Connection settings may come from the backend environment. Explicit configuration wins.
 *
 * @param server this backend's name, the {@code server} context
 * @param group this backend's service group, the {@code group} context; null outside a group
 * @param host the messaging listener's host
 * @param port the messaging listener's UDP port
 * @param serverName the DNS name in the listener's certificate
 * @param certificate the trusted certificate file
 * @param tokenEnv the environment variable holding the bus token
 * @param joinTimeout how long a joining player waits for a snapshot
 * @param requestTimeout how long requests to the proxy wait
 * @param offlinePolicy what to serve during a connection failure
 * @param peers alternate bus addresses for a clustered deployment
 * @param registerPermissions announce plugin declarations on the bus
 * @param reportContexts custom calculator keys to send to this player's proxy
 * @param vault Vault providers, write access and decoration priority
 * @param placeholders register the PlaceholderAPI expansion when installed
 * @param chat the chat format, off unless enabled
 * @param tab the tab list, off unless enabled
 */
record PaperConfig(
        String server,
        String group,
        String host,
        int port,
        String serverName,
        Path certificate,
        String tokenEnv,
        Duration joinTimeout,
        Duration requestTimeout,
        OfflinePolicy offlinePolicy,
        List<Address> peers,
        boolean registerPermissions,
        Set<String> reportContexts,
        Vault vault,
        boolean placeholders,
        Chat chat,
        Tab tab) {

    record Address(String host, int port) {
        static Address parse(String address) {
            int colon = address.lastIndexOf(':');
            int port;
            try {
                port = colon < 1 ? 0 : Integer.parseInt(address.substring(colon + 1));
            } catch (NumberFormatException e) {
                port = 0;
            }
            if (port < 1 || port > 65535) throw new IllegalArgumentException("Expected bus address host:port");
            String host = address.substring(0, colon).replace("[", "").replace("]", "");
            if (host.isBlank()) throw new IllegalArgumentException("Missing host in bus address");
            return new Address(host, port);
        }
    }

    record Vault(boolean enabled, boolean writes, int decorationPriority) {}

    /**
     * {@code chat}: RiftPerms formats chat itself.
     *
     * @param enabled whether to format chat
     * @param format the line, legacy text with placeholders; holds {@code {message}}
     */
    record Chat(boolean enabled, String format) {
        static final String DEFAULT_FORMAT = "{prefix}{name}{suffix}&7: &r{message}";
    }

    /**
     * {@code tab}: RiftPerms decorates and sorts the tab list itself.
     *
     * @param enabled whether to touch the tab list
     * @param format a player's list name, legacy text with placeholders; empty leaves names alone
     * @param sort whether to order the list by primary group weight
     */
    record Tab(boolean enabled, String format, boolean sort) {
        static final String DEFAULT_FORMAT = "{prefix}{name}{suffix}";
    }

    /**
     * @param config the loaded configuration
     * @param folder the plugin's data folder, which relative paths resolve against
     * @throws IllegalArgumentException for a missing or malformed setting
     */
    static PaperConfig load(ConfigurationSection config, Path folder) {
        return load(config, folder, System::getenv);
    }

    /**
     * @param config the loaded configuration
     * @param folder the plugin's data folder, which relative paths resolve against
     * @param variables an environment variable's value, or null
     * @throws IllegalArgumentException for a missing or malformed setting
     */
    static PaperConfig load(ConfigurationSection config, Path folder, Function<String, String> variables) {
        String address = optional(config, "bus.address");
        if (address == null) address = variable(variables, "RIFT_BUS_ADDRESSES");
        if (address == null) address = setting(config, "bus.address", variables, "RIFT_BUS_ADDRESS");
        List<Address> addresses = new ArrayList<>();
        for (String value : address.split(",", -1)) addresses.add(Address.parse(value.strip()));
        Address first = addresses.removeFirst();
        String host = first.host();
        int port = first.port();
        OfflinePolicy policy = switch (config.getString("offline_policy", "deny")) {
            case "deny" -> OfflinePolicy.deny();
            case "last_snapshot" -> OfflinePolicy.lastSnapshot(folder.resolve(config.getString("snapshot_file", "replica.json")));
            case "fallback_file" -> OfflinePolicy.fallbackFile(folder.resolve(config.getString("fallback_file", "fallback.json")));
            default -> throw new IllegalArgumentException("offline_policy must be deny, last_snapshot or fallback_file");
        };
        long join = config.getLong("join_timeout_ms", 2000);
        long request = config.getLong("request_timeout_ms", 5000);
        if (join < 1 || join > 120000 || request < 1 || request > 120000) {
            throw new IllegalArgumentException("Timeouts must be between 1 ms and 120 s");
        }
        String serverName = optional(config, "bus.server_name");
        if (serverName == null) {
            serverName = Objects.requireNonNullElse(variable(variables, "RIFT_BUS_SERVER_NAME"), host);
        }
        String group = optional(config, "group");
        String tokenEnv = optional(config, "bus.token_env");
        Chat chat = new Chat(config.getBoolean("chat.enabled", false),
                config.getString("chat.format", Chat.DEFAULT_FORMAT));
        if (chat.enabled() && !chat.format().contains("{message}")) {
            throw new IllegalArgumentException("chat.format must contain {message}");
        }
        Tab tab = new Tab(config.getBoolean("tab.enabled", false),
                config.getString("tab.format", Tab.DEFAULT_FORMAT), config.getBoolean("tab.sort", true));
        return new PaperConfig(
                setting(config, "server", variables, "RIFT_SERVER_NAME"),
                group != null ? group : variable(variables, "RIFT_SERVER_GROUP"),
                host,
                port,
                serverName,
                folder.resolve(setting(config, "bus.certificate", variables, "RIFT_BUS_CERT")),
                tokenEnv != null ? tokenEnv : "RIFT_BUS_TOKEN",
                Duration.ofMillis(join),
                Duration.ofMillis(request),
                policy,
                List.copyOf(addresses),
                config.getBoolean("register_permissions", false),
                reportKeys(config),
                new Vault(config.getBoolean("vault.enabled", true), config.getBoolean("vault.writes", false),
                        config.getInt("vault.decoration_priority", 100)),
                config.getBoolean("placeholders", true),
                chat,
                tab);
    }

    private static Set<String> reportKeys(ConfigurationSection config) {
        if (!config.contains("report_contexts")) {
            return Set.of();
        }
        List<?> list = config.getList("report_contexts");
        if (list == null || list.size() > 32) {
            throw new IllegalArgumentException("report_contexts must list up to 32 custom keys");
        }
        Set<String> keys = new HashSet<>();
        for (Object value : list) {
            if (!(value instanceof String key) || !keys.add(ContextSet.customKey(key))) {
                throw new IllegalArgumentException("report_contexts must list distinct custom keys");
            }
        }
        return Set.copyOf(keys);
    }

    /** The explicit setting takes precedence over the process environment. */
    private static String setting(
            ConfigurationSection config, String path, Function<String, String> variables, String variable) {
        String value = optional(config, path);
        if (value == null) {
            value = variable(variables, variable);
        }
        if (value == null) {
            throw new IllegalArgumentException(path + " is required in config.yml (or " + variable + ")");
        }
        return value;
    }

    private static String variable(Function<String, String> variables, String name) {
        String value = variables.apply(name);
        return value == null || value.isBlank() ? null : value;
    }

    private static String optional(ConfigurationSection config, String path) {
        String value = config.getString(path);
        return value == null || value.isBlank() ? null : value;
    }
}
