# Measuring Rift

The [loopback benchmark](../tests/bench.py) starts an independent Python
Minecraft protocol fixture, a driver and the chosen Rift executable. It
measures the cost of connecting, logging in, exchanging play traffic and
answering server-list pings. All addresses are local. The driver checks
the response bytes so an early disconnect cannot count as a fast login.

## Reproduce a run

Use a release build, Python 3.11 or newer, and a quiet machine. A full
run transfers nearly a GiB of payload each for the direct and proxy
throughput cases, plus the corresponding echoes.

```sh
make build
python3 tests/bench.py --binary ./rift --report build/bench.json
```

The default run releases clients in groups of 1, 4, 16, 64 and 256. It
makes 2,048 measured connections per group size for each of six scenarios.
There are 51,200 proxied attempts and 10,240 direct control attempts,
plus separate warm-ups and bulk transfers. For a smaller smoke run, use
the following command.

```sh
python3 tests/bench.py --binary ./rift --attempts 128 \
  --burst-sizes 1,16,64 --skip-throughput --report build/smoke.json
```

| Scenario | What the driver verifies |
| --- | --- |
| `direct` | Log in to the fixture and echo a play packet without the proxy |
| `rift` | Repeat through a default backend route |
| `hostname` | Match a hostname route before login |
| `lua` | Invoke the Lua routing callback |
| `lua_init` | Invoke a routing callback after initializing a table in the configuration |
| `status_cached` | Read a warm status reply, verify a unique pong and check cache counters |

The `lua_init` table is initialized once per configuration generation.
The setup fixture uses offline Minecraft protocol 47 with compression off.
Setup latency ends at the checked echo or status response. Each wave also
checks a terminal packet and EOF, or a status pong and EOF. This lets the
fixture finish the stream and reduces local source port exhaustion.
A measured attempt is never retried. The default deadline is five seconds.
A failed attempt or callback makes the command exit unsuccessfully after
it writes the report. The Lua and cached-status scenarios also check
that their expected callbacks and cache hits were recorded.

## Interpret the report

Read the success count and `errors` before comparing percentiles. The
nearest-rank latency percentiles include successful connections only.
The JSON records driver and binary hashes, host details, interpreter
version, burst statistics and changes in proxy counters. On Linux, it
also samples process CPU and resident memory. CPU percentages use one
logical CPU as 100%.

For the direct and default proxy scenarios, the driver times 1,000
round trips after warm-up. It measures bulk throughput three times each
for one connection carrying 64 MiB and 16 concurrent connections carrying
16 MiB each. It checks every payload and reports the median rate in
MiB/s. The reported rate counts the payload sent in one direction.

The driver and fixture share CPU, the network stack and the ephemeral
port range with the proxy. Use identical machines, operating systems,
settings and test revisions for comparisons. In particular, a loopback
setup rate cannot predict the number of people a live Minecraft world
can support. Authentication latency, compression, translation, packet
sizes and plugin callbacks all affect live results. Use the
[monitoring guide](monitoring.md) and a representative game workload to
set admission limits.

## Compare Rift and Velocity

The [comparison harness](../tests/compare_velocity.py) runs fresh proxy
processes in alternating order against the same loopback Minecraft
fixture. Use Python 3.11 or newer and a Java runtime compatible with the
[pinned Velocity build](../tests/velocity.json). The smoke run used JDK 25.
The download helper verifies the jar's length and SHA-256 on both fetches
and cache hits.

```sh
make build
python3 scripts/fetch_velocity.py
python3 tests/compare_velocity.py --binary ./rift \
  --velocity-jar build/velocity/velocity-4.2.0-30.jar \
  --workers 1 --trials 3 --require-success --report build/velocity.json
```

Use `--java /path/to/java` to select the runtime and `--work-dir` with
a new directory to retain the proxy configurations and logs. A trial
includes warm-up, bursts of logins and a sustained workload over
established connections. Check the successful logins and verified echoes
before comparing latency or throughput. `--require-success` exits with
an error if measured requests fail. Process CPU and resident memory
samples require Linux `/proc`.

The fixture uses offline protocol 47. Rift runs on one executor, so keep
`--workers 1` for the one-worker comparison. This measurement excludes
world simulation, online verification, compression and translation. Keep
the report with the executable hashes, runtime versions and workload
settings when comparing revisions.

## Shared terrain

When two or more players are on the same backend, Rift can reuse a
decompressed chunk packet. It compares the declared length, packet type
and complete compressed bytes, including the zlib checksum. Each player
gets a private copy for translation. Two columns at the same coordinates
with different block or light data still go through separate decoders.

The proxy keeps at most 64 columns, with a combined data limit of 10 MiB.
It only saves play-state terrain between 16 and 128 KiB that compresses
to at most 32 KiB. Entries expire in insertion order. When fewer than
two players remain on the proxy it clears the index and keeps the storage
available for reuse. The [simultaneous transfer test](../tests/pumpkin_crowd.py)
reports the number of repeated columns on each visit.

## Concurrent players

Use [the sustained connection test](../tests/stress.py) to check a different
question. It keeps all players connected at the same time and sends each a
distinct sequence of play packets. At the configured limit, the next
connection must be refused and all the original players must remain usable.
The test waits for every reservation to clear, then repeats the run with
the same player names. It checks connection, admission, queue and backend
counters through an independent metrics listener. On macOS and Linux, it
also prints the resident size of the proxy at the start and after each wave.

```sh
make stress
python3 tests/stress.py --binary ./rift --players 32768 --waves 1 --rounds 3 --source-port 1024 --dual
```

The test defaults to 1,024 players in two waves. Each process needs a
file descriptor limit of at least twice the player count plus room for
listeners and metrics. The driver and the proxy also use local source
ports. The 32,768-player example binds the driver's IPv4 connections starting
at port 1024, skipping occupied ports. It needs at least 32,768 free ports
and over 131,072 open files system-wide. Use a smaller count on a host
where either limit is too low.
Choose a range outside the host's automatic allocation range. The `--dual`
option splits outgoing connections from Rift between IPv4 and IPv6 loopback
backends to reduce pressure on the ephemeral port range. It requires both
address families. Even after the proxy reports
zero active sessions, closed connections in `TIME_WAIT` can still occupy
local ports. Let these clear between large runs, especially when the driver,
proxy and fixture share a host. Run this workload on an isolated test machine.
The server fixture uses offline login and small echo packets.

### Check session pool capacity

On a dedicated Linux test host with several GiB of spare memory, set a
per-process open-file limit of at least 70,000 and run the following check.
The driver spreads outgoing sockets over eight loopback addresses. The
proxy and driver each hold 65,535 sockets at once.

```sh
python3 tests/connection_capacity.py --binary ./rift
```

This checks admission, overflow rejection, responses across the session
pools and reuse after closing connections. It holds the sessions at
handshake. Use the play workload above to measure the cost of logged-in
players. Allow space for both sockets per session, message buffers and
translation state when sizing a production proxy.

## Concurrent broker connections

To check the [broker](messaging.md#broker-limits), install the QUIC test
dependencies and run the following command. The driver temporarily sets
the fixture's per-address and per-principal limits to 1,024. It authenticates
every client, holds 128 unfinished requests open on a single connection,
checks the reserved byte count and publishes through every connection.
It also fills the configured subscription limit, sends maximum-length subjects
and reply addresses, and verifies overflow rejection and slot reuse. The
full run needs enough memory for the client and proxy to hold 65,536 live
QUIC streams. Omit both options for a smaller check.

```sh
python3 tests/broker_capacity.py --binary ./rift --connections 1024 --subscriptions 65536
```

To hold more unfinished messages, add `--pending-clients N`. The driver
opens 128 streams on each of those clients and completes the messages
in batches after the proxy reports the expected number of reserved bytes.
This option increases the frame timeout to two minutes when N exceeds one.
Allow enough memory for both endpoints and use a quiet machine. The two
workloads run in sequence, so the unfinished messages are released before
the subscription test starts.
