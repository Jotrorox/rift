# Developing Rift

The two runtime programs and their shared protocol are Gyr projects.
The build uses Gyr's bundled libraries and the local
[component protocol](../components/protocol/src/component_io.gyr).
A Lua file supplies configuration. Web assets are read at compile time.
Python is used by the independent client and backend test fixtures and
release tooling.

## Code map

| Path | Responsibility |
| --- | --- |
| [src/main.gyr](../src/main.gyr) | Configuration, startup ordering, file watch, signals and shutdown |
| [gateway](../src/gateway/gateway.gyr) and [session](../src/session/session.gyr) | Accept sockets, authenticate and own the connection until departure |
| [wire](../src/wire/wire.gyr), [link](../src/link/link.gyr), [ids](../src/ids/ids.gyr) | Packet fields, framed and encrypted streams, protocol-specific IDs |
| [session/backend.gyr](../src/session/backend.gyr) | Backend login, forwarding, profile checks and admission reservations |
| [session/preflight.gyr](../src/session/preflight.gyr) and [session/switch.gyr](../src/session/switch.gyr) | Concurrent candidate login, cancellation, fallback and world handover |
| [network](../src/network/backend.gyr) and [translation](../src/translate/translate.gyr) | Play packets, commands, plugin messages and version conversion |
| [listing](../src/listing/listing.gyr), [policy](../src/policy/read.gyr), [queue](../src/queue/queue.gyr) | Status, validation, routing and fair admission |
| [script](../src/script/script.gyr) and [plugins](../src/plugins/worker.gyr) | Lua ownership and isolated component workers |
| [components](../components/src/main.gyr) | WebAssembly component interpreter and host imports |
| [managed](../src/managed/supervisor.gyr) | Process lifetime, local provisioning and backups |
| [admin](../src/admin/admin.gyr), [web](../src/web/web.gyr), [stats](../src/stats/stats.gyr) | Operator API, dashboard, CLI and metrics |

The session owns one client stream and one active backend stream. A
transfer creates a separate candidate login and reservation. Only the
original relay can write to the client during this phase. Either side can
end the attempt. A reconfiguration request from the current backend
cancels the candidate and waits for the client's acknowledgement before
resuming. Releasing a failed candidate also releases the pending seat.

The [relay](../src/session/relay.gyr) alternates directions and flushes
after at most 32 rounds or once either output reaches 64 KiB. It yields
to other sessions after about two milliseconds of packet processing.
The current packet always finishes first. This keeps a player loading
terrain from monopolizing the executor when both sockets stay ready.

The [route planner](../src/translate/versions.gyr) selects a direct
codec within a version family and adds intermediate steps at incompatible
wire changes. A [translation route](../src/translate/route.gyr) owns all
of its steps, including outstanding replies. A native connection has no
steps. Each conversion reads a private snapshot of the previous batch and
writes to the same output buffer. A converter can drop a packet, split it into frames or
prepare a response for the sender. A reply traverses only the steps
between the converter and its origin.

The [phase bridge](../src/translate/bridge.gyr) separates the 1.20.2
configuration handshake from the older play namespace. The
[session](../src/session/configuration.gyr) handles acknowledgements,
keep-alives, settings and phase-specific disconnects. Deferred frames
and registry data use the same [bounded storage pool](../src/translate/storage.gyr).
An unchanged registry can be shared after a byte-for-byte comparison.
Changing it on one route leaves other worlds intact. Cancellation releases
that route’s state and any references it owns.

Configuration is validated in a standby Lua interpreter. A synchronous
commit switches the shared configuration to the accepted generation.
Player slots and backend indices remain stable for the active sessions.
State that must be written by another task, such as a transfer request,
goes through the [player directory](../src/players/players.gyr).

## Build and test

Follow [installation](install.md) for the compiler. To run every local
test, provide OpenSSL and a Python 3.11+ virtual environment.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r tests/requirements-quic.txt
make fmt-check docs-check check test quic
```

| Command | Scope |
| --- | --- |
| `make check` | Check the proxy and component projects against their lockfiles |
| `make unit` | Gyr tests in `tests` and all module test directories under `src` |
| `make wire` | Independent local peers, Lua and Wasm guests, forwarding, packet conversion, operator APIs, process supervision and recovery |
| `make matrix` | All 1,722 cross-version sessions, including terrain sections, biome palettes, heightmaps and lighting |
| `make quic` | Mutual TLS, QUIC clients, Raft failover, reservations, snapshots, replicated permissions and [remote game startup](managed-peers.md) |
| `make docs-check` | Check relative links and headings against the set of files in a distribution |
| `make stress` | Keep 1,024 concurrent players online, reject excess connections and reuse every name in the next wave |
| `make integration` | Two real Pumpkin processes, eight client versions and four simultaneous players switching servers and recovering from a crash |
| `make fmt` | Apply the pinned Gyr formatter to both programs and the native tests |

For a shorter cycle after `make build`, pass one or more suite names.

```sh
make unit SUITES=src/translate/routing/tests
python3 scripts/test.py --binary ./rift --only proxy operations network_gyr_preflight
.venv/bin/python scripts/test.py --binary ./rift --quic --only cluster_gyr
```

The [wire matrix](../tests/translate_matrix.py) uses a separate socket for
each endpoint and independently recorded [vanilla registries](../tests/fixtures/README.md#world-registries).
Both peers decode every incoming packet with [pinned layouts](../tests/fixtures/README.md#packet-layouts)
that are independent of the Gyr translator. A missing layout, a short
packet or an unread trailing byte fails the run.
The default run checks login, world data, settings, movement, inventory,
blocks, sound, particles, text, keep-alives and plugin messages. Add `--deep` for
a terrain column, or isolate one direction with `--pair CLIENT BACKEND`.
Use `--concurrent` to hold all pairs open and verify independent traffic
in both directions. The full concurrent run uses 1,722 clients and
1,722 backend sockets in each process. Allow at least 4,096 open files.
The runner checks that all player reservations, translation stages and
retained buffers have been released after the last disconnect.

```sh
python3 tests/translate_matrix.py --binary ./rift --pair 335 777 --deep
python3 tests/translate_matrix.py --binary ./rift --versions 761-766
python3 tests/translate_matrix.py --binary ./rift --deep --concurrent
```

The runner removes inherited `RIFT_*` environment settings from child
processes. Test fixtures generate temporary credentials and use local
listeners. The optional [real server harness](../tests/minecraft.py)
has its own download cache under `target/minecraft`. Use
`--server pumpkin` on Linux x86-64 or `--server pumpkin-macos-arm64`
on Apple silicon. The vanilla and Paper fixtures require a suitable Java
runtime and explicit EULA acceptance.

Run the [Pumpkin harness](../tests/pumpkin.py) with the full version sweep
to play on all 42 protocols from 1.12 onwards. Each client acknowledges a
teleport, receives at least nine distinct terrain columns and answers two
keep-alives. Four clients then move together between servers with
compression on and off. Killing their current server tests recovery on
each original connection. The harness records the packets through each
phase and checks their layouts after the connections close so decoding
cannot stall a heartbeat.

```sh
python3 tests/pumpkin.py --binary ./rift --all-versions
```

For the extended transfer test, pass `--all-transfers`. Each group of up to
four clients visits both servers, switches three times and recovers after
the second server crashes. The harness restarts that server between groups
until all 42 protocols have completed the sequence.

The optional [simultaneous transfer test](../tests/pumpkin_crowd.py)
keeps one player from every version in the same world. All of them
must finish each visit before the next switch or crash. The test checks
the number of transfers and recoveries, then decodes every clientbound
packet. Run it on a quiet machine with a few GiB of temporary disk space.
The server uses a three-second heartbeat interval, so heavy CPU contention
can trigger a timeout. Use `--versions` to run a smaller group.

```sh
python3 tests/pumpkin_crowd.py --binary ./rift
python3 tests/pumpkin_crowd.py --binary ./rift --versions 335,763-765,777
```

To send the same world through an intermediate protocol, use the
[two-proxy test](../tests/pumpkin_matrix.py). The first number in a pair
is the client protocol. The second selects the protocol between the
proxies. The second proxy always talks to Pumpkin at its native version.
For example, the last command below sends a 26.3 world through 1.12
and back to a 26.3 client.

```sh
python3 tests/pumpkin_matrix.py --binary ./rift
python3 tests/pumpkin_matrix.py --binary ./rift --pair 777 335
```

By default the test covers 42 routes, with each version in both roles.
Use `--full` for all 1,722 pairs, or `--versions 335,763-777` for a
subset. This can take tens of minutes because each real session waits
for two server heartbeats. Use `--jobs` to change the number of active
players from the default of four.

## Update embedded files

The proxy lockfile records compile-time reads, including the version,
licenses, starter Lua file, WIT contract, translation data and web assets.
After intentionally changing an embedded file, regenerate the lockfile
with a full build and review its diff. A test-only build may read a
smaller set of files. Use the locked Make targets for routine testing.

```sh
make toolchain
compiler="build/.gyr-$(cat gyr.version)/bin/gyr"
"$compiler" build --release -o rift .
"$compiler" build --release -o rift-component components
make check test
```

## Verify a distribution

```sh
make package source
.venv/bin/python scripts/verify-package.py dist/rift-*-source.tar.gz dist/rift-*-macos-aarch64.tar.gz
```

Choose the host suffix that matches your platform. The verifier checks the
archive hash, file list, file modes, every bundled source file against
the checkout, both executable formats and the embedded version. On
the native host it starts the extracted CLI from another working directory,
initializes and validates a configuration, and checks a Wasm component.
The release workflow also exercises the Windows package on a Windows runner.
