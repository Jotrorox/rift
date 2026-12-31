package io.github.jotrorox.rift.network.client;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.github.jotrorox.rift.network.NetworkPlayer;
import io.github.jotrorox.rift.network.ServerInfo;
import io.github.jotrorox.rift.network.ServerState;
import io.github.jotrorox.rift.messaging.Json;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.OptionalInt;
import java.util.UUID;
import org.junit.jupiter.api.Test;

class WireTest {
    @Test
    void serversCarryGroupStateAndLimits() {
        List<ServerInfo> servers = NetworkCodec.servers(Json.parse("""
                [{"name":"lobby-1","group":"lobby","state":"running","service_state":"LOBBY","properties":{"map":"A"},
                   "players":50,"max_players":50,"self_draining":false,"operator_draining":false},
                 {"name":"survival","group":null,"state":"draining","players":3,"max_players":0,
                   "self_draining":true,"operator_draining":false},
                 {"name":"later","group":null,"state":"hibernating","players":0,"max_players":0,
                   "self_draining":false,"operator_draining":false,"extra":true}]"""));
        assertEquals(
                new ServerInfo(
                        "lobby-1",
                        Optional.of("lobby"),
                        ServerState.RUNNING,
                        Optional.of("LOBBY"), Map.of("map", "A"),
                        50,
                        OptionalInt.of(50), false, false),
                servers.get(0));
        assertTrue(servers.get(0).acceptsPlayers());
        assertTrue(servers.get(0).isFull());
        assertEquals(
                new ServerInfo(
                        "survival",
                        Optional.empty(),
                        ServerState.DRAINING,
                        Optional.empty(), Map.of(),
                        3,
                        OptionalInt.empty(), true, false),
                servers.get(1));
        assertFalse(servers.get(1).acceptsPlayers());
        assertFalse(servers.get(1).isFull());
        // A state from a newer proxy does not break the list.
        assertEquals(ServerState.UNKNOWN, servers.get(2).state());
    }

    @Test
    void playersUseTheProtocolsUuidForm() {
        UUID uuid = UUID.fromString("f47ac10b-58cc-4372-a567-0e02b2c3d479");
        assertEquals("f47ac10b58cc4372a5670e02b2c3d479", NetworkCodec.hex(uuid));
        Optional<NetworkPlayer> player = NetworkCodec.optionalPlayer(Json.parse("""
                {"connection_id":7,"uuid":"f47ac10b58cc4372a5670e02b2c3d479","name":"Alice","server":"lobby-1",
                 "protocol":774,"peer":"alpha","listed":false,"visible_to":"staff.see","locale":"de_de"}"""));
        assertEquals(Optional.of(new NetworkPlayer(uuid, "Alice", "lobby-1", Optional.of("alpha"), 774,
                false, Optional.of("staff.see"), 7, Optional.of("de_de"))), player);
        UUID viewer = UUID.randomUUID();
        assertTrue(player.orElseThrow().isVisibleTo(uuid, key -> false));
        assertFalse(player.orElseThrow().isVisibleTo(viewer, key -> false));
        assertTrue(player.orElseThrow().isVisibleTo(viewer, "staff.see"::equals));
        assertFalse(new NetworkPlayer(uuid, "Alice", "server", Optional.empty(), 774, false, Optional.empty(),
                7, Optional.empty())
                .isVisibleTo(viewer, key -> true));
        assertEquals(uuid, NetworkCodec.uuid(uuid.toString()));
        assertEquals(Optional.empty(), NetworkCodec.optionalPlayer(Json.parse("null")));
    }

    @Test
    void malformedRepliesAreRefused() {
        assertThrows(IllegalArgumentException.class, () -> NetworkCodec.servers(Json.parse("{}")));
        assertThrows(IllegalArgumentException.class, () -> NetworkCodec.servers(Json.parse("[{\"name\":\"x\"}]")));
        assertThrows(IllegalArgumentException.class, () -> NetworkCodec.bool(Json.parse("1")));
        assertThrows(
                IllegalArgumentException.class,
                () -> NetworkCodec.players(Json.parse("[{\"uuid\":\"nope\",\"name\":\"A\",\"server\":\"s\"}]")));
    }
}
