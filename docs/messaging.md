# Messaging

Rift routes binary messages between Lua callbacks, registered components and
authenticated QUIC clients. [Cluster peers](clustering.md) exchange live
subscriptions. Retained streams can live on one proxy or
[replicate across a cluster](#replicated-streams).

Choose the [login and grants](bus-logins.md) for a service, look up a
[built-in request or event](messaging-subjects.md), or inspect [journal
recovery and consumer positions](messaging-storage.md). Client libraries
are available for [Java](network-java.md) and [other backend
integrations](permissions-clients.md).

## Run a local handler

A handler can receive player events without opening a messaging port. The
[local example](../examples/messaging.lua) also answers requests on `game.echo`. Put the following in `rift.lua`.

```lua
return {
  listeners = { public = "127.0.0.1:25565" },
  backends = { lobby = "127.0.0.1:25566" },
  routes = { public = "lobby" },
  admin = { listen = "127.0.0.1:9091" },
  messaging = {
    subscriptions = {
      { subject = "game.echo", queue = "echo-workers" },
      { subject = "rift.events.players", scope = "local" },
    },
  },
  on_message = function(m)
    if m.subject == "game.echo" and m.reply then
      rift.publish(m.reply, m.payload)
    elseif m.subject == "rift.events.players" then
      rift.publish("game.presence", m.payload)
    end
  end,
}
```

```sh
export RIFT_ADMIN_TOKEN="$(openssl rand -hex 32)"
./rift check rift.lua
./rift --config rift.lua
```

From another shell with the same admin token, run `./rift admin bus` or
`./rift admin bus subscriptions`. The latter lists each pattern, queue group,
scope, source and pending count. Try `./rift admin bus publish game.echo hello`
to see the number of accepted deliveries. The CLI accepts user subjects
outside `rift` and sends no reply address.

`rift.publish(subject, payload, reply)` returns the number of enqueued
deliveries. Omit the third argument for a one-way publication. Payloads are Lua
strings and may contain zero bytes. A callback receives one table per matching
subscription.

| Field | Meaning |
| --- | --- |
| `subject` | Actual subject of the publication |
| `payload` | Original bytes |
| `reply` | Reply subject, or `nil` |
| `principal` | Authenticated publisher name, or `nil` for internal messages |
| `subscription` | Pattern that matched the publication |
| `queue_group` | Group name, or the empty string for fan-out |

The [player event](messaging-subjects.md#events) is JSON. It identifies
the connection and player, names the current server and reports the
visibility rule. A switch also includes the previous server. A visibility
change includes the previous viewer permission. Use these events to refresh
a local roster or application cache.

Reloading a callback preserves its configured queues. Changes to the
top-level `messaging` settings require a restart. Omitting `messaging` or
setting it to `false` leaves the network listener off. Local publishers can
still reach local callbacks.

## Connect a client

Add the following fields inside `messaging` to accept QUIC connections over
UDP. Use a PEM chain with the leaf first and a matching unencrypted P-256 or
Ed25519 private key in PKCS#8 or SEC 1 format. File paths are relative to the
Lua file. The client must trust the issuing CA and verify the host or IP in the
leaf certificate's subject alternative names.

```lua
listen = "127.0.0.1:7443",
certificate = "broker.pem",
private_key = "broker.key",
principals = {
  {
    name = "game-client",
    token_env = "RIFT_GAME_TOKEN",
    publish = { "game.>" },
    subscribe = { "game.>", "rift.events.players" },
  },
  {
    name = "worker",
    token_env = "RIFT_WORKER_TOKEN",
    subscribe = { "game.tasks.>" },
    publish = { "_INBOX.>" },
  },
},
```

Set each variable to a different high-entropy secret before running `check`
or starting the proxy. Use `openssl rand -hex 32` to generate each value.
Tokens must contain 32–1,024 bytes with no ASCII control characters. Keep
them stable across restarts and distribute each token only to its own client.
Each principal has separate publish and subscribe lists, both empty by default.
Rift accepts up to 1,024 manual principals and 1,024 distinct patterns per list.
For managed games the supervisor can issue a separate token on each
launch. See [automatic logins, environment variables and
failover](bus-logins.md#supervised-instances).

Subjects contain 1–1,024 visible ASCII bytes, with nonempty dot-separated
tokens. Patterns can use `*` for exactly one token or terminal `>` for one or
more remaining tokens. `game.>` covers `game.tasks` and `game.tasks.save`.
The bare subject `game` needs its own grant. A subscription fits only when one
grant covers the whole requested pattern. Names of principals, streams
and consumers contain 1–64 ASCII letters, digits, dots, underscores or hyphens.
A queue name can use up to 128 visible ASCII bytes except `*` and `>`.
Matching is case-sensitive.

* Every matching ungrouped subscription receives a copy. For each matching
  queue name the broker chooses one member, preferring local members and then
  the least recently served. `scope = "local"` keeps a subscription off the
  network between proxies. The default scope is `"cluster"`.
* A request creates a random broker inbox. Callers need publish access to the
  requested subject. Responders need publish access to the supplied inbox.
  A manually supplied reply address must be a literal `_INBOX.` subject that
  the publisher can subscribe to. Grant each owner its own prefix, for example
  `_INBOX.billing.>`. A broad inbox subscription can observe others' replies.
* Live delivery is at most once. There is no replay after a disconnect. An
  acknowledgement confirms broker acceptance. It gives no guarantee that an
  application processed the message. Order is defined within a publisher
  stream. Short-lived publishers can send a PING after a batch.
* A full QUIC subscriber queue terminates the subscription with an error.
  A full script queue drops its backlog and keeps the newest message.
  Slow remote consumers can also lose deliveries. Check `rift admin bus` and
  the aggregate `rift_bus_` metrics.

## Broker limits

All settings below are positive integers in the `messaging` table.

| Setting | Default | Maximum |
| --- | ---: | ---: |
| `subscription_capacity` | 1,024 | 1,024 |
| `max_subscriptions` | 65,536 | 65,536 |
| `max_subject_bytes` | 1,024 | 1,024 |
| `max_payload_bytes` | 1,048,576 | 1,048,576 |
| `max_connections` | 1,024 | 1,024 |
| `max_connections_per_principal` | 256 | 1,024 |
| `max_connections_per_address` | 256 | 1,024 |
| `max_streams_per_connection` | 128 | 128 |
| `handshake_timeout_ms` | 5,000 | 120,000 |
| `io_timeout_ms` | 30,000 | 120,000 |

Address limits count individual IPv4 addresses and IPv6 /64 prefixes.
Requests that need a reply inbox and active subscriptions share the local
`max_subscriptions` limit. This includes up to 1,024 configured script
subscriptions and 8,192 distinct component subscriptions shared across
active plugins. `subscription_capacity`
bounds the queued messages on each subscription and outbound peer route.
A registered subscriber releases its request buffer while waiting for messages.
`max_subject_bytes` applies to client subjects, reply addresses and filters.
Replicated streams require the same subject limit across peers.
The live broker shares each payload across subscribers and budgets 16 MiB for
queued payloads and 16 MiB for incoming frames and pull responses. The pool
holds up to 2,048 different live messages. Reaching a pool limit can reject an
operation before its individual size limit.

## Built-in requests

Send REQUEST with a JSON object and decode the reply MESSAGE as JSON.
A successful request has the shape `{"ok":true,"data":…}`. A service
failure returns `{"ok":false,"error":"…"}`. An unauthorized subject returns
a protocol ERROR. Most bodies accept up to 16 KiB. Permission requests
and rich player actions can use the broker limit.

| Family | What a client can do |
| --- | --- |
| [Network](messaging-subjects.md#network-api) | Discover servers, list online players and queue a transfer to a server or group |
| [Players](messaging-subjects.md#player-api) | Read directory and history, set a language, send messages, titles and action bars, broadcast to a group, kick or transfer |
| [Server state](messaging-subjects.md#server-state) | Report phase, properties and a self-requested drain through `rift.server.state` |
| [Permissions](permissions.md#messaging-and-change-delivery) | Fetch compiled rules, register nodes, report context, submit typed edits and follow changes |
| [Control](messaging-subjects.md#control-subjects) | Page through status and connections, inspect or operate the proxy, managed fleet, templates, plugins and cluster |
| [Events](messaging-subjects.md#events) | Follow current activity on `rift.events.>` and refresh state after reconnecting |

Use exact grants for sensitive operations. A `players` or `control` flag
alone grants no subjects. See [authority and
routing](messaging-subjects.md#grants-and-routing) for the additional
checks and the portions of the namespace reserved for the proxy.

## Retained streams

For a standalone broker, add the following inside `messaging` with a
listener and principals. The example uses a durable job queue, a separate
journal for reports and a memory-only queue for hints.

```lua
storage_path = "bus.bin",
streams = {
  jobs = {
    subjects = { "game.tasks.>" },
    max_messages = 256,
    max_bytes = 1048576,
    max_payload_bytes = 65536,
    max_consumers = 32,
  },
  reports = {
    subjects = { "game.reports.>" },
    storage_path = "reports.bin",
    sync_on_write = false,
  },
  hints = { subjects = { "game.hints.>" }, storage_path = false },
},
```

Omit both storage paths for an in-memory stream. A stream inherits the
broker's file when it omits its own `storage_path`. Set a different file
for an independent journal or `false` to opt out. The parent directories
must already exist. By default, Rift waits for a disk flush before replying.
With `sync_on_write = false` it replies after the operating system accepts
the write. A crash can lose acknowledged work. Set this option per stream
or at broker level for a common default.

Use STREAM_PUBLISH explicitly. It stores a record without also publishing it
live. Each stream has its own sequence starting at 1. Its subject list must
cover the subject, and the same principal grants as live messaging apply.
Built-in services cannot be stored. Connect publishers and consumers to
the same proxy for local streams.

Open a consumer with a name, filter, start sequence, acknowledgement wait and
pending limit. Use start 0 for the oldest available record. The filter must
fit both the caller's subscription rights and the stream's patterns. Reopen
with the same settings to resume. Consumers are scoped to the principal name.
Renaming or reassigning a principal affects ownership of the stored cursors.

FETCH returns the available records without waiting for new ones. It
redelivers expired pending records first and then reads newer matching
records up to the batch and pending limits.
Acknowledge each sequence only after processing it. Out-of-order ACKs are
allowed. A non-pending sequence produces an error. Restarting a local broker
makes unacknowledged records eligible for redelivery. Consumers should tolerate
duplicate work. Retention wins over pending acknowledgements. When a byte or
count limit is reached, the oldest records and their pending entries expire.
Delete a consumer to reset its cursor and pending deliveries.

Configure up to **1,024 user streams**. For each one, `subjects` accepts up
to 1,024 distinct patterns. Omitting it selects `>`. An explicit empty list
is invalid.

| Per-stream setting | Default | Maximum |
| --- | ---: | ---: |
| `max_messages` | 100,000 | 10,000,000 |
| `max_bytes` | 64 MiB | 16 GiB |
| `max_payload_bytes` | Smaller of `max_bytes` and the broker payload limit | Same |
| `max_consumers` | 128 | 65,536 |

The byte charge for each retained record is its payload plus the subject,
reply address and 32 bytes. A record must fit by itself. Each stream evicts
its own oldest records as it fills. The broker allocates the record ring,
consumer directory and pending entries as traffic arrives. Plan for the
retained data, indexes, consumer state and extra space during growth and
snapshot installation. The configured limits do not reserve memory or disk.

One principal can own a quarter of the configured consumers on a stream,
rounded down with a minimum of one. Use `ack_wait_ms` of 1–3,600,000 and
`max_ack_pending` of 1–65,536. The broker checks the caller's current subscribe
grants on each pull, ACK and deletion.

The separate [permission change feed](messaging-storage.md#permission-change-feed)
uses the reserved stream and subject `rift.perms.changes`. Each proxy owns
its own feed and cursors. Use `messaging.changes_path` to select its file or
`false` to keep it in memory. It does not consume any user stream quota.

Local storage appends checksummed changes and periodically replaces a
checkpoint. The adjacent lock file prevents two writers from
opening the same store. `./rift admin bus streams` shows each range,
payload bytes, pending count and storage status. See [journal format and
recovery](messaging-storage.md#journal-format) for space planning and
failure handling.

### Replicated streams

With [durable cluster state](clustering.md), a stream without a file or
replication setting runs in memory on the current leader. A client on any
peer can publish, fetch and acknowledge work on the same queue. An election
empties these streams, including their consumers and sequence counters.

For work that must survive an election, set `replicated = true` on a
stream. Configure the following under `messaging` on every member,
including witnesses and learners. Choose the durable streams before
bootstrapping the cluster.

```lua
streams = {
  jobs = { subjects = { "game.tasks.>" }, replicated = true },
  hints = { subjects = { "game.hints.>" } },
},
```

To replicate by default, set `messaging.replicated_streams = true` and
omit `messaging.storage_path`. Individual streams can still opt into memory
with `replicated = false` or `storage_path = false`. On a Raft group a
per-stream path also selects replication. Raft stores these records under
`cluster.storage_path` on each member and leaves the named file untouched.
Use either `replicated` or `storage_path` on a stream. The broker-level
`messaging.storage_path` still selects a local journal for streams that
inherit it. Deferred sync applies only to local file writes.

Use the same stream names, patterns and effective limits on every peer.
Replicated definitions form part of the cluster identity. An incompatible
peer cannot join or open an existing store. A peer can serve these queues
without configuring a broker listener, certificates or principals under
`messaging`. The cluster connection still uses mutual TLS. During rolling
upgrades the shared memory service and extended limits require cluster
feature activation. Keep client requests within the earlier limits until
all members support the new format.

The receiving proxy authenticates the client. The leader runs memory
operations while it holds a quorum lease. It commits durable operations
through Raft before replying, including FETCH. This lets concurrent workers
on different peers share one consumer. The leader and each replica apply
the grants supplied by the receiving proxy.
Assign each principal name to the same owner across all brokers. A change
to a broker's subscription grants can block that caller from fetching,
acknowledging or deleting an existing consumer.

After an election, pending records in replicated streams are eligible for
immediate redelivery.
A late ACK can still succeed if its sequence remains pending. Earlier ACKs
survive the election, including ones received out of order. Restarting one
follower in the same term preserves delivery deadlines. If a reply is lost
or times out, the operation may already have committed. Include a stable
job identifier and make handlers safe to run more than once.

At startup the broker listener waits for the cluster's first quorum.
If the proxy later loses quorum, shared operations return ERROR and
local stream statistics may be stale. Shared memory statistics reflect
records only on the leader. Use `./rift admin bus streams` to check the
`shared`, `replicated`, `sync_on_write` and `unavailable` fields, or monitor
`rift_bus_streams_replicated` and `rift_bus_streams_unavailable`.
Each broker shares 128 pending reply slots between replicated requests and
remote backend permission checks, within its memory budget.
The leader stages up to 512 durable operations and 4 MiB at a time. A client
operation waits up to the smaller of five seconds and `io_timeout_ms`.
This includes up to 500 ms for a follower to catch up before submission.
Live publications continue to use normal subscription delivery.

The [three-proxy test](../tests/cluster_streams.py) exercises concurrent
consumers, leader failure, a replica catching up from a snapshot, quorum
loss and a full restart. To measure disk and resident memory on your
machine, run `build/venv/bin/python tests/cluster_capacity.py --binary ./rift`.
This [capacity test](../tests/cluster_capacity.py) exercises four configured
streams and restarts a learner while players hold seats and wait in a queue.

## Wire protocol

Use QUIC v1 and ALPN `rift-messaging/1`. On client bidirectional stream 0,
send exactly one AUTH frame and finish the sending half. Wait for OK before
opening operation streams. Failed authentication closes the connection.
The transport uses a 60-second idle timeout and 15-second keepalives.

All integers are unsigned big endian. Frame each body with its byte count as
a `u32`. The count includes the one-byte opcode and excludes the length
prefix. Acceptable body lengths are 1–1,114,112 bytes. Each `str` is a `u16`
byte count followed by that many bytes. Use an empty string for no reply or
queue. The payload consumes the rest of the body and can be empty.

| Opcode | Name | Fields after opcode | Response |
| ---: | --- | --- | --- |
| 1 | AUTH | token:str | OK |
| 2 | OK | none | — |
| 3 | ERROR | code:u16, message:str | — |
| 4 | PUBLISH | subject:str, reply:str, payload | No success response |
| 5 | PUBLISH_ACK | subject:str, reply:str, payload | OK |
| 6 | SUBSCRIBE | pattern:str, queue:str, optional scope:u8 | OK then MESSAGE frames |
| 7 | MESSAGE | subject:str, reply:str, payload | — |
| 8 | PING | none | OK |
| 9 | REQUEST | timeout_ms:u32, subject:str, payload | One MESSAGE or ERROR |
| 10 | STREAM_PUBLISH | stream:str, subject:str, reply:str, payload | STORED |
| 11 | STORED | sequence:u64, timestamp_ms:u64 | — |
| 12 | CONSUMER_OPEN | stream:str, name:str, filter:str, start_sequence:u64, ack_wait_ms:u32, max_ack_pending:u32 | OK |
| 13 | CONSUMER_FETCH | stream:str, name:str, limit:u32 | DELIVERY frames then OK |
| 14 | DELIVERY | sequence:u64, timestamp_ms:u64, count:u32, subject:str, reply:str, payload | — |
| 15 | ACK | stream:str, name:str, sequence:u64 | OK |
| 16 | CONSUMER_DELETE | stream:str, name:str | OK |

PUBLISH, PUBLISH_ACK and PING may be pipelined on one stream. Use a separate
stream for every other operation. SUBSCRIBE scope is 0 for cluster (default)
or 1 for local. Cancel a subscription by resetting the stream or sending
QUIC STOP_SENDING for the reply. Finishing the sending half alone leaves
it subscribed. REQUEST accepts 1–120,000 ms.
FETCH accepts 1–256 records. Timestamps count milliseconds since the Unix
epoch. ERROR closes the operation stream. Code 1 indicates denied access and
code 2 covers protocol errors, capacity, timeouts and missing responders.

The [independent client tests](../tests/bus_gyr.py) include a complete QUIC
client, temporary certificates, byte framing and restart checks.

```sh
python3 -m pip install aioquic==1.2.0
python3 tests/bus_gyr.py --binary ./rift
```
