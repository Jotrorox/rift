-- Local callbacks work without a network broker. See docs/messaging.md
-- for a client and docs/bus-logins.md for per-instance credentials.
return {
    listeners = { public = "127.0.0.1:25565" },
    backends = { lobby = "127.0.0.1:25566" },
    routes = { public = "lobby" },

    -- Set RIFT_ADMIN_TOKEN to enable the CLI and 'rift admin bus'.
    -- admin = { listen = "127.0.0.1:9091" },

    messaging = {
        subscription_capacity = 64,
        subscriptions = {
            { subject = "game.echo", queue = "echo-workers" },
            { subject = "rift.events.players", scope = "local" },
        },

        -- To add a QUIC listener, supply these files and a unique
        -- RIFT_GAME_TOKEN of at least 32 bytes, then uncomment this block.
        -- listen = "127.0.0.1:7443",
        -- certificate = "broker.pem",
        -- private_key = "broker.key",
        -- principals = {
        --     {
        --         name = "game-client", token_env = "RIFT_GAME_TOKEN",
        --         publish = { "game.>" },
        --         subscribe = { "game.>", "rift.events.players" },
        --     },
        -- },
        -- storage_path = "bus.bin",
        -- changes_path = "permissions.changes",
        -- streams = {
        --     jobs = {
        --         subjects = { "game.jobs.>" },
        --         max_messages = 128, max_bytes = 1048576,
        --         max_payload_bytes = 65536, max_consumers = 16,
        --     },
        -- },
    },

    on_message = function(m)
        if m.subject == "game.echo" and m.reply then
            rift.publish(m.reply, m.payload)
        elseif m.subject == "rift.events.players" then
            rift.publish("game.presence", m.payload)
        end
    end,
}
