package io.github.jotrorox.rift.control;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.messaging.MessagingClient;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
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

    public CompletableFuture<Json.Obj> cluster() { return snapshot("cluster"); }
    public CompletableFuture<List<NodeInfo>> nodes() { return cluster().thenApply(NodeInfo::list); }
    public CompletableFuture<Json.Obj> plugins() { return snapshot("plugins"); }
    public CompletableFuture<Json.Obj> servers() { return snapshot("servers"); }
    public CompletableFuture<Json.Obj> groups() { return snapshot("groups"); }
    public CompletableFuture<Json.Obj> templates() { return snapshot("templates"); }

    private CompletableFuture<Json.Obj> snapshot(String command) {
        return execute(command, Map.of()).thenApply(Json::object);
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

    /** Connection IDs apply only to the receiving proxy. */
    public CompletableFuture<Boolean> transfer(long connectionId, String backend) {
        if (connectionId < 1) {
            throw new IllegalArgumentException("Expected a positive connection ID");
        }
        return execute("transfer", Map.of("connection_id", Json.Num.of(connectionId), "backend", name(backend)))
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
        byte[] body = new Json.Obj(fields).toString().getBytes(StandardCharsets.UTF_8);
        if (body.length > 16_384) {
            throw new IllegalArgumentException("Control request exceeds 16 KiB");
        }
        return bus.request("rift.control." + command, body, timeout)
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
