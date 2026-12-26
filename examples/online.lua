-- Supply the same Velocity forwarding secret to Rift and both backends.
-- Keep the backend listeners private. See docs/authentication.md.
return {
    listeners = { public = "0.0.0.0:25565" },
    backends = {
        lobby = "127.0.0.1:25566",
        survival = "127.0.0.1:25567",
    },
    routes = { public = "lobby" },
    authentication = { online_mode = true, timeout_ms = 10000 },
    forwarding = { mode = "velocity", secret_env = "RIFT_FORWARDING_SECRET" },
    network = {
        hubs = { "lobby" },
        on_kick = "disconnect",
    },
    fallbacks = { survival = { "lobby" } },
    rate_limit = true,
    login_rate_limit = { per_ip_per_second = 5, per_ip_burst = 10 },
    limits = { max_connections = 1024, connect_timeout_ms = 5000 },
    status_cache = { ttl_ms = 1000 },
}
