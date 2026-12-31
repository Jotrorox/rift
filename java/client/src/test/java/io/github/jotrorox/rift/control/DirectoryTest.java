package io.github.jotrorox.rift.control;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import io.github.jotrorox.rift.messaging.Json;
import java.math.BigInteger;
import java.util.List;
import java.util.stream.Collectors;
import java.util.stream.IntStream;
import org.junit.jupiter.api.Test;

class DirectoryTest {
    private static Json.Obj object(String body) {
        return Json.object(Json.parse(body));
    }

    @Test
    void fullMembershipDirectoryPreservesHighSlotNumbers() {
        String peers = IntStream.rangeClosed(2, 255).mapToObj(id -> """
                {"name":"proxy%1$d","id":%1$d,"slot":%1$d,"connected":true,"players":2,"connections":1,
                 "received":19,"sent":31,"lost":0,"role":"voter","voter":true,"witness":false,
                 "inbound":true,"outbound":true,"accepts_transfers":true,"public_address":"proxy%1$d.example:25565"}
                """.formatted(id)).collect(Collectors.joining(","));
        assertTrue(peers.length() > 65_535);
        var rows = PeerInfo.list(object("{\"peers\":[" + peers + "]}"));
        assertEquals(254, rows.size());
        assertEquals(128, rows.get(126).slot());
        assertEquals(255, rows.getLast().slot());
        assertEquals(255, rows.getLast().id());
        String names = IntStream.rangeClosed(1, 255).mapToObj(id -> "\"proxy" + id + "\"")
                .collect(Collectors.joining(","));
        var membership = (RiftEvents.Membership) RiftEvents.cluster(object(
                "{\"event\":\"membership\",\"voters\":[" + names + "],\"learners\":[]}"));
        assertEquals(255, membership.voters().size());
        assertEquals(rows.getLast().name(), membership.voters().getLast());
    }

    @Test
    void jointConsensusKeepsBothVoterListsAndExactUnsignedCounters() {
        String ids = IntStream.rangeClosed(1, 255).mapToObj(Integer::toString).collect(Collectors.joining(","));
        String cluster = """
                {"state":{"enabled":true,"leader":"proxy255","term":18446744073709551615,
                 "applied":9223372036854775808,"changing":true,"voters":[%s],"outgoing_voters":[1,128,255],
                 "ready":true,"permissions":true}}
                """;
        var state = VotingState.read(object(cluster.formatted(ids)));
        assertEquals("proxy255", state.leader().orElseThrow());
        assertEquals(new BigInteger("18446744073709551615"), state.term());
        assertEquals(new BigInteger("9223372036854775808"), state.applied());
        assertTrue(state.changing());
        assertEquals(255, state.voters().size());
        assertEquals(255L, state.voters().getLast());
        assertEquals(List.of(1L, 128L, 255L), state.outgoingVoters());
        for (String invalid : List.of("0", "256", "1.5", "4294967297")) {
            assertThrows(IllegalArgumentException.class, () -> VotingState.read(object(cluster.formatted(invalid))));
        }
    }

    @Test
    void statusKeepsIndependentCountsCursorsAndCaseInsensitiveLookups() {
        var status = ProxyStatus.read(object("""
                {"players":5,"backends":10,"maintenance":false,"draining":true,"generation":2,
                 "backend_states":[{"name":"lobby","group":null,"state":"draining",
                    "self_draining":false,"operator_draining":true,"max_players":20,"players":2}],
                 "connections":[{"connection_id":4294967296,"uuid":"00000000000000000000000000000001",
                    "name":"Alex","server":"lobby","peer":null,"locale":"en_us","protocol":774,"listed":true,
                    "visible_to":null}],
                 "connections_truncated":true,"next_offset":1,"next_backend_offset":5}
                """));
        assertEquals(5, status.players());
        assertEquals(10, status.backends());
        assertTrue(status.connectionsTruncated());
        assertEquals(1, status.nextOffset().orElseThrow());
        assertEquals(5, status.nextBackendOffset().orElseThrow());
        assertTrue(status.backend("LOBBY").orElseThrow().operatorDraining());
        var player = status.player("alex").orElseThrow();
        assertEquals(4_294_967_296L, player.connectionId());
        assertEquals("en_us", player.locale().orElseThrow());
        assertEquals(List.of(player), status.playersOn("Lobby"));
        assertThrows(IllegalArgumentException.class, () -> RiftControl.page(-1, 1));
        assertThrows(IllegalArgumentException.class, () -> RiftControl.page(1, 0));
    }

    @Test
    void hostsCarrySchedulingCapacityAndCacheState() {
        var node = NodeInfo.list(object("""
                {"nodes":[{"name":"east","state":"online","schedule":"active","schedule_result":"accepted",
                 "drained":false,"can_control":true,"instances":3,"max_instances":8,
                 "allocated_mb":12000,"memory_mb":16000,"memory_used_percent":75,
                 "planned_instances":4,"planned_memory_used_percent":82,
                 "templates":[{"name":"arena","cache":"ready"}]}]}
                """)).getFirst();
        assertTrue(node.isOnline());
        assertEquals(16000, node.memoryMb().orElseThrow());
        assertEquals(82, node.plannedMemoryUsedPercent());
        assertEquals(List.of(new NodeInfo.Template("arena", "ready")), node.templates());
    }

    @Test
    void peerCountersAndRetiredMembersAreSeparateFromHosts() {
        var peer = PeerInfo.list(object("""
                {"peers":[{"name":"proxy","id":5,"slot":5,"connected":true,"players":3,"connections":8,
                 "received":4294967296,"sent":7,
                 "lost":4,"role":"voter","voter":true,"witness":false,"inbound":true,"outbound":false,
                 "accepts_transfers":false,"public_address":""}]}
                """)).getFirst();
        assertEquals(4_294_967_296L, peer.received());
        assertEquals(8, peer.connections());
        assertTrue(peer.publicAddress().isEmpty());
        assertFalse(peer.acceptsTransfers());
        var members = ClusterMember.list(object("""
                {"members":[{"name":"old","address":"localhost:7000","id":4,"slot":4,"role":"removed",
                 "initial_voter":true,"voter":false,"witness":false},
                 {"name":"new","address":"localhost:7000","id":5,"slot":5,"role":"learner",
                 "initial_voter":false,"voter":false,"witness":true,"matched":18,"lag":2}]}
                """));
        assertEquals(members.getFirst().address(), members.getLast().address());
        assertEquals(5, members.getLast().slot());
        assertEquals(peer.id(), members.getLast().id());
        assertTrue(members.getFirst().lag().isEmpty());
        assertEquals(2, members.getLast().lag().orElseThrow());
    }

    @Test
    void individualPluginStatusCarriesGrantsAndJobs() {
        var plugin = PluginInfo.read(object("""
                {"name":"quests","version":"2","engine":"lua","mode":"persistent","status":"running",
                 "running":true,"background":true,"worker_running":true,"callbacks":123,"failures":1,
                 "jobs":10,"jobs_pending":4,"job_errors":2,"restart":"always","restartable":true,
                 "restarts":1,"retry_ms":0,"last_error":null,"hooks":["on_join"],"commands":["quest"],
                 "capabilities":{"allow":["players"],"ffi":false,"native_modules":false,
                 "data":true,"config":true,"network":false},"hot_reload":true}
                """));
        assertEquals(4, plugin.jobsPending());
        assertTrue(plugin.lastError().isEmpty());
        var details = plugin.details().orElseThrow();
        assertTrue(details.hotReload());
        assertFalse(details.network());
        assertEquals(List.of("players"), details.grants());
        assertEquals(List.of("quest"), details.commands());
    }

    @Test
    void titleCanOmitEitherLineButNotBoth() {
        var component = object("{\"text\":\"Hello\"}");
        var fields = RiftPlayers.titleFields(Json.Num.of(22), null, component, new RiftPlayers.Timing(10, 70, 20));
        assertEquals(22, Json.number(fields.get("connection_id")));
        assertFalse(fields.containsKey("target"));
        assertFalse(fields.containsKey("title"));
        assertEquals(component, fields.get("subtitle"));
        assertEquals(10, Json.number(fields.get("fade_in")));
        assertThrows(IllegalArgumentException.class, () -> new RiftPlayers.Timing(5, 1201, 0));
        assertThrows(IllegalArgumentException.class,
                () -> RiftPlayers.titleFields(new Json.Str("Alex"), null, null, null));
    }
}
