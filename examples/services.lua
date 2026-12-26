-- Supply a local server jar and a seed folder alongside this file.
-- Each game starts with its own fresh copy of the seed.
return {
    listeners = { games = "127.0.0.1:25565" },
    backends = {},
    routes = { games = "arena" },
    managed_state = "state/instances.json",

    templates = {
        match = {
            server_jar = "assets/server.jar",
            directory = "assets/seed",
            -- plugins = { "assets/plugins" },
            -- map = "assets/world",
            -- Only enable after reading and accepting the Minecraft EULA.
            -- accept_eula = true,
        },
    },
    service_groups = {
        arena = {
            template = "match",
            directory = "servers/{name}",
            port_range = { 25600, 25603 },
            storage = "ephemeral",
            memory_mb = 1024,
            balance = "least_players",
            scaling = {
                min_instances = 1,
                max_instances = 4,
                capacity_per_instance = 20,
                target_occupancy_percent = 80,
                queue_threshold = 2,
                cooldown_ms = 30000,
            },
        },
    },

    -- Set RIFT_ADMIN_TOKEN before enabling the operator API.
    -- admin = { listen = "127.0.0.1:9091" },
}
