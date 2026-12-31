-- Local demo. Set RIFT_ADMIN_TOKEN to a random 32+ byte printable value.
-- Run "rift admin perms user Alice promote ranks" with the proxy running.
return {
    listeners = { public = "127.0.0.1:25565" },
    backends = {
        lobby = "127.0.0.1:25566",
        workshop = "127.0.0.1:25567",
    },
    routes = { public = "lobby" },
    admin = {
        listen = "127.0.0.1:9091",
        token_env = "RIFT_ADMIN_TOKEN",
        permissions = { "read", "perms" },
    },
    permissions = {
        -- Uncomment to persist operator changes beside this Lua file.
        -- file = "permissions.json",
        -- Optional custom calculator values from the player's current server.
        -- Grant rift.perms.context to server.lobby and configure the same
        -- keys on that backend. See docs/permissions-backends.md.
        -- report_contexts = { "region", "tag" },
        groups = {
            default = { permissions = { ["build.*"] = false } },
            builder = {
                weight = 10,
                prefix = "[Builder] ",
                permissions = {
                    ["workshop.enter"] = true,
                    -- To require a live spawn report, replace the line above with
                    -- ["workshop.enter"] = { value = true, contexts = { region = "spawn" } },
                    ["build.*"] = { value = true, contexts = { server = "workshop" } },
                    ["build.delete"] = false,
                },
                meta = { queue_priority = 5 },
            },
            helper = {
                weight = 20,
                inherits = { "builder" },
                prefix = { text = "[Helper] ", priority = 30 },
                permissions = { ["rift.perms.check"] = true },
            },
        },
        tracks = { ranks = { "default", "builder", "helper" } },
        access = { workshop = { permission = "workshop.enter" } },
    },
}
