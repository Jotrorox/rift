return {
    -- Local tests only. Use online mode with forwarding on public listeners.
    authentication = { allow_offline_hooks = true },
    listeners = { public = "127.0.0.1:25565" },
    backends = { lobby = "127.0.0.1:25566" },
    routes = { public = "lobby" },
    components = {
        upper = {
            path = "upper.wasm",
            background = true,
            allow = { "background.run", "players.message", "log.log" },
        },
    },
}
