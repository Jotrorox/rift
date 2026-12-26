# Messaging

Rift routes binary messages between Lua callbacks, registered components and
authenticated QUIC clients. [Cluster peers](clustering.md) exchange live
subscriptions. Retained streams can live on one proxy or
[replicate across a cluster](#replicated-streams).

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

Rift publishes JSON on `rift.events.players` with `event` (`join`, `switch` or
`leave`), `name`, `uuid` and `server`. Reloading a callback preserves its
configured queues. Changes to `messaging` require a restart. Omitting
`messaging` or setting it to `false` leaves the network listener off.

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
Rift accepts up to 32 principals and 32 patterns per list.

Subjects contain 1–255 visible ASCII bytes, with nonempty dot-separated
tokens. Patterns can use `*` for exactly one token or terminal `>` for one or
more remaining tokens. `game.>` covers `game.tasks` and `game.tasks.save`.
The bare subject `game` needs its own grant. A subscription fits only when one
grant covers the whole requested pattern. Names of principals, queues,
streams and consumers contain 1–64 ASCII letters, digits, dots, underscores or
hyphens. Matching is case-sensitive.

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
| `subscription_capacity` | 64 | 128 |
| `max_payload_bytes` | 1,048,576 | 1,048,576 |
| `max_connections` | 64 | 128 |
| `max_connections_per_principal` | 16 | 128 |
| `max_connections_per_address` | 32 | 128 |
| `max_streams_per_connection` | 16 | 64 |
| `handshake_timeout_ms` | 5,000 | 120,000 |
| `io_timeout_ms` | 30,000 | 120,000 |

Address limits count individual IPv4 addresses and IPv6 /64 prefixes.
Requests and subscriptions share 256 local subscription slots. There are up to
32 configured script subscriptions and 32 dynamic component subscriptions.
The live broker shares each payload across subscribers and budgets 16 MiB for
queued payloads and 16 MiB for incoming frames and pull responses. The pool
holds up to 2,048 different live messages. Reaching a pool limit can reject an
operation before its individual size limit.

## Built-in requests

Use REQUEST with one JSON object, up to 16 KiB, and read the returned MESSAGE
payload as JSON. Success has the shape `{"ok":true,"data":...}`. A malformed
argument or unavailable operation produces `{"ok":false,"error":"..."}`.
An unauthorized subject produces a protocol ERROR. Built-in requests run at
the receiving proxy. They can look up remote players or send them actions.
Manual publication to a service needs a reply address.

A principal always needs an explicit publish grant. Additionally,
`rift.control.*` requires `control = true` and `rift.players.*` requires
`players = true`. Prefer individual grants. A subscriber needs `control`
for any pattern intersecting the control, player, network, permission,
node or server namespaces. External publication to `rift.events`,
`rift.node` and `rift.server` is reserved for Rift.

| Subject | Request fields and result |
| --- | --- |
| `rift.network.servers` | Optional `server` filter. Returns backends with group, state, players and capacity |
| `rift.network.players`, `rift.players.list` | Optional `server` and `prefix`. Returns names, UUIDs, servers, peers, protocols, public visibility (`listed`) and optional viewer permission (`visible_to`) |
| `rift.network.player`, `rift.players.get` | `player` or `target` respectively. Returns one player or `null` |
| `rift.players.names` | Optional `server` and `prefix`. Returns an array of names |
| `rift.players.lookup` | `target`. Returns one [local directory record](database.md#player-directory), including the last IP address, or `null`. Requires the exact publish grant |
| `rift.players.search` | Optional `prefix` and `limit` from 1 to 100. Returns recent local directory records. Requires the exact publish grant |
| `rift.players.set_language` | `target` and `language`, a tag or `null` to follow the client. Returns whether the change was saved. Requires the exact publish grant |
| `rift.players.message`, `rift.players.kick` | `target` and `text` or `reason`. Returns whether the action was accepted |
| `rift.players.broadcast` | `text`. Returns local recipient count and also forwards to connected peers |
| `rift.players.transfer` | `target` and `server`. Returns whether the move was queued |
| `rift.network.connect` | `player` and `server`. Without `players`, only `server.NAME` may move its own local players |
| `rift.perms.revision` | `{}` returns the committed revision. `{"watch":true}` returns `revision`, next expiry `expires` (zero if none) and proxy start time `started` |
| `rift.perms.subject.get` | `uuid` returns compiled player rules. `uuids` accepts 1–16 UUIDs and returns the rules in request order |
| `rift.perms.groups.get`, `rift.perms.group.get` | `{}` lists group names, display names and weights. Pass `name` to the singular request for a group's compiled rules or `null` |
| `rift.perms.command` | `line` without `/perms` and local player UUID `actor`. Requires a literal grant and a matching `server.NAME`. Omitting `actor` requires `control`. Returns `accepted`, `revision` and `text` |
| `rift.perms.context` | `uuid`, `contexts` and optional `ttl_ms` replace [allowlisted player contexts](permissions-backends.md#report-custom-contexts). Requires a literal grant for the current `server.NAME`. Returns `true` |
| `rift.control.status`, `rift.control.cluster`, `rift.control.plugins` | `{}` for proxy, peer or plugin state |
| `rift.control.servers`, `rift.control.groups` | `{}` for managed server and group state |
| `rift.control.templates` | `{}` for local [Git and software installation status](templates.md) |
| `rift.control.sync` | `source` names a Git checkout. Returns whether the sync was queued |
| `rift.control.download` | `template` and optional boolean `refresh`. Returns whether the download was queued |
| `rift.control.maintenance`, `rift.control.drain` | Boolean `enabled`. Drain also requires `backend`. Changes the local proxy |
| `rift.control.transfer` | `backend` and a `target` or local `connection_id` |
| `rift.control.start`, `stop`, `restart`, `remove` | Use the `rift.control.` prefix and pass `name` |
| `rift.control.create`, `rift.control.reload` | `group` to create a server or `{}` to queue a reload |

Targets accept names and dashed UUIDs. Text and reasons fit in 2,048 UTF-8
bytes. Treat network directory access and compiled permissions as privileged
data. Managed commands and player moves report acceptance, so check the
resulting state separately. See [backend permission grants](permissions-backends.md#restrict-the-grants)
and [the Java client guide](network-java.md).

## Retained streams

For a local queue, add the following inside a broker with a listener and
principals. The parent directory must exist. Omit `storage_path` for a
memory-only queue that resets when the process exits.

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
},
```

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

There are at most four streams. The defaults and ceilings per stream are 256
records, 1 MiB of payloads and 32 consumers. `max_payload_bytes` defaults to
the smaller of the stream and broker byte limits. Each principal can own
one quarter of a stream's configured consumers, rounded down with a minimum
of one. Choose a wait of 1–3,600,000 ms and a pending limit of 1–64.

Local file storage writes and flushes a checksummed checkpoint
before acknowledging changes. It atomically replaces the file and syncs its
directory. This favors small queues with modest write rates. A slow disk can
delay other proxy traffic. The adjacent `.lock` file prevents concurrent use.
Keep the directory private. Back up the data file and use the same stream
names and compatible limits when restoring. Rift rejects unreadable or corrupt
checkpoints and disables retained operations after a write failure. Fix the
storage problem and restart the proxy. `./rift admin bus streams` reports each
stream's retained bytes, sequence range, consumer count and pending deliveries.

### Replicated streams

To let clients connect through any proxy, configure
[durable cluster state](clustering.md) and add these fields inside
`messaging` on **every** member, including witnesses and learners.
Enable this before bootstrapping the cluster. Omit `messaging.storage_path`.
Raft stores the records, consumer positions, pending deliveries and
acknowledgements in each member's `cluster.storage_path`.

```lua
replicated_streams = true,
streams = {
  jobs = {
    subjects = { "game.tasks.>" },
    max_messages = 256,
    max_bytes = 1048576,
    max_payload_bytes = 65536,
    max_consumers = 32,
  },
},
```

Use the same stream names, patterns and effective limits on every peer.
They form part of the cluster identity. An incompatible peer cannot join
or open an existing store. A peer can replicate these queues without
configuring a broker listener, certificates or principals under `messaging`.
The cluster connection still uses mutual TLS. Existing local files are
independent of the replicated journals.

The receiving proxy authenticates the client. The leader orders each
operation through Raft and replies after the majority commits it. This
includes FETCH, so concurrent workers on different peers can share one
consumer. Every replica checks the grants supplied by the receiving proxy.
Assign each principal name to the same owner across all brokers. A change
to a broker's subscription grants can block that caller from fetching,
acknowledging or deleting an existing consumer.

After an election, pending records are eligible for immediate redelivery.
A late ACK can still succeed if its sequence remains pending. Earlier ACKs
survive the election, including ones received out of order. Restarting one
follower in the same term preserves delivery deadlines. If a reply is lost
or times out, the operation may already have committed. Include a stable
job identifier and make handlers safe to run more than once.

At startup the broker listener waits for the cluster's first quorum.
If the proxy later loses quorum, replicated operations return ERROR and
local stream statistics may be stale. Use `./rift admin bus streams` to check the
`replicated` and `unavailable` fields, or monitor
`rift_bus_streams_replicated` and `rift_bus_streams_unavailable`.
Each broker allows up to 128 waiting requests within its memory budget.
The leader stages up to 64 operations and 4 MiB at a time. A client
operation waits up to the smaller of five seconds and `io_timeout_ms`.
This includes up to 500 ms for a follower to catch up before submission.
Live publications continue to use normal subscription delivery.

The [three-proxy test](../tests/cluster_streams.py) exercises concurrent
consumers, leader failure, a replica catching up from a snapshot, quorum
loss and a full restart. To measure disk and resident memory on your
machine, run `build/venv/bin/python tests/cluster_capacity.py --binary ./rift`.
This [four-proxy test](../tests/cluster_capacity.py) fills all four journals
and restarts a learner while players hold seats and wait in a queue.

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
or 1 for local. Cancel a subscription by resetting the stream. Finishing the
sending half alone leaves it subscribed. REQUEST accepts 1–120,000 ms.
FETCH accepts 1–64 records. Timestamps count milliseconds since the Unix
epoch. ERROR closes the operation stream. Code 1 indicates denied access and
code 2 covers protocol errors, capacity, timeouts and missing responders.

The [independent client tests](../tests/bus_gyr.py) include a complete QUIC
client, temporary certificates, byte framing and restart checks.

```sh
python3 -m pip install aioquic==1.2.0
python3 tests/bus_gyr.py --binary ./rift
```
