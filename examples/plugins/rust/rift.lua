return {
    -- Local tests only. Use online mode with forwarding on public listeners.
    authentication = { allow_offline_hooks = true },
    listeners = { public = "127.0.0.1:25565" },
    backends = { lobby = "127.0.0.1:25566" },
    routes = { public = "lobby" },
    text = {
        messages = { greeting = "<gold>Welcome, <who>!" },
        languages = { de = { greeting = "<gold>Willkommen, <who>!" } },
    },
    components = {
        welcome = {
            path = "welcome.wasm",
            hot_reload = true,
            config_json = '{"blocked_name":"Blocked"}',
            allow = {
                "players.menu", "players.message", "players.get",
                "players.lookup", "players.search", "players.set-language",
                "meta.version", "permissions.groups", "text.to-mini",
            },
        },
    },
}
