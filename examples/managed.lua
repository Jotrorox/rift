-- Prepare both servers first. Paths are relative to this Lua file.
-- Set server-ip=127.0.0.1 and server-port to the matching backend port.
return {
    listeners = { public = "127.0.0.1:25565" },
    backends = {
        lobby = "127.0.0.1:25566",
        survival = "127.0.0.1:25567",
    },
    routes = { public = "lobby" },
    network = { hub = "lobby" },
    fallbacks = { survival = { "lobby" } },

    managed_servers = {
        lobby = {
            directory = "servers/lobby",
            command = { "java", "-Xmx1G", "-jar", "paper.jar", "nogui" },
            autostart = true,
        },
        survival = {
            directory = "servers/survival",
            command = { "java", "-Xmx2G", "-jar", "paper.jar", "nogui" },
            start_on_connect = true,
            idle_timeout_ms = 300000,
            -- Install the RiftPerms plugin and connect it to this proxy.
            -- permissions = true,
            -- Optional on Linux and macOS. Leave the game running for
            -- up to a minute while the proxy restarts.
            -- keep_running = true,
            -- keep_timeout_ms = 60000, -- Omit to keep the game running indefinitely.
        },
    },

    -- Optional manual snapshots of running or stopped persistent servers.
    -- backups = { directory = "backups", keep = 7, interval_ms = 0 },
    -- Set RIFT_ADMIN_TOKEN before enabling the operator API.
    -- admin = { listen = "127.0.0.1:9091" },
}
