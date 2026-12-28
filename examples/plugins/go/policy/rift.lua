return {
    -- Local tests only. Use online mode with forwarding on public listeners.
    authentication = { allow_offline_hooks = true },
    listeners = { public = "127.0.0.1:25565" },
    backends = { lobby = "127.0.0.1:25566" },
    routes = { public = "lobby" },
    plugins = {
        decisions = { login = { subject = "policy.login" } },
    },
    components = {
        policy = {
            path = "policy.wasm",
            hot_reload = true,
            config_json = '{"blocked_name":"Blocked"}',
            allow = { "bus.subscribe", "bus.publish" },
        },
    },
}
