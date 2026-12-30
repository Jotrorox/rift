# Test Rift with a headless Java client

[real_client.py](real_client.py) runs the game client with its own packet
decoder, registry loading and world processing. A Java agent supplies
headless window, rendering and audio implementations. The client uses
an offline profile and connects through a loopback observer. Use this
only with an offline test listener. For signed chat and online accounts,
see [authenticated acceptance](../docs/authentication.md#checking-online-login-and-transfers).

## Setup

Use Python 3.11 or newer on macOS or Linux. Supply the JDKs for the
versions you select. For example, set `RIFT_JAVA_21` to the absolute
path of the `java` executable in a JDK 21 installation for 1.21.11.
Older clients can require Java 8 or 17. Versions 26.x require Java 25.
By default the harness also looks in `~/.cache/rift-via/jdks/jdk<major>`.

Read the [Minecraft EULA](https://aka.ms/MinecraftEULA) before opting in
with `--accept-eula`. The commands below fetch game files, libraries
and the [headless tools](real_client_tools.json). The harness verifies
downloads against the launcher metadata or pinned checksums. Set
`RIFT_VIA_CACHE` to change the cache root. It stores verified clients,
server jars and run logs under `~/.cache/rift-via` by default.

```sh
make build
python3 tests/real_client.py --accept-eula setup 1.21.11
python3 tests/real_client.py --accept-eula selftest --binary ./rift --versions 1.21.11
```

## Check a complete connection

`selftest` starts a [matching vanilla server](servers.json) on loopback.
With `--binary`, it starts the selected Rift build with an ephemeral
listener in front of that server. Omit the option for a direct control
run. Each world receives console commands that exercise chat, inventory,
teleportation, weather, entities and effects. Two unique chat messages
bracket the commands. Both must reach the client, the server must log the
join and the connection must remain open until the test ends.

The default stay is 40 seconds. `--versions` accepts several versions
separated by spaces. `--log-dir` keeps client, server and proxy logs under
a chosen root. `--negative` adds direct version-mismatch and packet-decoder
controls so you can check that the harness catches failures. These controls
use a dedicated local test server.

## Verify world state through a transfer

With JDK 25 and the Python dependencies in `tests/requirements-quic.txt`,
run both 26.4 and 26.4.1 clients through the local proxy.

```sh
python3 tests/real_client_play.py --accept-eula --binary ./rift
```

Each client joins a vanilla 26.4 lobby and transfers to a 26.4.1 arena.
A read-only Java probe runs on the client thread. It checks loaded chunks,
a distinct block, an inventory item and a nearby entity in each world.
It also checks the title and emerald slot of a Rift menu on both sides
of the transfer. The log records each observation under `[rift-gameplay]`.
Rendering is headless, so these checks do not assess pixels or layout.

## Check an existing route

For a translated route, configure a compatible backend and specify the
client version explicitly. `--expect-chat` can be repeated to require
specific log output. Place the global `--json` option before the subcommand.

```sh
python3 tests/real_client.py --accept-eula --json join \
  --version 1.20.1 --address 127.0.0.1:25565 --stay 45 --strict
```

The observer forwards the target host and port in the handshake, follows
compression changes and records Join Game, disconnects and keep-alive
replies. Each run has a private game directory. The harness limits itself
to two simultaneous clients by default. Change `RIFT_REAL_CLIENT_SLOTS`
only if memory permits it. The default Java heap is 1 GiB per client.

Inspect the exit status and the retained logs. An early disconnect,
decoder exception, failed packet handler, missing expected chat or lost
keep-alive fails the run. `--strict` also fails on unclassified warnings.
The harness filters expected headless warnings from audio and rendering.
The result establishes network and world-loading behavior. It cannot
establish visual correctness or an online identity.

## Local checks without game files

```sh
python3 -m unittest discover -s tests -p test_real_client.py
python3 tests/session_gyr.py --binary ./rift
```

The first command checks metadata rules, packet observation and log
classification. The second runs the proxy launch path against a synthetic
backend, then checks the authenticated harness with generated keys and a
loopback session service. Neither command starts Minecraft.
