# Rift

Rift is a Minecraft Java Edition proxy written in [Gyr](https://github.com/Jotrorox/gyr).
Put several game servers behind one address, authenticate players at the
proxy and move them between worlds without reconnecting. Rift includes a
Lua interpreter and an operator dashboard. It can start games on demand,
locally or on another Rift host.

Rift speaks **52 Java Edition protocols from 1.8.9 through 26.4.1**.
Clients on 1.12 through 26.4.1 can join backends across that range. Earlier
clients need a matching backend protocol. See the [translation guide](docs/translation.md)
for configuration, version aliases and how older clients display newer content.

## Run locally

Start with `rift`. Keep `rift-component` beside the proxy for WebAssembly,
`rift-luajit` for trusted LuaJIT plugins and `rift-database` for SQL storage.
From a source checkout, first run
`make build` with Python 3.11 or newer, Git, Make, a C11 toolchain, Meson,
Ninja, curl, tar and patch installed. The first build fetches the
[pinned Gyr revision](gyr.version) and a checksum-verified LuaJIT source
archive. See [installation](docs/install.md#build-from-source) for offline
inputs and cross-compilation.

Start with a private, offline-mode Java Edition backend listening on
`127.0.0.1:25566`. In an empty working directory with Rift on your path,
run the following commands. Use `./rift` in the build directory.

```sh
rift init
rift check
rift --watch
```

Connect Minecraft to `127.0.0.1:25565`. The starter accepts offline
identities on loopback. With `rift-database` installed, `rift init` enables
[SQLite](docs/database.md) so player history and language choices survive
restarts. Set `players = { record_ip = false }` to omit player addresses.
**For public traffic, enable [online authentication
and forwarding](docs/authentication.md) and restrict access to all backend
ports.** The proxy itself needs neither Java nor a separately installed Lua
runtime. Individual game servers can have their own runtime requirements.

Use `rift dev` for a disposable dashboard, broker and client credentials.
For a short local test, skip the file and give both addresses directly.

```sh
./rift 127.0.0.1:25565 127.0.0.1:25566 'games.localhost=127.0.0.1:25567'
```

By default Rift answers menu pings locally and discovers the backend's
protocol before login. Use `--backend-status` to relay menu pings in this mode.

## Route a network

Save this as `rift.lua` alongside the executable, then run `./rift check`
and `./rift --watch`. The configuration is a Lua table.

```lua
return {
    -- This example permits the ping command for unverified local users.
    authentication = { allow_offline_hooks = true },
    listeners = { public = "127.0.0.1:25565" },
    backends = {
        lobby = "127.0.0.1:25566",
        games = "127.0.0.1:25567",
    },
    routes = { public = { ["games.localhost"] = "games", ["*"] = "lobby" } },
    network = { hubs = { "lobby" }, on_kick = "disconnect" },
    fallbacks = { games = { "lobby" } },
    queue = { capacity = { games = 40 } },
    commands = { ping = function(p) return "Hello " .. p.name end },
}
```

Use `/server games` to transfer, `/hub` to return, or `/queue games` to
wait in your current world. The destination completes its login before Rift
lets go of your current backend. An unsuccessful edit leaves the previous
configuration active. New Minecraft listening addresses need a restart.
Web, admin, public status and metrics addresses can change during reload.

## Guides

Browse the [searchable documentation](https://jotrorox.github.io/rift/docs/)
or use the guides included with every archive.

| Goal | Start here |
| --- | --- |
| Route traffic and change servers | [Lua configuration](docs/lua.md), [queues](docs/queues.md), [switching](docs/network-protocol.md), [BungeeCord messaging](docs/bungeecord.md) |
| Admit public traffic | [Authentication](docs/authentication.md), [hardening](docs/hardening.md), [deployment](docs/deployment.md) |
| Operate the proxy | [Admin CLI](docs/admin.md), [dashboard and HTTP API](docs/http.md), [monitoring](docs/monitoring.md), [operations](docs/operations.md) |
| Run game processes | [Managed servers](docs/managed-servers.md), [console and logs](docs/http.md#managed-server-console), [Git templates and game downloads](docs/templates.md), [distributed service groups](docs/managed-peers.md), [game-only hosts](docs/nodes.md) |
| Keep state and recover worlds | [Shared state](docs/shared-data.md), [SQL storage and standby](docs/database.md), [live snapshots](docs/backups.md), [S3](docs/backups.md#mirror-snapshots-to-s3) |
| Coordinate multiple proxies | [Messaging and replicated streams](docs/messaging.md), [membership and recovery](docs/clustering.md), [shared configuration](docs/cluster-configuration.md) |
| Extend a network | [Lua services, jobs and leases](docs/host-services.md), [LuaJIT workers](docs/plugins-lua.md), [remote policy decisions](docs/remote-decisions.md), [C, Go and Rust plugin SDKs](docs/plugins.md#guest-sdks), [WIT interface](wit/rift-plugin.wit) |
| Connect backend plugins | [Java client](docs/network-java.md), [Rust and C clients](docs/permissions-clients.md), [permissions](docs/permissions.md), [Paper and Pumpkin adapters](docs/permissions-backends.md) |
| Customize the client | [Server and tab lists](docs/server-list.md), [text](docs/text.md), [inventory menus](docs/menus.md), [dialogs](docs/dialogs.md) |
| Build and verify Rift | [Installation](docs/install.md), [architecture and tests](docs/development.md), [performance](docs/performance.md) |

## Verification

```sh
make check test                 # Gyr tests and independent Python socket suites
make matrix                     # All 1,892 cross-version paths with world data
make quic                       # Requires tests/requirements-quic.txt
make dashboard                  # Exercise the live dashboard and scoped accounts
make sdk-backend                # Rust and C backend clients against a running proxy
make site                       # Build the searchable docs with Node.js 24+
make integration                # Runs two Pumpkin servers from a verified download
python3 tests/pumpkin.py --binary ./rift --all-transfers  # Recovery on all 42 versions
make package                    # Archive and SHA-256 digest under dist/
```

The test programs use Python 3.11 or newer. The authentication and HTTPS
tests also use the OpenSSL command-line tools. The normal test suite uses
local peers and a loopback session service. It needs no game account.

This is a fresh Gyr implementation. See [the change notes](CHANGELOG.md)
for changes to configuration, storage and supported features.
Rift is distributed under the [BSD 2-Clause license](LICENSE).
See [third-party notices](THIRD_PARTY_NOTICES) and the
[security policy](SECURITY.md).
