# A minimal rift in Gyr

A small Minecraft: Java Edition proxy written in Gyr
to find out what the language still lacked for one. It is an experiment
beside the Rust proxy, not a replacement.

It does:

- Minecraft 1.8 to 26.3 wire traffic, with compression, without translation
- status, login, configuration and play; routes by listener and hostname
- `/server` to list and change backends (1.20.2 and later), and an optional
  move to another backend when a player's own is lost
- Mojang authentication over TLS, and Velocity modern forwarding
- a Lua 5.5 configuration file with `on_route` and `on_login` hooks
- Prometheus metrics

## Build and run

Build Gyr from `t3/assess-rift-gyr-rewrite` and put its `build` directory
on your `PATH`. From the Rift repository root, run

```sh
cd gyr
gyr build --release -o rift-gyr
./rift-gyr 127.0.0.1:25565 127.0.0.1:25566
./rift-gyr --config rift.lua
```

```lua
return {
    listeners = { public = "0.0.0.0:25565" },
    backends = { lobby = "127.0.0.1:25566", survival = "127.0.0.1:25567" },
    -- a backend's name, or a table of hostnames
    routes = { public = { ["localhost"] = "lobby" } },
    metrics = "127.0.0.1:9090",
    fallback = true,
    authentication = { online_mode = true },
    -- the secret comes from the environment, RIFT_FORWARDING_SECRET by default
    forwarding = { mode = "velocity" },

    -- event: listener, host, peer_ip, protocol; and name, uuid at login
    on_route = function(event)
        if event.host == "survival.example.test" then return "survival" end
    end,
    on_login = function(event)
        if rift.players() >= 500 then return "The server is full." end
    end,
}
```

A setting it does not know is named in a warning and ignored.

## Tests

From the repository's root, Python 3.11 or later:

```sh
gyr test gyr
gyr/tests/proxy.py --binary gyr/rift-gyr             # switching, hooks, forwarding, online mode
tests/protocol_wire.py --binary gyr/rift-gyr         # the Rust proxy's own wire test
gyr/tests/pumpkin.py --binary gyr/rift-gyr           # two real Pumpkin servers
tests/bench.py --binary gyr/rift-gyr --scenarios rift lua
```

`src/ids/ids.gyr` is generated from the Rust proxy's tables by
`tools/gen_ids.py`.

### Wasm plugin smoke test

Gyr also ships a standalone host for Rift's `hello-rs` component. It drives
scripted logins, commands, timers and bus messages, printing the calls between
the guest and host. It runs separately from the proxy. With the Rust
`wasm32-wasip2` target installed on stable, set `GYR_ROOT` to the Gyr checkout and
run these commands from the Rift repository root.

```sh
cargo +stable build --locked --release --target wasm32-wasip2 --manifest-path examples/plugins/hello-rs/Cargo.toml
gyr build "$GYR_ROOT/examples/wasm_plugin" -o "$GYR_ROOT/build/wasm_plugin"
"$GYR_ROOT/build/wasm_plugin" examples/plugins/hello-rs/target/wasm32-wasip2/release/hello_rs.wasm wit/rift-plugin.wit
```

## Limits

- No translation, plugins, clustering, administration, status cache,
  wildcard hostnames, PROXY protocol, BungeeCord forwarding or reload.
- Online mode refuses 1.19 to 1.19.2 clients that sign with a chat key.
- One thread. The RSA decryption of an online login takes about 6 ms, and
  every other player waits for it.
- Commands are not added to the client's tab completion.
- 8 listeners, 32 backends, 64 hostnames; players share 64 MB of task
  states, about 11,000 of them.
