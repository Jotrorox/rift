package io.github.jotrorox.rift.control;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.messaging.MessagingClient;
import io.github.jotrorox.rift.network.client.NetworkCodec;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionException;
import java.util.concurrent.TimeUnit;

/**
 * Asynchronous operator commands. Set control=true and grant each desired
 * rift.control subject to a dedicated principal. The caller owns the bus.
 * Commands are sent once. A timeout does not determine the result of a write.
 */
public final class RiftControl {
    private final MessagingClient bus;
    private final Duration timeout;

    public RiftControl(MessagingClient bus) {
        this(bus, Duration.ofSeconds(5));
    }

    private RiftControl(MessagingClient bus, Duration timeout) {
        this.bus = Objects.requireNonNull(bus);
        if (timeout.toMillis() < 1 || timeout.toMillis() > 120_000) {
            throw new IllegalArgumentException("Expected a timeout between 1 ms and 120 s");
        }
        this.timeout = timeout;
    }

    public RiftControl withTimeout(Duration duration) { return new RiftControl(bus, duration); }

    public CompletableFuture<ProxyStatus> status() {
        return execute("status", Map.of()).thenApply(ProxyStatus::read);
    }

    /** Request a page of player connections. Follow the returned nextOffset when present. */
    public CompletableFuture<ProxyStatus> status(int offset, int limit) {
        return execute("status", page(offset, limit)).thenApply(ProxyStatus::read);
    }

    /** Page both lists independently. A null scope includes all servers. */
    public CompletableFuture<ProxyStatus> status(String serverOrGroup, int offset, int limit,
                                                 int backendOffset, int backendLimit) {
        var fields = new LinkedHashMap<>(page(offset, limit));
        if (backendOffset < 0 || backendLimit < 1) throw new IllegalArgumentException("Invalid backend page");
        fields.put("backend_offset", Json.Num.of(backendOffset));
        fields.put("backend_limit", Json.Num.of(backendLimit));
        if (serverOrGroup != null) fields.put("server", name(serverOrGroup));
        return execute("status", fields).thenApply(ProxyStatus::read);
    }

    static Map<String, Json> page(int offset, int limit) {
        if (offset < 0 || limit < 1) throw new IllegalArgumentException("Invalid status page");
        return Map.of("offset", Json.Num.of(offset), "limit", Json.Num.of(limit));
    }

    public CompletableFuture<Json.Obj> cluster() { return snapshot("cluster"); }
    public CompletableFuture<List<PeerInfo>> peers() { return cluster().thenApply(PeerInfo::list); }
    public CompletableFuture<VotingState> votingState() { return cluster().thenApply(VotingState::read); }
    public CompletableFuture<List<NodeInfo>> nodes() { return snapshot("nodes").thenApply(NodeInfo::list); }
    public CompletableFuture<Json.Obj> plugins() { return snapshot("plugins"); }
    public CompletableFuture<Json.Obj> servers() { return snapshot("servers"); }
    public CompletableFuture<Json.Obj> groups() { return snapshot("groups"); }
    public CompletableFuture<Json.Obj> templates() { return snapshot("templates"); }

    private CompletableFuture<Json.Obj> snapshot(String command) {
        return execute(command, Map.of()).thenApply(Json::object);
    }

    public CompletableFuture<List<PluginInfo>> components() {
        return plugins().thenApply(inventory -> NetworkCodec.list(inventory.get("components"), PluginInfo::read));
    }

    public CompletableFuture<PluginInfo> pluginStatus(String plugin) {
        return plugin("status", plugin).thenApply(PluginInfo::read);
    }

    public CompletableFuture<List<String>> pluginLogs(String plugin) {
        return plugin("logs", plugin).thenApply(value -> NetworkCodec.list(Json.object(value).get("lines"), Json::text));
    }

    public CompletableFuture<Boolean> restartPlugin(String plugin) {
        return plugin("restart", plugin).thenApply(Json::bool);
    }

    private CompletableFuture<Json> plugin(String action, String plugin) {
        return execute("plugins", Map.of("action", new Json.Str(action), "name", name(plugin)));
    }

    public CompletableFuture<List<ClusterMember>> members() {
        return cluster("members").thenApply(ClusterMember::list);
    }

    public CompletableFuture<Boolean> addLearner(String peer, String address, boolean witness) {
        return witness ? queued("add", peer, address, "--witness") : queued("add", peer, address);
    }

    public CompletableFuture<Boolean> promote(String peer) { return queued("promote", peer); }
    public CompletableFuture<Boolean> demote(String peer) { return queued("demote", peer); }
    public CompletableFuture<Boolean> transferLeadership() { return queued("transfer-leader"); }
    public CompletableFuture<Boolean> transferLeadership(String peer) { return queued("transfer-leader", peer); }
    public CompletableFuture<Boolean> leave(String peer) { return queued("leave", peer); }

    /** Force only when the old host is fenced and cannot return. */
    public CompletableFuture<Boolean> removeLearner(String peer, boolean force) {
        return force ? queued("remove", peer, "--force") : queued("remove", peer);
    }

    /** Replace a fenced learner with a new identity at the same address. */
    public CompletableFuture<Boolean> replaceFencedLearner(String oldName, String newName) {
        return queued("replace", oldName, newName, "--fenced");
    }

    private CompletableFuture<Boolean> queued(String operation, String... args) {
        return cluster(operation, args).thenApply(result -> Json.bool(result.get("queued")));
    }

    private CompletableFuture<Json.Obj> cluster(String operation, String... args) {
        List<Json> tokens = java.util.Arrays.stream(args).<Json>map(RiftControl::name).toList();
        return execute("cluster", Map.of("command", new Json.Str(operation), "args", new Json.Arr(tokens)))
                .thenApply(Json::object);
    }

    /** True when Rift accepts the requested state, including disabling maintenance. */
    public CompletableFuture<Boolean> maintenance(boolean enabled) {
        return execute("maintenance", Map.of("enabled", new Json.Bool(enabled))).thenApply(Json::bool);
    }

    public CompletableFuture<Boolean> drain(String backend, boolean enabled) {
        return execute("drain", Map.of("backend", name(backend), "enabled", new Json.Bool(enabled)))
                .thenApply(Json::bool);
    }

    /** The target is a player name or UUID. The result indicates whether Rift queued a transfer. */
    public CompletableFuture<Boolean> transfer(String target, String backend) {
        return execute("transfer", Map.of("target", name(target), "backend", name(backend))).thenApply(Json::bool);
    }

    /** Address the current session by the connection ID returned in the directory. */
    public CompletableFuture<Boolean> transfer(long connectionId, String backend) {
        return execute("transfer", Map.of("connection_id", NetworkCodec.session(connectionId), "backend", name(backend)))
                .thenApply(Json::bool);
    }

    public CompletableFuture<Boolean> reload() { return execute("reload", Map.of()).thenApply(Json::bool); }

    public CompletableFuture<Boolean> sync(String source) {
        return execute("sync", Map.of("source", name(source))).thenApply(Json::bool);
    }

    public CompletableFuture<Boolean> download(String template, boolean refresh) {
        return execute("download", Map.of("template", name(template), "refresh", new Json.Bool(refresh)))
                .thenApply(Json::bool);
    }

    public CompletableFuture<String> create(String group) {
        return execute("create", Map.of("group", name(group))).thenApply(Json::text);
    }

    public CompletableFuture<String> start(String backend) { return managed("start", backend); }
    public CompletableFuture<String> stop(String backend) { return managed("stop", backend); }
    public CompletableFuture<String> restart(String backend) { return managed("restart", backend); }
    public CompletableFuture<String> remove(String backend) { return managed("remove", backend); }

    private CompletableFuture<String> managed(String command, String backend) {
        return execute(command, Map.of("name", name(backend))).thenApply(Json::text);
    }

    private static Json.Str name(String value) {
        if (value.isBlank()) {
            throw new IllegalArgumentException("Expected a non-empty name");
        }
        return new Json.Str(value);
    }

    /** Send a single command under rift.control and return the data from a successful reply. */
    public CompletableFuture<Json> execute(String command, Map<String, Json> fields) {
        if (!command.matches("[a-z][a-z0-9_-]{0,63}")) {
            throw new IllegalArgumentException("Expected one control command name");
        }
        return send(bus, timeout, "rift.control." + command, command, fields, 16_384);
    }

    static CompletableFuture<Json> send(MessagingClient bus, Duration timeout, String subject, String command,
                                        Map<String, Json> fields, int limit) {
        byte[] body = new Json.Obj(fields).toString().getBytes(StandardCharsets.UTF_8);
        if (body.length > limit) throw new IllegalArgumentException(subject + " request exceeds " + limit + " bytes");
        return bus.request(subject, body, timeout)
                .orTimeout(timeout.toMillis(), TimeUnit.MILLISECONDS)
                .thenApply(message -> response(command, message.text()));
    }

    static Json response(String command, String payload) {
        Json.Obj reply = Json.object(Json.parse(payload));
        if (!Json.bool(reply.get("ok"))) {
            throw new CompletionException(new ControlException(command, Json.text(reply.get("error"))));
        }
        Json data = reply.get("data");
        if (data == null) {
            throw new IllegalArgumentException("Missing control result");
        }
        return data;
    }
}
