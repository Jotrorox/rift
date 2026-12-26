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
        groups = {
            default = { permissions = { ["build.*"] = false } },
            builder = {
                weight = 10,
                prefix = "[Builder] ",
                permissions = {
                    ["workshop.enter"] = true,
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
