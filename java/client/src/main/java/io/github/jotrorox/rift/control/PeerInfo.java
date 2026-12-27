package io.github.jotrorox.rift.control;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.network.client.NetworkCodec;
import java.util.List;
import java.util.Optional;

/** A remote proxy in the receiving proxy's cluster directory. */
public record PeerInfo(String name, long id, int slot, boolean connected, int players, long connections,
                       long received, long sent, long lost, String role, boolean voter, boolean witness,
                       boolean inbound, boolean outbound,
                       boolean acceptsTransfers, Optional<String> publicAddress, Json.Obj raw) {
    private static PeerInfo read(Json data) {
        Json.Obj peer = Json.object(data);
        return new PeerInfo(Json.text(peer.get("name")), Json.number(peer.get("id")), ProxyStatus.count(peer, "slot"),
                Json.bool(peer.get("connected")), ProxyStatus.count(peer, "players"),
                Json.number(peer.get("connections")), Json.number(peer.get("received")),
                Json.number(peer.get("sent")), Json.number(peer.get("lost")), Json.text(peer.get("role")),
                Json.bool(peer.get("voter")), Json.bool(peer.get("witness")),
                Json.bool(peer.get("inbound")), Json.bool(peer.get("outbound")), Json.bool(peer.get("accepts_transfers")),
                Optional.of(Json.text(peer.get("public_address"))).filter(s -> !s.isEmpty()), peer);
    }

    static List<PeerInfo> list(Json.Obj cluster) {
        return NetworkCodec.list(cluster.get("peers"), PeerInfo::read);
    }
}
