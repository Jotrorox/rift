-- Local demo. Set both variables before running 'rift check examples/admin.lua'.
--   export RIFT_ADMIN_TOKEN="$(openssl rand -hex 32)"
--   export RIFT_WEB_TOKEN="$(openssl rand -hex 32)"
--   rift --config examples/admin.lua
-- Only the Minecraft connections require live servers on ports 25566 and 25567.
return {
    listeners = { public = "127.0.0.1:25565" },
    backends = {
        lobby = "127.0.0.1:25566",
        games = "127.0.0.1:25567",
    },
    routes = {
        public = { ["*"] = "lobby", ["games.localhost"] = "games" },
    },

    -- Run 'rift admin status' on this host using RIFT_ADMIN_TOKEN.
    admin = {
        listen = "127.0.0.1:9091",
        token_env = "RIFT_ADMIN_TOKEN",
    },

    -- Open http://127.0.0.1:8080/ and enter the value of RIFT_WEB_TOKEN.
    web = {
        listen = "127.0.0.1:8080",
        token_env = "RIFT_WEB_TOKEN",
        -- To add a read-only account, set a third distinct token and enable this line.
        -- operators = { observer = { token_env = "RIFT_OBSERVER_TOKEN" } },
    },

    -- The public page at http://127.0.0.1:9090/ needs no token.
    status = { listen = "127.0.0.1:9090" },
}
