package io.github.jotrorox.rift.permissions.paper;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.github.jotrorox.rift.permissions.client.OfflinePolicy;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;
import java.util.Set;
import org.bukkit.configuration.file.YamlConfiguration;
import org.junit.jupiter.api.Test;

/** One template configuration for every instance: what is unset comes from Rift's variables. */
class PaperConfigTest {
    private static final Path FOLDER = Path.of("/srv/lobby-3/plugins/RiftPerms");
    private static final Map<String, String> RIFT = Map.of(
            "RIFT_SERVER_NAME", "lobby-3",
            "RIFT_SERVER_GROUP", "lobby",
            "RIFT_BUS_ADDRESS", "10.0.0.2:7443",
            "RIFT_BUS_SERVER_NAME", "rift.internal",
            "RIFT_BUS_CERT", "/srv/lobby-3/rift-bus.pem",
            "RIFT_BUS_TOKEN", "ri1.lobby-3.1.x");

    @Test
    void aTemplateWithoutConnectionSettingsUsesRiftsVariables() throws Exception {
        YamlConfiguration yaml = new YamlConfiguration();
        yaml.loadFromString("offline_policy: deny\n");
        PaperConfig config = PaperConfig.load(yaml, FOLDER, RIFT::get);
        assertEquals("lobby-3", config.server());
        assertEquals("lobby", config.group());
        assertEquals("10.0.0.2", config.host());
        assertEquals(7443, config.port());
        assertEquals("rift.internal", config.serverName());
        assertEquals(Path.of("/srv/lobby-3/rift-bus.pem"), config.certificate());
        assertEquals("RIFT_BUS_TOKEN", config.tokenEnv());
    }

    @Test
    void configuredSettingsWinAndMissingOnesAreNamed() throws Exception {
        YamlConfiguration yaml = new YamlConfiguration();
        yaml.loadFromString("server: survival-1\nbus:\n  address: 127.0.0.1:4222\n"
                + "  certificate: messaging-cert.pem\n  token_env: RIFT_PERMS_TOKEN\n");
        PaperConfig config = PaperConfig.load(yaml, FOLDER, RIFT::get);
        assertEquals("survival-1", config.server());
        assertEquals(4222, config.port());
        assertEquals(FOLDER.resolve("messaging-cert.pem"), config.certificate());
        assertEquals("RIFT_PERMS_TOKEN", config.tokenEnv());
        // The certificate name falls back to Rift's, then to the host.
        assertEquals("rift.internal", config.serverName());
        assertEquals("127.0.0.1", PaperConfig.load(yaml, FOLDER, name -> null).serverName());
        assertNull(PaperConfig.load(yaml, FOLDER, name -> null).group());
        IllegalArgumentException missing = assertThrows(IllegalArgumentException.class,
                () -> PaperConfig.load(new YamlConfiguration(), FOLDER, name -> null));
        assertTrue(missing.getMessage().contains("RIFT_BUS_ADDRESS"), missing.getMessage());
    }

    @Test
    void offlinePoliciesAndAlternatePeersResolveInThePluginFolder() throws Exception {
        YamlConfiguration yaml = new YamlConfiguration();
        yaml.loadFromString("""
                bus:
                  address: "one:7443, two:7443"
                register_permissions: true
                offline_policy: last_snapshot
                snapshot_file: data/subjects.json
                """);
        PaperConfig config = PaperConfig.load(yaml, FOLDER, RIFT::get);
        assertEquals("one", config.host());
        assertEquals(List.of(new PaperConfig.Address("two", 7443)), config.peers());
        assertTrue(config.registerPermissions());
        assertEquals(OfflinePolicy.lastSnapshot(FOLDER.resolve("data/subjects.json")), config.offlinePolicy());
        yaml.loadFromString("offline_policy: fallback_file");
        config = PaperConfig.load(yaml, FOLDER, RIFT::get);
        assertFalse(config.registerPermissions());
        assertEquals(OfflinePolicy.fallbackFile(FOLDER.resolve("fallback.json")), config.offlinePolicy());
        yaml.loadFromString("offline_policy: ignore");
        assertThrows(IllegalArgumentException.class, () -> PaperConfig.load(yaml, FOLDER, RIFT::get));
    }

    @Test
    void registryLabelsUseUtf8ByteLimits() {
        assertNull(PermissionRegistrar.label("   ", 64));
        assertEquals("a b", PermissionRegistrar.label("a\nb", 3));
        assertEquals("a", PermissionRegistrar.label("a🌊b", 4));
        assertEquals("a🌊", PermissionRegistrar.label("a🌊b", 5));
    }

    @Test
    void onlyExplicitCustomKeysCanLeaveTheServer() throws Exception {
        YamlConfiguration yaml = new YamlConfiguration();
        assertTrue(PaperConfig.load(yaml, FOLDER, RIFT::get).reportContexts().isEmpty());
        yaml.loadFromString("report_contexts: [Region, tag]");
        assertEquals(Set.of("region", "tag"), PaperConfig.load(yaml, FOLDER, RIFT::get).reportContexts());
        for (String invalid : new String[] {"[World]", "[region, REGION]", "[2]", "tag", "['bad key']"}) {
            yaml.loadFromString("report_contexts: " + invalid);
            assertThrows(IllegalArgumentException.class, () -> PaperConfig.load(yaml, FOLDER, RIFT::get));
        }
    }

    @Test
    void chatAndTabStayOffUntilEnabled() throws Exception {
        YamlConfiguration yaml = new YamlConfiguration();
        PaperConfig absent = PaperConfig.load(yaml, FOLDER, RIFT::get);
        assertFalse(absent.chat().enabled());
        assertFalse(absent.tab().enabled());

        // A section without "enabled" is still off, and a broken format is not looked at.
        yaml.loadFromString("chat:\n  format: '{name}'\ntab:\n  sort: true\n");
        PaperConfig off = PaperConfig.load(yaml, FOLDER, RIFT::get);
        assertFalse(off.chat().enabled());
        assertFalse(off.tab().enabled());

        yaml.loadFromString("chat:\n  enabled: true\ntab:\n  enabled: true\n");
        PaperConfig defaults = PaperConfig.load(yaml, FOLDER, RIFT::get);
        assertEquals(new PaperConfig.Chat(true, "{prefix}{name}{suffix}&7: &r{message}"), defaults.chat());
        assertEquals(new PaperConfig.Tab(true, "{prefix}{name}{suffix}", true), defaults.tab());

        yaml.loadFromString("chat:\n  enabled: true\n  format: '{display_name} > {message}'\n"
                + "tab:\n  enabled: true\n  format: ''\n  sort: false\n");
        PaperConfig custom = PaperConfig.load(yaml, FOLDER, RIFT::get);
        assertEquals("{display_name} > {message}", custom.chat().format());
        assertEquals(new PaperConfig.Tab(true, "", false), custom.tab());

        yaml.loadFromString("chat:\n  enabled: true\n  format: '{name}: hello'\n");
        IllegalArgumentException format = assertThrows(IllegalArgumentException.class,
                () -> PaperConfig.load(yaml, FOLDER, RIFT::get));
        assertTrue(format.getMessage().contains("{message}"), format.getMessage());
    }

    @Test
    void theShippedConfigurationLeavesChatAndTabOff() throws Exception {
        YamlConfiguration yaml = new YamlConfiguration();
        try (java.io.InputStream in = PaperConfig.class.getResourceAsStream("/config.yml")) {
            yaml.loadFromString(new String(in.readAllBytes(), java.nio.charset.StandardCharsets.UTF_8));
        }
        PaperConfig shipped = PaperConfig.load(yaml, FOLDER, RIFT::get);
        assertEquals(new PaperConfig.Chat(false, PaperConfig.Chat.DEFAULT_FORMAT), shipped.chat());
        assertEquals(new PaperConfig.Tab(false, PaperConfig.Tab.DEFAULT_FORMAT, true), shipped.tab());
    }
}
