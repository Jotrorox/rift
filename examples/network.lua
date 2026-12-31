-- Two local backends. Run 'rift check examples/network.lua' before starting.
-- Names ending in .localhost can be tested without public DNS.
return {
    listeners = { public = "127.0.0.1:25565" },
    backends = {
        lobby = "127.0.0.1:25566",
        survival = "127.0.0.1:25567",
    },
    routes = {
        public = {
            ["survival.localhost"] = "survival",
            ["*.games.localhost"] = "survival",
            ["*"] = "lobby",
        },
    },
    network = { hubs = { "lobby" }, on_kick = "hub" },
    fallbacks = { survival = { "lobby" } },
    queue = {
        capacity = { survival = 40 },
        max_waiting = 100,
        timeout_ms = 300000,
    },
    limits = {
        max_connections = 1024,
        max_players = 500,
        max_connections_per_address = 64,
        handshake_timeout_ms = 5000,
        connect_timeout_ms = 5000,
        buffer_size = 32768,
    },
    rate_limit = {
        per_ip_per_second = 20,
        per_ip_burst = 40,
        global_per_second = 200,
        global_burst = 400,
    },
    health_check = {
        interval_ms = 5000,
        timeout_ms = 1000,
        unhealthy_threshold = 2,
        healthy_threshold = 1,
    },
    status_cache = { ttl_ms = 1000, max_entries = 256 },
    tab_list = {
        header = { mini = "<gold>Welcome, {player}!" },
        footer = "{online} online | You are on {server}",
        players = "network",
    },
    metrics = "127.0.0.1:9090",
    shutdown_timeout_ms = 30000,
}
