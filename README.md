# Rift

Rift is a Minecraft Java Edition proxy written in [Gyr](https://github.com/Jotrorox/gyr).
Put several game servers behind one address, authenticate players at the
proxy and move them between worlds without reconnecting. Rift includes a
Lua interpreter and an operator dashboard. It can start games on demand,
locally or on another Rift host.

Rift speaks **50 Java Edition protocols from 1.8.9 through 26.3**.
Clients on 1.12 through 26.3 can join backends across that range. Earlier
clients need a matching backend protocol. See the [translation guide](docs/translation.md)
for configuration, version aliases and how older clients display newer content.

## Run locally

An extracted distribution contains `rift` and `rift-component`. Keep them
together if you use WebAssembly plugins. From a source checkout, first run
`make build` with Git, Make, a C11 toolchain, Meson and Ninja installed.
The build fetches the [pinned Gyr revision](gyr.version) or uses a local
checkout containing it. See [installation](docs/install.md) for all targets.

Start with a private, offline-mode Java Edition backend listening on
`127.0.0.1:25566`. In an empty working directory with Rift on your path,
run the following commands. Use `./rift` in the build directory.

```sh
rift init
rift check
rift --watch
```

Connect Minecraft to `127.0.0.1:25565`. The starter accepts offline
identities on loopback. **For public traffic, enable [online authentication
and forwarding](docs/authentication.md) and restrict access to all backend
ports.** The proxy itself needs neither Java nor a separately installed Lua
runtime. Individual game servers can have their own runtime requirements.

For a short local test, skip the file and give both addresses directly.

```sh
./rift 127.0.0.1:25565 127.0.0.1:25566 'games.localhost=127.0.0.1:25567'
```

## Route a network

Save this as `rift.lua` alongside the executable, then run `./rift check`
and `./rift --watch`. The configuration is a Lua table.

```lua
return {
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
configuration active. Listener changes need a restart.

## Guides

| Goal | Start here |
| --- | --- |
| Route traffic and change servers | [Lua configuration](docs/lua.md), [queues](docs/queues.md), [switching](docs/network-protocol.md), [BungeeCord messaging](docs/bungeecord.md) |
| Admit public traffic | [Authentication](docs/authentication.md), [hardening](docs/hardening.md), [deployment](docs/deployment.md) |
| Operate the proxy | [Admin CLI](docs/admin.md), [dashboard and HTTP API](docs/http.md), [monitoring](docs/monitoring.md), [operations](docs/operations.md) |
| Run game processes | [Managed servers and service groups](docs/managed-servers.md), [multiple hosts](docs/managed-peers.md), [backups](docs/backups.md) |
| Coordinate multiple proxies | [QUIC messaging](docs/messaging.md), [clustering and Raft](docs/clustering.md) |
| Extend a network | [Permissions](docs/permissions.md), [Lua and Wasm plugins](docs/plugins.md), [WIT interface](wit/rift-plugin.wit) |
| Customize the client | [Server and tab lists](docs/server-list.md), [text](docs/text.md), [inventory menus](docs/menus.md), [dialogs](docs/dialogs.md) |
| Build and verify Rift | [Installation](docs/install.md), [architecture and tests](docs/development.md), [performance](docs/performance.md) |

## Verification

```sh
make check test                 # Gyr tests and independent Python socket suites
make matrix                     # All 1,722 cross-version paths with world data
make quic                       # Requires tests/requirements-quic.txt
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
