package io.github.jotrorox.rift.control;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertInstanceOf;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.messaging.Message;
import io.github.jotrorox.rift.messaging.MessagingClient;
import java.math.BigInteger;
import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import org.junit.jupiter.api.Test;

class RiftEventsTest {
    private static Json.Obj event(String payload) {
        return Json.object(Json.parse(payload));
    }

    private static Optional<RiftEvents.Event> parse(String subject, String body) {
        return RiftEvents.parse(new Message(subject, null, body.getBytes(StandardCharsets.UTF_8)));
    }

    @Test
    void wildcardFeedDecodesSessionAndVisibilityChanges() {
        var changed = assertInstanceOf(RiftEvents.Player.class, parse(RiftEvents.PLAYERS, """
                {"event":"visibility","uuid":"12345678-9abc-4def-b012-3456789abcde","name":"Builder","server":"games",
                 "connection_id":9007199254740991,"visible_to":"admin.see","previous_visible_to":"staff.see"}
                """).orElseThrow());
        assertEquals(RiftEvents.Kind.VISIBILITY, changed.kind());
        assertTrue(changed.hidden());
        assertEquals(9_007_199_254_740_991L, changed.connectionId());
        assertTrue(changed.previous().isEmpty());
        assertEquals("staff.see", changed.previousVisibleTo().orElseThrow());
        var moved = assertInstanceOf(RiftEvents.Player.class, parse(RiftEvents.PLAYERS, """
                {"event":"switch","uuid":"123456789abc4defb0123456789abcde","name":"Builder","server":"games",
                 "connection_id":15,"visible_to":null,"previous":"lobby"}
                """).orElseThrow());
        assertEquals(changed.uuid(), moved.uuid());
        assertEquals("lobby", moved.previous().orElseThrow());
        assertTrue(moved.visibleTo().isEmpty());
        assertTrue(parse(RiftEvents.PLAYERS, "{}").isEmpty());
        assertTrue(parse("rift.events.future", "{}").isEmpty());
        assertTrue(parse("game.chat", "opaque").isEmpty());
        assertTrue(parse(RiftEvents.RELOAD, "invalid").isEmpty());
    }

    @Test
    void wildcardFeedDispatchesLifecycleAndOperatorEvents() {
        assertEquals(Optional.of(new RiftEvents.Control("reload", false)),
                parse(RiftEvents.CONTROL, "{\"command\":\"reload\",\"ok\":false}"));
        assertTrue(assertInstanceOf(RiftEvents.Lifecycle.class,
                parse(RiftEvents.LIFECYCLE, "{\"state\":\"ready\"}").orElseThrow()).isReady());
        assertEquals(Optional.of(new RiftEvents.Reload(6)), parse(RiftEvents.RELOAD, "{\"revision\":6}"));
    }

    @Test
    void clusterCarriesUnsignedIncarnationsAndOptionalLeader() {
        var peer = assertInstanceOf(RiftEvents.Peer.class, RiftEvents.cluster(event("""
                {"event":"peer_joined","name":"west","incarnation":18446744073709551615}""")));
        assertEquals(new BigInteger("18446744073709551615"), peer.incarnation().orElseThrow());
        var removed = assertInstanceOf(RiftEvents.Peer.class, RiftEvents.cluster(event("""
                {"event":"peer_removed","name":"west"}""")));
        assertTrue(removed.incarnation().isEmpty());
        for (String invalid : List.of("-1", "3.5", "18446744073709551616")) {
            assertThrows(IllegalArgumentException.class, () -> RiftEvents.cluster(event("""
                    {"event":"peer_expired","name":"west","incarnation":%s}""".formatted(invalid))));
        }
        assertEquals(new RiftEvents.Leader(BigInteger.TEN, Optional.empty(), "east"),
                RiftEvents.cluster(event("""
                    {"event":"leader","term":10,"leader":"","peer":"east"}""")));
        assertEquals(new RiftEvents.Membership(List.of("east"), List.of("west")),
                RiftEvents.cluster(event("""
                    {"event":"membership","voters":["east"],"learners":["west"]}""")));
    }

    @Test
    void decodesBackendInstanceAndPluginEvents() {
        assertEquals(new RiftEvents.Server("game", Optional.empty(), Map.of("round", "4"), true),
                RiftEvents.server(event("""
                    {"event":"state","server":"game","state":null,"properties":{"round":"4"},"draining":true}""")));
        var instance = RiftEvents.instance(event("""
                {"event":"moved","name":"arena","group":null,"node":"west","storage":"local",
                   "address":"localhost","port":25565,"from":"east","to":"west","copied":4294967296}"""));
        assertTrue(instance.group().isEmpty());
        assertEquals(new RiftEvents.Move("east", "west", 4294967296L), instance.move().orElseThrow());
        var plugin = RiftEvents.plugin(event("""
                {"event":"failed","plugin":"arena","version":"1","restarts":4,"error":"trap"}"""));
        assertEquals("trap", plugin.error().orElseThrow());
        assertTrue(plugin.actor().isEmpty());
    }

    @Test
    void privateInboxRequiresALiteralSubject() {
        assertEquals("_INBOX.server.lobby.demo.reply", MessagingClient.privateInbox("lobby", "demo.reply"));
        for (String suffix : List.of("", ".", "a..b", "room.*", ">", "not valid", "é", "x".repeat(240))) {
            assertThrows(IllegalArgumentException.class, () -> MessagingClient.privateInbox("lobby", suffix));
        }
    }
}
