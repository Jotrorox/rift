package io.github.jotrorox.rift.control;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.network.client.NetworkCodec;
import java.util.List;
import java.util.OptionalLong;

/** A host that runs managed instances, from rift.control.nodes. Zero limits are unbounded. */
public record NodeInfo(String name, String state, String schedule, String scheduleResult,
                       boolean drained, boolean canControl, int instances, int maxInstances,
                       long allocatedMb, OptionalLong memoryMb, int memoryUsedPercent, int plannedInstances,
                       int plannedMemoryUsedPercent, List<Template> templates, Json.Obj raw) {
    public record Template(String name, String cache) {}

    public NodeInfo {
        templates = List.copyOf(templates);
    }

    public boolean isOnline() { return state.equals("online"); }

    private static NodeInfo read(Json data) {
        Json.Obj node = Json.object(data);
        long memory = Json.number(node.get("memory_mb"));
        return new NodeInfo(Json.text(node.get("name")), Json.text(node.get("state")),
                Json.text(node.get("schedule")), Json.text(node.get("schedule_result")),
                Json.bool(node.get("drained")), Json.bool(node.get("can_control")),
                ProxyStatus.count(node, "instances"), ProxyStatus.count(node, "max_instances"),
                Json.number(node.get("allocated_mb")), memory == 0 ? OptionalLong.empty() : OptionalLong.of(memory),
                ProxyStatus.count(node, "memory_used_percent"), ProxyStatus.count(node, "planned_instances"),
                ProxyStatus.count(node, "planned_memory_used_percent"),
                NetworkCodec.list(node.get("templates"), item -> {
                    Json.Obj template = Json.object(item);
                    return new Template(Json.text(template.get("name")), Json.text(template.get("cache")));
                }), node);
    }

    static List<NodeInfo> list(Json.Obj fleet) {
        return NetworkCodec.list(fleet.get("nodes"), NodeInfo::read);
    }
}
