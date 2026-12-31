package io.github.jotrorox.rift;

import io.github.jotrorox.rift.control.RiftControl;
import io.github.jotrorox.rift.control.RiftEvents;
import io.github.jotrorox.rift.control.RiftPlayers;
import io.github.jotrorox.rift.messaging.MessagingClient;
import io.github.jotrorox.rift.network.client.NetworkClient;
import io.github.jotrorox.rift.permissions.Change;
import io.github.jotrorox.rift.permissions.Filter;
import io.github.jotrorox.rift.permissions.Node;
import io.github.jotrorox.rift.permissions.NodeKind;
import io.github.jotrorox.rift.permissions.Patch;
import io.github.jotrorox.rift.permissions.PermissionException;
import io.github.jotrorox.rift.permissions.SubjectRef;
import io.github.jotrorox.rift.permissions.client.PermissionsClient;
import java.util.List;
import java.util.Map;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionException;
import java.util.concurrent.TimeUnit;

/** Exercises operator grants on a separate connection from any managed backend. */
@SuppressWarnings("try")
public final class ControlProbe {
    private ControlProbe() {}

    private static void check(boolean value, String test) {
        if (!value) throw new AssertionError(test);
    }

    private static void mutations(MessagingClient bus) {
        try (var permissions = PermissionsClient.builder().messaging(bus).server("lobby").build()) {
            UUID id = UUID.randomUUID();
            var user = permissions.user(id);
            var group = permissions.group("apprentice");
            var track = permissions.track("builders");
            var grant = Node.permission("build.use", true).context("world", "spawn");
            var setup = Change.batch(new Change.CreateGroup("apprentice", 2, "Apprentice"),
                    Change.setNode(SubjectRef.group("apprentice"), grant),
                    new Change.SetTrack("builders", List.of("default", "apprentice")));
            var dryRun = permissions.preview(null, setup).join();
            check(dryRun.count() >= 3 && permissions.fetchGroup("apprentice").join().isEmpty(), "preview");
            var created = permissions.apply(setup).join();
            check(created.ops() == dryRun.count() && created.changedGroups().contains("apprentice"), "batch");
            try {
                permissions.apply(Change.batch(new Change.SetWeight("apprentice", 13),
                        new Change.CreateGroup("apprentice", 0, null))).join();
                throw new AssertionError("duplicate group accepted");
            } catch (CompletionException refusal) {
                check(refusal.getCause() instanceof PermissionException, "mutation refusal");
                check(permissions.hello().join().revision() == created.revision(), "failed batch committed");
            }
            group.setWeight(10).join();
            group.setDisplayName("New builder").join();
            group.setPrefix(10, "[A] ").join();
            group.setSuffix(10, " [A]").join();
            group.setMeta("zone", "east").join();
            track.promote(id).join();
            user.setPrimaryGroup("apprentice").join();
            var profile = permissions.load(id).join();
            check(profile.primaryGroup().equals("apprentice") && !profile.prefix().isEmpty()
                    && !profile.suffix().isEmpty() && !profile.meta().isEmpty(), "ranked group decorations");
            var filter = Filter.kind(NodeKind.PERMISSION).groups().keyLike("build.%");
            check(permissions.apply(Change.bulk(filter, Patch.value(false))).join().ops() == 1, "bulk");
            check(permissions.fetchGroup("apprentice").join().orElseThrow().entries().stream()
                    .anyMatch(entry -> entry.key().equals("build.use") && !entry.value()), "bulk result");
            group.unset(grant).join();
            user.setPrimaryGroup(null).join();
            track.demote(id).join();
            user.set(Node.permission("scratch", true)).join();
            check(user.clear().join().ops() > 0, "clear subject");
            track.delete().join();
            group.delete().join();
            check(permissions.fetchGroup("apprentice").join().isEmpty(), "group removed");
        }
    }

    private static void managed(MessagingClient bus, RiftControl control) throws Exception {
        var hosts = control.nodes().join();
        check(hosts.size() == 1 && hosts.getFirst().isOnline(), "managed host");
        var lobby = control.status().join().backend("lobby").orElseThrow();
        check(lobby.serviceState().orElseThrow().equals("LIVE"), "backend state");
        var created = new CompletableFuture<RiftEvents.Instance>();
        var removed = new CompletableFuture<RiftEvents.Instance>();
        try (var subscription = RiftEvents.instances(bus, event -> {
            if (event.event().equals("created")) created.complete(event);
            if (event.event().equals("removed")) removed.complete(event);
        }).join()) {
            control.create("spare").join();
            var entry = created.get(5, TimeUnit.SECONDS);
            check(entry.name().equals("spare") && entry.group().orElseThrow().equals("spare")
                    && entry.port() > 0 && entry.move().isEmpty(), "instance creation");
            control.remove(entry.name()).join();
            var retired = removed.get(5, TimeUnit.SECONDS);
            check(retired.name().equals(entry.name()) && retired.port() == entry.port(), "instance removal");
        }
    }

    private static void plugin(MessagingClient bus, RiftControl control) throws Exception {
        var plugins = control.components().join();
        check(plugins.size() == 1 && plugins.getFirst().details().isEmpty(), "component summary");
        var guard = control.pluginStatus("guard").join();
        check(guard.running() && guard.restartable() && guard.details().isPresent(), "component details");
        var request = new CompletableFuture<RiftEvents.Plugin>();
        var restarted = new CompletableFuture<RiftEvents.Plugin>();
        try (var subscription = RiftEvents.plugins(bus, event -> {
            if (event.event().equals("restart_requested")) request.complete(event);
            if (event.event().equals("started")) restarted.complete(event);
        }).join()) {
            check(control.restartPlugin("guard").join(), "restart request");
            check(request.get(5, TimeUnit.SECONDS).actor().orElseThrow().equals("service"), "restart actor");
            var done = restarted.get(10, TimeUnit.SECONDS);
            check(done.plugin().equals("guard") && done.restarts() > guard.restarts(), "restart notification");
            check(!control.pluginLogs("guard").join().isEmpty(), "component log");
        }
    }

    private static void cluster(MessagingClient bus, RiftControl control, String target) throws Exception {
        var peers = control.peers().join();
        check(peers.size() == 2 && peers.stream().allMatch(p -> p.connected() && p.voter()), "proxy peers");
        var ledger = control.members().join();
        check(ledger.size() == 3 && ledger.stream().allMatch(m -> m.initialVoter() && m.voter()), "voters");
        var state = control.votingState().join();
        check(state.enabled() && state.leader().isPresent() && !state.changing() && state.outgoingVoters().isEmpty()
                && state.voters().size() == ledger.size() && ledger.stream().allMatch(m -> state.voters().contains(m.id())),
                "voting state");
        var elected = new CompletableFuture<RiftEvents.Leader>();
        try (var subscription = RiftEvents.cluster(bus, event -> {
            if (event instanceof RiftEvents.Leader leader && leader.leader().filter(target::equals).isPresent()) {
                elected.complete(leader);
            }
        }).join()) {
            check(control.transferLeadership(target).join(), "leadership request");
            var leader = elected.get(15, TimeUnit.SECONDS);
            check(leader.term().signum() > 0 && !leader.peer().equals(target), "leadership event");
        }
    }

    private static void directory(MessagingClient bus, RiftControl control, int slots, long session) {
        var peers = control.peers().join();
        var ledger = control.members().join();
        check(peers.size() == slots - 1 && ledger.size() == slots, "incomplete cluster directory");
        var state = control.votingState().join();
        check(state.voters().equals(List.of(slots - 1L, (long) slots)) && state.outgoingVoters().isEmpty(),
                "high voter IDs");
        var peer = peers.stream().filter(p -> p.slot() == slots).findFirst().orElseThrow();
        var member = ledger.getLast();
        check(peer.connected() && peer.voter() && member.voter() && peer.players() == 1 && peer.id() == slots
                && member.id() == slots && member.slot() == slots && member.name().equals(peer.name()), "highest slot");
        var network = NetworkClient.builder().messaging(bus).fromEnvironment().build();
        var player = network.player(session).join().orElseThrow();
        check(player.peer().orElseThrow().equals(peer.name()) && player.connectionId() == session
                && network.players("lobby").join().equals(List.of(player)), "remote player");
        check(control.status().join().player("Builder").orElseThrow().equals(player), "remote status");
        var players = new RiftPlayers(bus);
        check(players.get(session).join().orElseThrow().equals(player)
                && players.message(session, "java.directory").join(), "remote message");
    }

    private static void report(MessagingClient bus, long session) throws Exception {
        var network = NetworkClient.builder().messaging(bus).fromEnvironment().build();
        var player = network.player(session).join().orElseThrow();
        check(player.server().equals(network.localServer()), "report owner");
        var update = new CompletableFuture<RiftEvents.Server>();
        try (var subscription = RiftEvents.servers(bus, update::complete).join()) {
            var properties = Map.of("peer", player.peer().orElseThrow());
            check(network.reportState("FULL", properties, true).join().selfDraining(), "self drain");
            check(update.get(5, TimeUnit.SECONDS).properties().equals(properties), "server event");
            var row = network.servers("lobby").join().getFirst();
            check(row.properties().equals(properties) && row.selfDraining() && row.players() == 1, "server status");
            check(!network.reportState(null, Map.of(), false).join().draining(), "clear drain");
        }
    }

    public static void main(String[] args) throws Exception {
        try (var bus = MessagingClient.builder().fromEnvironment().build()) {
            bus.connected().get(15, TimeUnit.SECONDS);
            var control = new RiftControl(bus);
            switch (args[0]) {
                case "managed" -> {
                    managed(bus, control);
                    mutations(bus);
                    if (args.length > 1) plugin(bus, control);
                }
                case "cluster" -> cluster(bus, control, args[1]);
                case "directory" -> directory(bus, control, Integer.parseInt(args[1]), Long.parseLong(args[2]));
                case "report" -> report(bus, Long.parseLong(args[1]));
                default -> throw new IllegalArgumentException("Expected managed, cluster, directory or report");
            }
        }
    }
}
