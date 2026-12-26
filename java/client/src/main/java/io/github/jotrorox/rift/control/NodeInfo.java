package io.github.jotrorox.rift.control;

import io.github.jotrorox.rift.messaging.Json;
import java.util.List;

/** A remote peer in the receiving proxy's cluster directory. */
public record NodeInfo(String name, boolean connected, int players, long received, long sent, long lost, Json.Obj raw) {
    private static NodeInfo read(Json data) {
        Json.Obj peer = Json.object(data);
        return new NodeInfo(Json.text(peer.get("name")), Json.bool(peer.get("connected")),
                ProxyStatus.count(peer, "players"), Json.number(peer.get("received")),
                Json.number(peer.get("sent")), Json.number(peer.get("lost")), peer);
    }

    static List<NodeInfo> list(Json.Obj cluster) {
        if (!(cluster.get("peers") instanceof Json.Arr peers)) {
            throw new IllegalArgumentException("Missing peers");
        }
        return peers.items().stream().map(NodeInfo::read).toList();
    }
}
