# Developing Rift

The proxy, component worker and database worker are Gyr projects.
The [LuaJIT build script](../scripts/build-luajit.py) verifies the upstream
source checksum and compiles the interpreter for each release target.
The build uses Gyr's bundled libraries and two local protocols for
[WebAssembly](../components/protocol/src/component_io.gyr) and
[database requests](../database/protocol/src/database_io.gyr).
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
| [database](../database/src/main.gyr) and [history](../src/history/history.gyr) | SQL sessions, controller ownership, snapshots and player records |
| [cluster](../src/cluster/cluster.gyr) and [bus](../src/bus/bus.gyr) | Raft, deployment, admission, messaging, services and retained streams |
| [managed](../src/managed/supervisor.gyr) and [placement](../src/managed/placement.gyr) | Process supervision, provisioning and service groups across hosts |
| [outbound](../src/outbound/outbound.gyr) and [S3](../src/s3/objects.gyr) | HTTP clients, software downloads and backup mirroring |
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

Follow [installation](install.md) for the compiler. The standard suites
use Git, OpenSSL and a Python 3.11+ virtual environment.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r tests/requirements-quic.txt
make fmt-check docs-check check test quic
```

| Command | Scope |
| --- | --- |
| `make check` | Check all three Gyr programs against their lockfiles |
| `make luajit` | Build only the pinned interpreter for trusted LuaJIT plugins. Cross builds use Zig or MinGW |
| `make unit` | Gyr tests in `tests` and all module test directories under `src` |
| `make wire` | Independent local peers, Lua and Wasm guests, forwarding, packet conversion, operator APIs, process supervision and recovery |
| `make matrix` | All 1,892 cross-version sessions, including terrain sections, biome palettes, heightmaps and lighting |
| `make quic` | Mutual TLS, Raft membership and recovery, shared settings, streams, jobs, permissions, remote decisions and [remote game startup](managed-peers.md) |
| `make capacity` | Exercise 4,096 deferred plugin logins, 8,192 subscriptions and 32,768 timers across 32 plugins, 1,048,576 records per store, all 255 voter IDs, full admission and player indexes, 762 concurrent QUIC connections on one proxy, a 31-process voting mesh, a 64 MiB journal, backup and recovery, and a 131,073-account SQL import. Run separately from timing-sensitive suites |
| `make dashboard` | Use Node.js 24 and npm to exercise the proxy's embedded operator and status pages in jsdom |
| `make sdk` | Build and run the [C](plugins-c.md), [Go](plugins-go.md) and [Rust](plugins-rust.md) examples with their guest toolchains. Select one with `make sdk-c`, `make sdk-go` or `make sdk-rust` |
| `make docs-check` | Check relative links and headings against the set of files in a distribution |
| `make site` | Run link, search and rendering tests and build [the guide site](../site/README.md) with Node.js 24+ |
| `make sdk-backend` | Test the [backend libraries](permissions-clients.md), run live Rust and C clients and build the release C library |
| `make stress` | Keep 1,024 concurrent players online, reject excess connections and reuse every name in the next wave |
| `make integration` | Two real Pumpkin processes, eight client versions and four simultaneous players switching servers and recovering from a crash |
| `make fmt` | Apply the pinned Gyr formatter to all Gyr projects and the native tests |

Set `RIFT_TEST_CHROMIUM` to the absolute path of a Chromium or Chrome
executable when running `make dashboard` to include layout checks. The
test opens each operator and viewer section in a temporary browser
profile at 320, 390, 820 and 1440 pixels wide. Linux x86-64 CI runs
these checks against the embedded dashboard.

On a Linux host with several GiB of free memory, run
`ulimit -Sn 98304` and then
`python3 tests/connection_capacity.py --binary ./rift`. This opens 65,535
loopback connections, checks the overflow response, reuses slots from
each session pool and verifies that the active count returns to zero.
Use `--connections 1024` for a smaller run.

To exercise 256 MiB of replicated retention and backup recovery, run
`python3 tests/cluster_capacity.py --binary ./rift --journal-mib 256`.
Use `--mesh-size 3` through `--mesh-size 255` to choose the number of local
voters. Each voter opens a route to every other voter. Check the
[host resource requirements](clustering.md) before increasing the default.
The test removes the source state directories before restoring the
backup, then checks each payload and the consumer's replay position.

For a shorter cycle, pass one or more suite names. Build the login fixture
alongside the proxy when selecting `proxy`, `login`, `session_gyr` or
`player_network`.

```sh
make unit SUITES=src/translate/routing/tests
make build session-test
.venv/bin/python scripts/test.py --binary ./rift --only proxy operations network_gyr_preflight
.venv/bin/python scripts/test.py --binary ./rift --quic --only cluster_gyr
```

### Optional service tests

The [installer tests](../tests/templates_gyr.py) normally use local catalogs.
To check provider API changes, fetch a release published by Paper, Folia,
Mojang, Purpur and Fabric. This downloads several hundred MiB to a temporary
directory, checks the recorded sizes and digests, and verifies the jar contents
without running any downloaded code. Use the same dependencies as `make quic`.

```sh
.venv/bin/python tests/templates_gyr.py --binary ./rift --live-version 26.3
```

The standard wire tests use SQLite and an independent local S3 fixture.
For a real S3-compatible service, supply a SeaweedFS executable to the
[S3 harness](../tests/s3_seaweed.py). It runs in a temporary directory
and checks multipart upload and remote-only restore.

```sh
.venv/bin/python tests/s3_seaweed.py --binary ./rift --weed /path/to/weed
```

Use **empty, disposable databases** for the [SQL tests](../tests/database_gyr.py).
These tests replace data and test ownership, standby takeover and portable
copies. Set `RIFT_TEST_POSTGRES_URL` and `RIFT_TEST_MARIADB_URL` for the
selected drivers and optionally `RIFT_TEST_DATABASE_CA` for a test CA
bundle. See [database connection settings](database.md).

```sh
.venv/bin/python tests/database_gyr.py --binary ./rift --postgres --mariadb
```

For [connection recovery](../tests/database_recovery.py), point the same
variables at fresh, empty databases on `127.0.0.1` or `localhost`. This test
disconnects an owner and a standby, checks admission during outages and
verifies that an earlier owner cannot overwrite a takeover. Use the explicit
local options `?sslmode=disable` and `?require_ssl=false` without a CA to
also exercise connection loss on either side of `COMMIT`.
Run the `--cluster` variant against separate empty databases to check that
the player directory and Lua store catch up from Raft after an outage. On
POSIX systems, `--checkpoint` uses another set of empty databases to verify
that a live Raft checkpoint saves its server placements after recovery.
Run `--move source` and `--move target` separately with fresh databases to
test a game move while the old or new host has lost its database connection.

```sh
.venv/bin/python tests/database_recovery.py --binary ./rift --postgres --mariadb
```

To test SQL mirrors after restoring a Raft backup, point the same variables
at a second set of empty databases. The [directory test](../tests/cluster_directory.py)
checks each record against a player that logged in through the game socket.
It also verifies the language choices after a second startup and a SQL copy.
The SQLite case runs as part of `make quic`.

```sh
.venv/bin/python tests/cluster_directory.py --binary ./rift --postgres --mariadb --players 4097
```

See the [Java network API](network-java.md) and [permission adapters](permissions-backends.md)
for their own build tools and live integration checks.

### Protocol matrix

The [wire matrix](../tests/translate_matrix.py) uses a separate socket for
each endpoint and independently recorded [vanilla registries](../tests/fixtures/README.md#world-registries).
Both peers decode every incoming packet with [pinned layouts](../tests/fixtures/README.md#packet-layouts)
that are independent of the Gyr translator. A missing layout, a short
packet or an unread trailing byte fails the run.
The default run checks login, world data, settings, movement, inventory,
blocks, sound, particles, text, keep-alives and plugin messages. Add `--deep` for
a terrain column, or isolate one direction with `--pair CLIENT BACKEND`.
Use `--concurrent` to hold all pairs open and verify independent traffic
in both directions. The full concurrent run uses 1,892 clients and
1,892 backend sockets in each process. Allow at least 4,096 open files.
The runner checks that all player reservations, translation stages and
retained buffers have been released after the last disconnect.

```sh
python3 tests/translate_matrix.py --binary ./rift --pair 335 779 --deep
python3 tests/translate_matrix.py --binary ./rift --versions 761-766
python3 tests/translate_matrix.py --binary ./rift --deep --concurrent
```

The runner removes inherited `RIFT_*` environment settings from child
processes. Test fixtures generate temporary credentials and use local
listeners. The optional [real server harness](../tests/minecraft.py)
has its own download cache under `target/minecraft`. Use
`--server pumpkin` on Linux x86-64 or `--server pumpkin-macos-arm64`
on Apple silicon. Vanilla, Paper and Spigot require a suitable Java runtime
and explicit EULA acceptance. Select Spigot builds explicitly with
`--server spigot-1.12.2`, `spigot-1.16.5`, `spigot-1.20.4`,
`spigot-1.21.11` or `spigot-26.3`. Set `RIFT_JAVA_8`, `RIFT_JAVA_17`,
`RIFT_JAVA_21` or `RIFT_JAVA_25` to the matching Java executable. The
runner verifies BuildTools against the catalog, builds in a temporary
directory, records the source revisions and jar checksum, and checks the
cached jar before reuse. BuildTools also needs Git, network access and free
space for its Maven workspace.

`make wire` and `make quic` build a separate `rift-session-test` for the
encrypted login tests. Use `make session-test` for that binary alone. It
is excluded from releases.

Run the [Pumpkin harness](../tests/pumpkin.py) with the full version sweep
to play on all 44 protocols from 1.12 onwards. Each client acknowledges a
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
until all 44 protocols have completed the sequence.

The [live backup test](../tests/pumpkin_backup.py) keeps a 1.12.2 player in
a real Pumpkin world while Rift takes a snapshot. It changes a diamond
block to gold, restores the snapshot, then decodes the terrain received
by a second player to check that the diamond block came back.

```sh
python3 tests/pumpkin_backup.py --binary ./rift
```

The optional [simultaneous transfer test](../tests/pumpkin_crowd.py)
keeps one player from every version in the same world. All of them
must finish each visit before the next switch or crash. The test checks
the number of transfers and recoveries, then decodes every clientbound
packet. Run it on a quiet machine with a few GiB of temporary disk space.
The server uses a three-second heartbeat interval, so heavy CPU contention
can trigger a timeout. Use `--versions` to run a smaller group.

```sh
python3 tests/pumpkin_crowd.py --binary ./rift
python3 tests/pumpkin_crowd.py --binary ./rift --versions 335,763-765,779
```

To send the same world through an intermediate protocol, use the
[two-proxy test](../tests/pumpkin_matrix.py). The first number in a pair
is the client protocol. The second selects the protocol between the
proxies. The second proxy always talks to Pumpkin at its native version.
For example, the last command below sends a 26.4.1 world through 1.12
and back to a 26.4.1 client.

```sh
python3 tests/pumpkin_matrix.py --binary ./rift
python3 tests/pumpkin_matrix.py --binary ./rift --pair 779 335
```

By default the test covers 44 routes, with each version in both roles.
Use `--full` for all 1,892 pairs, or `--versions 335,763-779` for a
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
compiler="$(./scripts/bootstrap-gyr --path)"
export GYR_STD="$PWD/build/.rift-std/std"
export GYR_LIB="$PWD/build/.rift-std/lib"
"$compiler" build --release -o rift .
"$compiler" build --release -o rift-component components
"$compiler" build --release -o rift-database database
unset GYR_STD GYR_LIB
make check test
```

## Verify a distribution

```sh
make package source
.venv/bin/python scripts/verify-package.py dist/rift-*-source.tar.gz dist/rift-*-macos-aarch64.tar.gz
```

Choose the host suffix that matches your platform. The verifier checks the
archive hash, file list, file modes, every bundled source file against
the checkout, the target architecture of all four executables and the embedded version. On
the native host it starts the extracted CLI from another working directory,
initializes and validates a configuration, then checks a Wasm component,
a trusted LuaJIT plugin and SQLite together. On Unix it repeats that check
through a symlink.
The Windows CI job also runs the extracted proxy as three Raft voters. To
repeat the storage checks from a Windows checkout, install
`tests/requirements-quic.txt` with pip and run
`python tests/cluster_storage.py --binary PATH/TO/rift.exe`. The test uses
temporary directories and loopback ports. It checks exclusive locking, a
full-cluster crash, corrupt checkpoints, backup, failed replacement and
recovery into a new group.

## Release checks

The tag must match `v` followed by the contents of `VERSION`. CI builds the
six distributions and source archive. The Java workflow tests four Maven
modules, packages the client and Paper jars, and compiles a consumer against
the assembled repository. Run the independent workflow and client harness
tests with `python3 -m unittest discover -s tests -p 'test_*.py'`.

To check a full set locally, put the seven archives and their individual
checksums in one directory. Run `python3 scripts/java-maven.py package dist`
after the [Java build](network-java.md), then `python3 scripts/release.py dist`.
The [assembler](../scripts/release.py) checks each manifest, copies the
tested proxies from the archives and creates `SHA256SUMS`. Verify with
`(cd dist && sha256sum --check SHA256SUMS)`. Tagged and nightly jobs attest
the complete set before publication. The documentation site merges tagged
Maven repositories, excluding nightly copies of development versions.
