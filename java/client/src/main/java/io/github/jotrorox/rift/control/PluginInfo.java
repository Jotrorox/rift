package io.github.jotrorox.rift.control;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.network.client.NetworkCodec;
import java.util.List;
import java.util.Optional;

/** A component's lifecycle and job counters. Only the individual status call includes details. */
public record PluginInfo(String name, String version, String engine, String mode, String status, boolean running,
                         boolean background, boolean workerRunning, long callbacks, long failures,
                         long jobs, long jobsPending, long jobErrors, String restart, boolean restartable, long restarts,
                         long retryMillis, Optional<String> lastError, Optional<Details> details, Json.Obj raw) {
    public record Details(List<String> hooks, List<String> commands, List<String> grants, boolean ffi,
                          boolean nativeModules, boolean data, boolean config, boolean network, boolean hotReload) {
        public Details {
            hooks = List.copyOf(hooks);
            commands = List.copyOf(commands);
            grants = List.copyOf(grants);
        }
    }

    static PluginInfo read(Json data) {
        Json.Obj item = Json.object(data);
        Optional<Details> details = Optional.empty();
        if (item.get("capabilities") instanceof Json.Obj caps) {
            details = Optional.of(new Details(NetworkCodec.list(item.get("hooks"), Json::text),
                    NetworkCodec.list(item.get("commands"), Json::text), NetworkCodec.list(caps.get("allow"), Json::text),
                    Json.bool(caps.get("ffi")), Json.bool(caps.get("native_modules")), Json.bool(caps.get("data")),
                    Json.bool(caps.get("config")), Json.bool(caps.get("network")), Json.bool(item.get("hot_reload"))));
        }
        return new PluginInfo(Json.text(item.get("name")), Json.text(item.get("version")),
                Json.text(item.get("engine")), Json.text(item.get("mode")), Json.text(item.get("status")),
                Json.bool(item.get("running")),
                Json.bool(item.get("background")), Json.bool(item.get("worker_running")),
                Json.number(item.get("callbacks")), Json.number(item.get("failures")), Json.number(item.get("jobs")),
                Json.number(item.get("jobs_pending")), Json.number(item.get("job_errors")), Json.text(item.get("restart")),
                Json.bool(item.get("restartable")), Json.number(item.get("restarts")), Json.number(item.get("retry_ms")),
                item.get("last_error") instanceof Json.Str error ? Optional.of(error.value()) : Optional.empty(),
                details, item);
    }
}
