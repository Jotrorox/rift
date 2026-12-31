package io.github.jotrorox.rift.control;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.network.client.NetworkCodec;
import java.math.BigInteger;
import java.util.List;
import java.util.Optional;

/**
 * Raft status and permanent member IDs. During joint consensus, outgoingVoters holds the
 * previous voter set. Match IDs with {@link ClusterMember#id()} in the membership ledger.
 */
public record VotingState(boolean enabled, Optional<String> leader, BigInteger term, BigInteger applied,
                          boolean changing, List<Long> voters, List<Long> outgoingVoters,
                          boolean ready, boolean permissions) {
    public VotingState {
        voters = List.copyOf(voters);
        outgoingVoters = List.copyOf(outgoingVoters);
    }

    static VotingState read(Json.Obj cluster) {
        var state = Json.object(cluster.get("state"));
        return new VotingState(Json.bool(state.get("enabled")),
                Optional.of(Json.text(state.get("leader"))).filter(s -> !s.isEmpty()),
                Json.unsigned(state.get("term")), Json.unsigned(state.get("applied")),
                Json.bool(state.get("changing")), ids(state.get("voters")), ids(state.get("outgoing_voters")),
                Json.bool(state.get("ready")), Json.bool(state.get("permissions")));
    }

    private static List<Long> ids(Json array) {
        return NetworkCodec.list(array, item -> {
            long id = Json.number(item);
            if (id < 1 || id > 255) throw new IllegalArgumentException("Member ID outside 1..255");
            return id;
        });
    }
}
