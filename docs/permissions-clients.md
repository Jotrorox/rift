# Backend clients

The [backend SDK workspace](../sdk/backend/README.md) connects applications
to a running Gyr proxy. It includes a standalone QUIC bus library, a
permission resolver, an asynchronous permission client, a test double and
a C shared library. Paper plugins use the [Java API](network-java.md).

## Connect

Use the [backend setup and grants](permissions-backends.md#connect-a-backend)
for the proxy, CA and environment variables. A configured backend with
the following grants can use the examples below.

```lua
{
  name = "server.lobby",
  token_env = "RIFT_LOBBY_TOKEN",
  preset = "backend",
  publish = { "game.chat", "game.echo", "game.jobs.>" },
  subscribe = { "game.chat", "game.jobs.>", "_INBOX.server.lobby.>" },
}
```

Supply the matching token to the backend in `RIFT_BUS_TOKEN`. Set
`RIFT_BUS_ADDRESS`, `RIFT_BUS_SERVER_NAME`, `RIFT_BUS_CERT` and
`RIFT_SERVER_NAME`. An optional `RIFT_SERVER_GROUP` sets the group
context. For cluster failover set `RIFT_BUS_ADDRESSES` to a comma-separated
list of endpoints. Read and write permissions expose other players' data.
Use [individual grants](permissions-backends.md#restrict-the-grants) to
reduce access. An operation acting for a live player must reach the proxy
that currently hosts that player.

For [managed instances](managed-servers.md), configure
`messaging = { preset = "backend" }` on the launch entry. The supervisor
supplies the backend identity, endpoints, certificate path and token.
For a private CA, set `messaging.ca` on the proxy to the issuing CA's public
PEM file. The Rust client and Pumpkin use that CA to verify the broker.

## Java

With JDK 21, use the [hosted Maven repository](https://jotrorox.github.io/rift/maven/)
or a local checkout's `java/build/maven` directory after running
`(cd java && ./gradlew publishAllPublicationsToReleaseRepository)`.
Set the Gradle property `riftVersion` to the selected release version
without the leading `v`.

```kotlin
repositories {
    maven { url = uri("https://jotrorox.github.io/rift/maven/") }
    mavenCentral()
}
val riftVersion = providers.gradleProperty("riftVersion").get()
dependencies {
    implementation("io.github.jotrorox.rift:rift-client:$riftVersion")
    testImplementation("io.github.jotrorox.rift:rift-test:$riftVersion")
}
```

For a standalone application, supply a player UUID as `id`. Keep the
bus and client open for the life of the application. This example waits
for one snapshot outside the game thread.

```java
import io.github.jotrorox.rift.messaging.MessagingClient;
import io.github.jotrorox.rift.permissions.client.PermissionsClient;

try (var bus = MessagingClient.builder().fromEnvironment().build();
     var client = PermissionsClient.builder().messaging(bus).fromEnvironment().build()) {
    client.playerJoined(id).join();
    System.out.println(client.check(id, "build.place"));
    client.playerLeft(id);
}
```

Paper plugins use `rift-api` as a compile-only dependency and get the
running services from RiftPerms. The [Java guide](network-java.md) covers
automatic player tracking, typed mutations and network events.

Enable `groupDirectory(true)` on a standalone client and grant
`rift.perms.groups.get` to populate `groups()`. Subscribe with
`client.onGroups(() -> refresh(client.groups()))` to read a newly
installed directory on the event thread. Keep the returned subscription
and close it when finished. The corresponding `GroupsUpdatedEvent`
includes the revision. For formatted command replies, pass a list of
arguments to `command` and read the optional Adventure JSON in
`CommandReply.component()`. The `text()` fallback is always available.

Java's `load` and Rust's `pre_login` can prepare a player before the join
callback. Both clients validate and reuse [pushed login snapshots](permissions-backends.md#refresh-and-outages).
Call `playerJoined` or `join` to continue tracking, then `playerLeft` or
`leave` on disconnect.

## Rust messaging

Point Cargo at the SDK directories in your checkout. The paths in this
example assume a project next to the Rift repository.

```toml
[dependencies]
rift-messaging = { path = "../rift/sdk/backend/messaging" }
rift-permissions = { path = "../rift/sdk/backend/permissions" }
rift-permissions-client = { path = "../rift/sdk/backend/permissions-client" }
tokio = { version = "1", features = ["macros", "rt-multi-thread"] }

[dev-dependencies]
rift-permissions-testing = { path = "../rift/sdk/backend/testing" }
```

Inside a Tokio runtime, await subscription acceptance before publishing.
The echo request needs a responder on `game.echo`.

```rust
use rift_messaging::{Client, SubscriptionScope};
use std::time::Duration;

let bus = Client::from_environment().await?;
let mut chat = bus.subscribe_scoped("game.chat", None, SubscriptionScope::Local).await?;
bus.publish("game.chat", "hello".into()).await?;
let message = chat.recv().await?;
let echo = bus.request("game.echo", message.payload, Duration::from_secs(2)).await?;
assert_eq!(echo.payload.as_ref(), b"hello");
bus.close();
```

`subscribe` defaults to cluster scope. A queue name selects one subscriber
in that queue for each message. A live subscription reopens after reconnect
but cannot recover messages sent while disconnected. A request allocates a
broker inbox. For a manually addressed reply, subscribe to
`Client::private_inbox("lobby", "orders.1")?` before using
`publish_with_reply`. The responder must be allowed to publish to that inbox.

For retained work, configure a [stream](messaging.md#retained-streams),
then use `stream_publish`, `consumer`, `fetch` and `ack`. Each fetch accepts
1 through 256 records, and the pending acknowledgement window accepts
1 through 65,536. Reuse
the consumer name and settings across reconnects. Call `delete_consumer`
only when its durable position can be discarded. The
[live example](../sdk/backend/permissions-client/examples/backend.rs)
runs a consumer and checks acknowledgement behavior.

## Rust permissions

Start a client on a Tokio runtime, then pair each login with a leave. Keep
the client and listener handles alive for as long as needed.

```rust
use rift_permissions::{ContextSet, Tristate, Uuid};
use rift_permissions_client::{Client, Config, RiftPermissions};

let client = Client::start(Config::from_environment()?)?;
let player = Uuid::parse("0123456789abcdef0123456789abcdef")?;
let changes = client.on_change(Box::new(|event| {
    println!("revision {} by {}", event.revision, event.actor);
}));
let fresh = client.join(player).await;
let active = ContextSet::of("world", "spawn")?;
let granted = client.check(player, "build.place", &active) == Tristate::True;
println!("fresh={fresh} granted={granted}");
client.leave(player);
drop(changes);
client.shutdown()?;
```

`join` waits up to the join timeout. A false result means a proxy snapshot
was unavailable. Use `subject` to distinguish a missing snapshot from an
undefined permission on a valid subject. The `RiftPermissions` trait answers
`check`, `meta`, `primary_group`, `groups` and `group_list` locally.
`on_change` observes committed operations. `on_snapshot` observes local
snapshot replacements. Keep callbacks short and hand blocking operations
to your own worker.

Use `client.command(Some(player), "check Builder build.place")` for a
plain command line. To forward server arguments, call
`client.command_args(Some(player), args)` with a `Vec<String>` excluding
the command name. Both replies expose `accepted`, `revision` and `text`.
The argument-list reply also carries an optional Adventure JSON `component`.

For a typed write, construct a `Change` and supply the acting player's UUID.
A missing actor requires a control principal with the exact write grant.

```rust
use rift_permissions::{Change, Node, SubjectRef};

let change = Change::SetNode {
    subject: SubjectRef::User(target),
    node: Node::permission("build.place", true)?,
};
let preview = client.preview(Some(actor), change.clone()).await?;
println!("{} proposed effects", preview.count);
let result = client.apply_with_reason(Some(actor), change, Some("Builder role".into())).await?;
println!("{} operations at revision {}", result.ops, result.revision);
```

A preview reads the current store without committing. If `result.queued`
is true, the write is still awaiting cluster commitment. A true
`subjects_truncated` means the affected-subject list is incomplete.
Low-level consumers can use `Replica::apply_update` to detect missed
revisions or truncated events and refetch every cached subject. The
managed client handles refreshes automatically. A timeout does not
establish whether a write took effect. Inspect the revision and audit log
before retrying a mutation. `register` replaces this principal's plugin
declarations, `fetch_groups` requests a typed directory and `report_context`
refreshes the proxy's lease on allowed custom contexts. A control client
can request a full refresh with `resync`.

For isolated plugin tests, construct a `rift_permissions_testing::TestPermissions`
with `builder().group(...).user(...).track(...).build()`. It implements
the same `RiftPermissions` trait and also exposes synchronous
`preview_now` and `apply_now` methods.
See [the test cases](../sdk/backend/testing/tests/testing.rs).

## C ABI

Build from the repository root with a Rust 2024 toolchain.

```sh
cargo build --locked --release --manifest-path sdk/backend/Cargo.toml -p rift-permissions-ffi
```

Include [rift_perms.h](../sdk/backend/ffi/include/rift_perms.h) and link
`rift_perms` from `sdk/backend/target/release` (or your configured Cargo target
directory). The library is `librift_perms.so` on Linux, `librift_perms.dylib`
on macOS and `rift_perms.dll` on Windows.

```c
#include "rift_perms.h"

int may_build(const uint8_t player[16]) {
    char *error = NULL;
    rift_perms *perms = rift_perms_connect("{}", &error);
    if (!perms) {
        rift_perms_free(error);
        return 0;
    }
    rift_perms_join(perms, player);
    int result = rift_perms_check(perms, player, "build.place", "{\"world\":\"spawn\"}");
    rift_perms_leave(perms, player);
    rift_perms_close(perms);
    return result == 1;
}
```

A long-lived server should share one handle across players. Pass UUIDs as
16 bytes in network order. The optional actor in `rift_perms_apply` is a
NUL-terminated UUID string. Pass UTF-8 strings and release every returned
string, including errors, with `rift_perms_free`.

| Function | Contract |
| --- | --- |
| `rift_perms_connect` | Read a JSON configuration. `{}` uses the environment. A configuration error returns null and an owned message. Connection failures retry in the background. |
| `rift_perms_join` | Wait for a snapshot. Returns 1 for a fresh result, 0 for offline policy and −2 for invalid input. |
| `rift_perms_check` | Return 1 for true, 0 for false, −1 for undefined and −2 for missing data or invalid input. |
| `rift_perms_meta` | Return owned JSON with prefix, suffix, metadata and primary group, or null. |
| `rift_perms_revision` | Return the newest observed revision. |
| `rift_perms_apply` | Block for a [typed change](../tests/fixtures/permissions/wire-change-set-node.json). Pass the fixture's inner `json` object. Returns 0 and an owned result on acceptance, −1 on failure or −2 for invalid arguments. Check the result's `queued` flag before assuming the change committed. |
| `rift_perms_subscribe` | Receive UUID, revision and your context pointer on local snapshot changes. The callback and context must remain valid until close. |
| `rift_perms_leave` | Stop tracking a player and remove the active snapshot. |
| `rift_perms_close` | Shut down the worker, flush the disk policy and free the handle once all callers have finished. |
| `rift_perms_free` | Release a returned string. Null is accepted. |

Keep callbacks brief and copy the UUID bytes before returning. Do not join,
apply or close from a callback.

## Offline configuration

The C JSON config also deserializes as `rift_permissions_client::Config`.
Explicit fields override the environment. The `token_env` field names the
variable containing the token.

```json
{
  "address": "127.0.0.1:7443",
  "server_name": "rift.internal",
  "ca": "certs/ca.pem",
  "token_env": "RIFT_BUS_TOKEN",
  "server": "lobby",
  "join_timeout_ms": 2000,
  "request_timeout_ms": 5000,
  "offline_policy": {"mode": "last_snapshot", "path": "replica.json"}
}
```

Other choices are `{"mode":"deny"}` (default) and
`{"mode":"fallback_file","path":"fallback.json"}`. The adapters use the
same [disk formats and expiry rules](permissions-backends.md#refresh-and-outages).
Run the [end-to-end suite](permissions-backends.md#verify-the-integrations)
to exercise the Rust example and load the C library against a live proxy.
