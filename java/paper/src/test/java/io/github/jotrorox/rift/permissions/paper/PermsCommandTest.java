package io.github.jotrorox.rift.permissions.paper;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.github.jotrorox.rift.permissions.CommandReply;
import io.github.jotrorox.rift.permissions.PermissionTimeoutException;
import io.github.jotrorox.rift.permissions.test.MockBukkitPermissions;
import java.util.List;
import java.util.concurrent.CompletionException;
import net.kyori.adventure.text.format.NamedTextColor;
import net.kyori.adventure.text.serializer.plain.PlainTextComponentSerializer;
import org.bukkit.permissions.Permission;
import org.junit.jupiter.api.Test;
import org.mockbukkit.mockbukkit.MockBukkit;

class PermsCommandTest {
    @Test
    void renderComponentsAndWarnAboutUncertainWrites() {
        var rich = PermsCommand.message(new CommandReply(true, 7, "plain",
                "{\"text\":\"rich\",\"color\":\"gold\",\"extra\":[{\"text\":\" detail\"}]}"), null);
        var plain = PlainTextComponentSerializer.plainText();
        assertEquals("rich detail", plain.serialize(rich));
        assertEquals(NamedTextColor.GOLD, rich.color());
        var fallback = PermsCommand.message(new CommandReply(false, 7, "build.place", "{"), null);
        assertEquals("build.place", plain.serialize(fallback));
        assertEquals(NamedTextColor.RED, fallback.color());
        var timeout = PermsCommand.message(null, new CompletionException(new PermissionTimeoutException("slow")));
        assertEquals(NamedTextColor.RED, timeout.color());
        assertTrue(plain.serialize(timeout).contains("may still apply"));
        assertTrue(plain.serialize(timeout).contains("before retrying"));
    }

    @Test
    void restrictSuggestionsByVerbVisibilityAndArgumentPosition() {
        var server = MockBukkit.mock();
        try {
            var plugin = MockBukkit.createMockPlugin();
            var staff = server.addPlayer("Moderator");
            var guest = server.addPlayer("Bob");
            var hidden = server.addPlayer("Boris");
            staff.hidePlayer(plugin, hidden);
            server.getPluginManager().addPermission(new Permission("build.place"));
            var permissions = MockBukkitPermissions.builder("lobby")
                    .group("builders", group -> group.weight(7))
                    .user(staff.getUniqueId(), user -> user.permission("rift.perms.check", true)
                            .permission("rift.perms.user.parent.add", true)
                            .permission("rift.perms.user.permission.set", true))
                    .build();
            var command = new PermsCommand(plugin, permissions);
            assertTrue(command.onTabComplete(guest, null, "rp", new String[]{""}).isEmpty());
            assertEquals(List.of("check", "user"), command.onTabComplete(staff, null, "rp", new String[]{""}));
            assertEquals(List.of("Bob"), command.onTabComplete(staff, null, "rp", new String[]{"check", "bo"}));
            assertEquals(List.of("build.place"),
                    command.onTabComplete(staff, null, "rp", new String[]{"check", "Bob", "Bui"}));
            assertTrue(command.onTabComplete(staff, null, "rp", new String[]{"group", ""}).isEmpty());
            assertEquals(List.of("set"),
                    command.onTabComplete(staff, null, "rp", new String[]{"user", "Bob", "permission", ""}));
            assertEquals(List.of("false"),
                    command.onTabComplete(staff, null, "rp", new String[]{"user", "Bob", "permission", "set", "a", "f"}));
            assertEquals(List.of("builders"),
                    command.onTabComplete(staff, null, "rp", new String[]{"user", "Bob", "parent", "add", "B"}));
            assertFalse(command.onTabComplete(server.getConsoleSender(), null, "rp", new String[]{""}).contains("import"));
        } finally {
            MockBukkit.unmock();
        }
    }
}
