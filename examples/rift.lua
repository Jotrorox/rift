-- Validate with 'rift check'. Use 'rift --watch' to reload after editing.
-- Keep backend ports private and use online mode before opening a public network.
return {
    listeners = { public = "127.0.0.1:25565" },
    backends = { lobby = "127.0.0.1:25566" },
    routes = { public = "lobby" },

    -- Keep player history and language choices across restarts with rift-database.
    database = { backend = "sqlite" },
    -- players = { record_ip = false },

    limits = {
        max_connections = 1024,
        max_connections_per_address = 256,
        connect_timeout_ms = 5000,
    },
    shutdown_timeout_ms = 30000,

    -- authentication = { online_mode = true, timeout_ms = 10000 },
    -- forwarding = { mode = "velocity", secret_env = "RIFT_FORWARDING_SECRET" },
    -- login_rate_limit = { per_ip_per_second = 5, per_ip_burst = 10 },
    -- health_check = { interval_ms = 5000, timeout_ms = 1000 },
    -- status_cache = { ttl_ms = 1000 },
    -- metrics = "127.0.0.1:9090",
    -- commands = { ping = function(p) return "Hello " .. p.name end },
}
