-- Three local proxies sharing one backend inventory. Each proxy owns its
-- own certificate, UDP address, admin and game sockets, and Raft directory.
local ports = {
    alpha   = { game = 25565, admin = 9091, peer = 7444 },
    bravo   = { game = 25566, admin = 9092, peer = 7445 },
    charlie = { game = 25567, admin = 9093, peer = 7446 },
}

local function address(port)
    return "127.0.0.1:" .. port
end

return function(name, bootstrap)
    local self = ports[name]
    local others = {}
    for peer, row in pairs(ports) do
        if peer ~= name then
            others[peer] = address(row.peer)
        end
    end

    return {
        listeners = { public = address(self.game) },
        admin = { listen = address(self.admin) },
        backends = { lobby = address(25570), games = address(25571) },
        routes = { public = "lobby" },
        fallback = false,
        queue = { capacity = { games = 1 } },

        cluster = {
            peer = name,
            group = "demo",
            listen = address(self.peer),
            peers = others,
            certificate = name .. ".pem",
            private_key = name .. ".key",
            ca = "ca.pem",
            token_env = "RIFT_CLUSTER_TOKEN",
            storage_path = "state-" .. name,
            bootstrap = bootstrap,
            claims = true,
            queues = true,
            permissions = true,
        },

        messaging = {
            subscriptions = { { subject = "game.notice" } },
        },
        on_message = function(m)
            rift.broadcast(m.payload)
        end,
    }
end
