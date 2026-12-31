-- Use with the local three-peer demo in docs/managed-peers.md. Prepare
-- assets/server.jar and assets/seed/eula.txt before connecting a player.
-- Every peer shares routing metadata. Only the two owners have recipes.
local local_cluster = require("local_cluster")

return function(name, bootstrap)
    local config = local_cluster(name, bootstrap)
    config.backends = {}
    config.queue = {}
    config.routes = { public = "arena" }
    config.cluster.services = { wait_timeout_ms = 150000 }
    local arena = {
        hosts = {
            { peer = "bravo", address = "127.0.0.1", port_range = { 25600, 25601 } },
            { peer = "charlie", address = "127.0.0.1", port_range = { 25602, 25603 } },
        },
        placement = "spread",
        scaling = {
            min_instances = 0,
            capacity_per_instance = 10,
            target_occupancy_percent = 80,
            cooldown_ms = 5000,
        },
    }
    config.service_groups = { arena = arena }
    if name == "bravo" or name == "charlie" then
        config.cluster.services.groups = { arena = { controllers = { "alpha" } } }
        config.cluster.services.capacity = { max_instances = 2, memory_mb = 3072 }
        config.managed_state = name .. "/instances.json"
        config.templates = { match = { directory = "assets/seed", server_jar = "assets/server.jar" } }
        arena.template = "match"
        arena.reservation_mb = 1536
        arena.directory = name .. "/games/{name}"
        arena.storage = "persistent"
    end
    return config
end
