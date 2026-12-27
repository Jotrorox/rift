package io.github.jotrorox.rift.permissions.paper;

import io.github.jotrorox.rift.permissions.Node;
import io.github.jotrorox.rift.permissions.client.Protocol.PermissionDefault;
import io.github.jotrorox.rift.permissions.client.Protocol.RegisteredPermission;
import java.nio.charset.StandardCharsets;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import org.bukkit.permissions.Permission;
import org.bukkit.plugin.Plugin;

/** Collects the permissions every loaded plugin declares, for {@code rift.perms.register}. */
final class PermissionRegistrar {
    private PermissionRegistrar() {}

    static String label(String value, int limit) {
        if (value == null || value.isBlank()) return null;
        byte[] bytes = value.replaceAll("\\p{Cntrl}", " ").getBytes(StandardCharsets.UTF_8);
        int length = Math.min(bytes.length, limit);
        while (length < bytes.length && length > 0 && (bytes[length] & 0xc0) == 0x80) length--;
        return new String(bytes, 0, length, StandardCharsets.UTF_8);
    }

    static List<RegisteredPermission> collect(Plugin[] plugins) {
        Map<String, RegisteredPermission> byNode = new LinkedHashMap<>();
        for (Plugin plugin : plugins) {
            for (Permission permission : plugin.getPluginMeta().getPermissions()) {
                String node;
                try {
                    node = Node.normalizePattern(permission.getName());
                } catch (IllegalArgumentException e) {
                    continue; // Rift cannot store it, so there is nothing to describe.
                }
                if (byNode.size() == 4096) return List.copyOf(byNode.values());
                byNode.putIfAbsent(node, new RegisteredPermission(node,
                        label(permission.getDescription(), 256),
                        switch (permission.getDefault()) {
                            case TRUE -> PermissionDefault.TRUE;
                            case FALSE -> PermissionDefault.FALSE;
                            case OP -> PermissionDefault.OP;
                            case NOT_OP -> PermissionDefault.NOT_OP;
                        },
                        label(plugin.getName(), 64)));
            }
        }
        return List.copyOf(byNode.values());
    }
}
