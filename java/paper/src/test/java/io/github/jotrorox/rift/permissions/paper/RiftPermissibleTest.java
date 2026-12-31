package io.github.jotrorox.rift.permissions.paper;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.github.jotrorox.rift.permissions.CompiledSubject;
import io.github.jotrorox.rift.permissions.CompiledSubject.Entry;
import io.github.jotrorox.rift.permissions.CompiledSubject.EntryKind;
import io.github.jotrorox.rift.permissions.ContextSet;
import io.github.jotrorox.rift.permissions.Contexts;
import io.github.jotrorox.rift.permissions.Resolver;
import io.github.jotrorox.rift.permissions.RiftPermissions;
import java.lang.reflect.Proxy;
import java.util.List;
import java.util.Optional;
import java.util.OptionalLong;
import java.util.Map;
import java.util.stream.Collectors;
import org.bukkit.Bukkit;
import org.bukkit.GameMode;
import org.bukkit.permissions.Permission;
import org.bukkit.permissions.PermissionAttachment;
import org.bukkit.permissions.PermissionAttachmentInfo;
import org.bukkit.permissions.PermissionDefault;
import org.bukkit.plugin.Plugin;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.mockbukkit.mockbukkit.MockBukkit;
import org.mockbukkit.mockbukkit.ServerMock;
import org.mockbukkit.mockbukkit.entity.PlayerMock;

class RiftPermissibleTest {
    private ServerMock server;
    private Plugin plugin;
    private PlayerMock player;
    private RiftPermissible permissible;

    @BeforeEach
    void setUp() {
        server = MockBukkit.mock();
        plugin = MockBukkit.createMockPlugin();
        player = server.addPlayer();
        var empty = ContextSet.empty();
        var creative = ContextSet.of("gamemode", "creative");
        var subject = new CompiledSubject(1, player.getUniqueId(), "default", List.of(
                new Entry(EntryKind.GROUP, "default", true, empty, 1, OptionalLong.empty()),
                new Entry(EntryKind.PERMISSION, "essentials.*", true, empty, 1, OptionalLong.empty()),
                new Entry(EntryKind.PERMISSION, "essentials.nuke", false, empty, 1, OptionalLong.empty()),
                new Entry(EntryKind.PERMISSION, "worldedit.wand", true, creative, 1, OptionalLong.empty())
        ), List.of(), List.of(), List.of());
        // The real resolver runs in current Bukkit contexts, without a network dependency.
        ClassLoader loader = getClass().getClassLoader();
        Contexts contexts = (Contexts) Proxy.newProxyInstance(loader, new Class<?>[]{Contexts.class},
                (self, method, args) -> switch (method.getName()) {
                    case "of" -> ContextSet.of("gamemode", player.getGameMode().name());
                    default -> throw new AssertionError(method);
                });
        RiftPermissions perms = (RiftPermissions) Proxy.newProxyInstance(loader, new Class<?>[]{RiftPermissions.class},
                (self, method, args) -> switch (method.getName()) {
                    case "contexts" -> contexts;
                    case "compiled" -> Optional.of(subject);
                    case "check" -> Resolver.check(subject, (String) args[1], (ContextSet) args[2], 100);
                    default -> throw new AssertionError(method);
                });
        permissible = new RiftPermissible(player, perms);
    }

    @AfterEach
    void tearDown() {
        MockBukkit.unmock();
    }

    @Test
    void answersFromTheReplicaInCurrentContexts() {
        assertTrue(permissible.hasPermission("essentials.fly"));
        assertTrue(permissible.hasPermission("Essentials.Fly"), "nodes are case-insensitive");
        assertFalse(permissible.hasPermission("essentials.nuke"));
        assertTrue(permissible.isPermissionSet("essentials.nuke"));
        assertTrue(permissible.hasPermission("group.default"));
        assertFalse(permissible.hasPermission("worldedit.wand"));
        player.setGameMode(GameMode.CREATIVE);
        assertTrue(permissible.hasPermission("worldedit.wand"));
    }

    @Test
    void undefinedFallsBackToRegisteredDefaultsThenOp() {
        Permission everyone = new Permission("kits.starter", PermissionDefault.TRUE);
        Bukkit.getPluginManager().addPermission(everyone);
        assertFalse(permissible.isPermissionSet("kits.starter"));
        assertTrue(permissible.hasPermission("kits.starter"));
        assertTrue(permissible.hasPermission(everyone));
        assertFalse(permissible.hasPermission("unregistered.node"));
        player.setOp(true);
        assertTrue(permissible.hasPermission("unregistered.node"), "Bukkit's default for unknown nodes is op");
    }

    @Test
    void attachmentsWinAndExpandChildren() {
        Permission parent = new Permission("kit.all", PermissionDefault.FALSE, Map.of("kit.a", true, "kit.b", false));
        Bukkit.getPluginManager().addPermission(parent);
        PermissionAttachment attachment = permissible.addAttachment(plugin, "essentials.nuke", true);
        attachment.setPermission("kit.all", true);
        assertTrue(permissible.hasPermission("essentials.nuke"), "attachments are consulted first");
        assertTrue(permissible.hasPermission("kit.a"));
        assertFalse(permissible.hasPermission("kit.b"));
        attachment.remove();
        assertFalse(permissible.hasPermission("essentials.nuke"));
        assertFalse(permissible.hasPermission("kit.a"));
    }

    @Test
    void cyclicChildrenCannotRecurseForever() {
        Bukkit.getPluginManager().addPermission(new Permission("cyclic", PermissionDefault.FALSE, Map.of("cyclic", false)));
        permissible.addAttachment(plugin, "cyclic", true);
        assertTrue(permissible.hasPermission("cyclic"));
    }

    @Test
    void effectivePermissionsAreMaterialised() {
        permissible.addAttachment(plugin, "plugin.temp", true);
        Map<String, Boolean> effective = permissible.getEffectivePermissions().stream()
                .collect(Collectors.toMap(PermissionAttachmentInfo::getPermission, PermissionAttachmentInfo::getValue));
        assertEquals(Map.of("essentials.*", true, "essentials.nuke", false, "group.default", true, "plugin.temp", true),
                effective);
    }
}
