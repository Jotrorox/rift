# Permissions on Paper and Pumpkin

The Gyr proxy owns the [permission store](permissions.md). RiftPerms on
Paper and the native Pumpkin plugin fetch ranked rules over
[QUIC messaging](messaging.md#connect-a-client) and evaluate them locally.
Both include the backend name, its optional service group, world, dimension
and game mode in each check. By default, custom context calculators only
affect the local backend. You can share selected keys with the proxy.

Use the [Java API](network-java.md) or [Rust and C clients](permissions-clients.md)
to integrate another server. The clients all speak the proxy's native messaging protocol.

For a disposable local network, [run `rift dev`](install.md#start-a-development-proxy).
It creates a TLS broker, one backend identity and a dashboard for editing
in-memory permissions. Each run prints the client settings.

For a server that Rift starts, [`permissions = true`](managed-servers.md#install-permissions)
installs the Paper plugin and connects it. The steps below are for backends
that you start yourself.

## Connect a backend

1. Configure [profile forwarding](authentication.md) so the proxy and game
   server use the same UUID. Pumpkin's offline UUIDs differ from Rift's.
   Restrict the backend port to the proxy.
2. Enable the messaging listener with a certificate whose SAN matches the
   name the backend will verify. Give each backend a separate token and
   principal. For example, add this entry to `messaging.principals` for a
   backend named `lobby`.

   ```lua
   {
     name = "server.lobby",
     token_env = "RIFT_LOBBY_TOKEN",
     publish = {
       "rift.perms.revision", "rift.perms.subject.get",
       "rift.perms.groups.get", "rift.perms.group.get",
       "rift.perms.hello", "rift.perms.command",
     },
     subscribe = { "rift.perms.update", "rift.perms.update.>" },
   },
   ```

3. Set `RIFT_LOBBY_TOKEN` in the proxy environment and supply the same secret
   as `RIFT_BUS_TOKEN` to this backend. Use a high-entropy secret, for example
   the output of `openssl rand -hex 32`. Install the issuing CA's public PEM
   file on the backend. Keep the private key on the proxy.
4. Configure the plugin or set the corresponding backend environment variables.
   Explicit settings take precedence. Relative CA paths resolve from the
   plugin's data directory. An absolute path works for either plugin.

| Backend variable | Paper setting | Pumpkin setting | Example |
| --- | --- | --- | --- |
| `RIFT_SERVER_NAME` | `server` | `server` | `lobby` |
| `RIFT_SERVER_GROUP` | `group` | `group` | `lobbies` (optional) |
| `RIFT_BUS_ADDRESS` | `bus.address` | `address` | `127.0.0.1:7443` |
| `RIFT_BUS_ADDRESSES` | `bus.address` (comma-separated) | `addresses` (TOML array) | `east:7443,west:7443` |
| `RIFT_BUS_SERVER_NAME` | `bus.server_name` | `server_name` | `rift.internal` (defaults to the host) |
| `RIFT_BUS_CERT` | `bus.certificate` | `ca` | `/srv/lobby/ca.pem` |
| `RIFT_BUS_TOKEN` | `bus.token_env` | `token_env` | The setting names the variable containing the secret |

A comma-separated `RIFT_BUS_ADDRESSES` takes precedence over `RIFT_BUS_ADDRESS`.
For managed launches, Rift supplies the advertised broker followed by up to
30 endpoints from `messaging.failover`. The cluster can have up to 255
members regardless of how many brokers appear in the connection list.

[Managed instances](managed-servers.md) can request a per-launch bus login
with `messaging = { preset = "backend" }` in their launch configuration.
`permissions = true` includes this preset and installs the plugin.
Rift passes the server name, group, assigned `RIFT_SERVER_PORT`, endpoints,
TLS name, token and absolute path to the public PEM directly to the child.
Leave the matching plugin settings unset so each instance uses its own
identity. When the broker uses a CA-issued certificate, set
`messaging.ca` on the proxy to the issuing CA's public PEM. This lets
Pumpkin verify the certificate chain with the same trust root as Paper.
The proxy copies only public certificates into `rift-bus.pem`.

For a configured `server.NAME` principal, `preset = "backend"` also supplies
the permission grants, network requests and `rift.server.state`. Use the
explicit lists above to limit access. A preset does not confer control rights.

### Restrict the grants

- The first two grants enable player checks. They expose compiled rules for
  any UUID. Only give them to trusted backends.
- `rift.perms.groups.get` supplies the group directory for Paper command
  completion, tab sorting and Vault. `rift.perms.group.get` lets Vault read
  group rules and metadata.
- `rift.perms.hello` reports the client's loaded revision. Subscribe to
  `rift.perms.update` and `rift.perms.update.>` for changes and forced
  resynchronization. Polling still works with only the two read grants.
- `rift.perms.register` allows plugin permission discovery. Enable
  `register_permissions: true` in Paper or `register_permissions = true`
  in Pumpkin. Paper announces plugin declarations. Pumpkin looks up command
  nodes and checks seen while running. The registry tracks descriptions,
  declaring plugins and default policies separately from grants.
- `rift.perms.apply` accepts typed mutations and dry runs. A player actor
  must be on the calling server and authorized for the operation. Without
  a player, this requires `control = true`. The control-only `rift.perms.sync`
  requests a refresh from every replica. Give these exact subjects only to
  callers that need them.
- Omit `rift.perms.command` on read-only deployments. This subject requires
  a literal grant. A wildcard grant never enables it. A `server.NAME`
  principal may only act for a player currently on that backend at the
  receiving proxy. The proxy checks the player's verb and escalation grants.
  To send `/rp` through the backend's command service on a network that
  handles `/perms` at the proxy, set
  [`network.commands.rp = false`](network-protocol.md#proxy-commands).
- Commands without a player require **both** `control = true` and the literal
  command grant. This gives console-level permission management to the token
  holder. Reserve it for trusted automation, or a backend that must support
  Vault writes or backend-console commands. The proxy records `bus:NAME` as
  the actor. Remote commands cannot import or export files.
- For player transfers, directories and messaging from Java plugins, see
  [the Java client guide](network-java.md).

## Report custom contexts

For example, a backend can tell the proxy that a player is inside the spawn
region. A rule can then grant access to another server from that region.
Only trust a backend to report values it is allowed to decide.

1. List up to 64 distinct calculator keys in the proxy's `permissions`
   table. Grant `rift.perms.context` literally to the matching `server.NAME`
   principal. A wildcard or `control = true` alone cannot grant this action.

   ```lua
   permissions = {
       report_contexts = { "region", "tag" },
       groups = {
           default = { permissions = {
               ["workshop.enter"] = { value = true, contexts = { region = "spawn" } },
           } },
       },
       access = { workshop = { permission = "workshop.enter" } },
   },
   ```

2. Set `report_contexts: [region, tag]` in RiftPerms' YAML, or
   `report_contexts = ["region", "tag"]` in Pumpkin's TOML. Both lists
   default to empty. Register a [Java calculator](network-java.md#local-permissions-and-contexts)
   or a [Pumpkin calculator](../adapters/pumpkin/examples/regions.rs).
   The adapters recalculate and send a replacement approximately every four
   seconds while the player is online. Each report expires after 12 seconds.

The proxy accepts reports only for a currently attached local player's UUID.
A switch, disconnect or allowlist change invalidates the report. Values
stay in memory on the receiving node. Expired values stop matching even
when the backend is offline. Use a positive rule to grant access so losing
the report also removes access. The keys `server`, `group`, `world`,
`dimension` and `gamemode` are reserved.

Other clients can request `rift.perms.context` with a body such as
`{"uuid":"…","contexts":{"region":"spawn","tag":["event","red"]},"ttl_ms":12000}`.
The optional TTL accepts 500–15,000 ms. A report holds up to 256 distinct
key-value pairs. Keys accept up to 64 ASCII letters, digits or characters
from `-_.:`. Each value can use up to 256 UTF-8 bytes, including spaces.
Control characters, semicolons and equals signs are excluded. An empty
object clears the report immediately. Invalid reports leave the previous
values and their original deadline unchanged.

Permission metadata uses separate limits. A metadata key, prefix or
suffix can occupy up to 256 UTF-8 bytes. A metadata value can occupy
up to 1,024 UTF-8 bytes. Use typed mutations for values that would exceed
the 1,024-byte command line limit together with the rest of the arguments.

## Paper

Build from the source distribution with JDK 21.

```sh
(cd java && ./gradlew build)
```

Copy `java/paper/build/libs/RiftPerms-<version>.jar` into `plugins/`. Use the
shaded jar with that exact filename. Start or restart Paper. The plugin
writes [config.yml](../java/paper/src/main/resources/config.yml) to
`plugins/RiftPerms/`. It targets the Paper 1.21 API and uses entity
schedulers for player updates. Avoid installing multiple plugins that
replace a player's permissible.

RiftPerms loads the snapshot during pre-login. When another plugin uses
legacy login or spawn events, RiftPerms installs a Bukkit permissible at
the earliest event priority for those checks. Otherwise it installs the
permissible at the start of join. This keeps Paper reconfiguration available
and lets Paper choose when to create the player. Bukkit attachments
and their child grants take precedence. Otherwise a matching Rift rule decides
the check. An undefined node falls back to the Bukkit default. If Paper
changes its internal permissible field and injection fails, the plugin logs
the error and Bukkit retains its own behavior for that player.

The backend `/rp` command sends the arguments to the proxy and renders its
formatted reply. Tab suggestions use locally cached grants, visible players,
groups and installed plugins' permission names. The proxy checks each
command again. A timeout can occur after a change took effect. Review the
audit log and committed revision before retrying.

### Optional Paper features

- Enable `chat.enabled` to format chat. The format accepts `{name}`,
  `{display_name}`, `{group}`, `{prefix}`, `{suffix}` and `{message}`. Grant
  `rift.chat.color` to let a player use legacy color codes in their message.
  Enable `tab.enabled` for player list names and `tab.sort` for ordering by
  primary group weight on Paper 1.21.2 or newer.
- With PlaceholderAPI installed, `placeholders` enables `%rift_prefix%`,
  `%rift_suffix%`, `%rift_primary_group%`, `%rift_meta_title%`,
  `%rift_has_permission_build.place%` and `%rift_in_group_builder%`. Replace
  the key, node or group in the last three examples. Expansion reads are local.
- With Vault installed, `vault.enabled` registers its Permission and Chat
  providers. Vault's API is synchronous. Group lookups, uncached offline
  players and writes can wait up to the configured request timeout. Writes
  default to off. To enable them, configure the console grant above and
  `vault.writes: true`. A world-specific write has both server and world
  contexts. A write without a world is global. The proxy places a prefix
  or suffix ten above the highest existing priority of that kind, including
  inherited entries, with `vault.decoration_priority` (default 100) as the
  minimum. The trusted `--vault` option on these metadata commands replaces
  the previous `plugin:vault` entry in the same scope. Clearing the value
  removes only that entry. A conflicting slot at the maximum signed 32-bit
  priority causes the write to fail.

## Pumpkin

Native Rust plugins share the server's types. Build both on the same host
with the same Rust compiler, target, matching features and source revision.
The [adapter manifest](../adapters/pumpkin/Cargo.toml) pins Pumpkin
`ae36c3a56059a82147cf52ffd55bf6e256f81107`. The independent binary used
by the proxy's protocol tests comes from another revision. Use a separate
matching build for the plugin. These commands assume that the pinned
Pumpkin source is available at `../Pumpkin`. The integration test uses
Rust 1.100.0.

```sh
cargo build --locked --release --manifest-path ../Pumpkin/Cargo.toml -p pumpkin
cargo build --locked --release --manifest-path adapters/pumpkin/Cargo.toml
```

Install `adapters/pumpkin/target/release/librift_permissions_pumpkin.so`
in the matching server's `plugins/` directory. macOS uses the `.dylib`
extension. Windows uses `rift_permissions_pumpkin.dll`. Restart the server
with plugins enabled. The adapter reads
`plugins/data/rift-permissions-pumpkin/config.toml` or the environment
above. With no address configured, the first run creates a template.

Configure matching Velocity forwarding in `pumpkin.toml`. Use the value of
Rift's forwarding secret in the protected backend configuration.

```toml
[plugins]
enabled = true

[networking.proxy]
enabled = true

[networking.proxy.velocity]
enabled = true
secret = "<shared forwarding secret>"
```

The adapter overrides Pumpkin's player permission event for defined
answers. Otherwise Pumpkin keeps its default. The local permission
`rift:perms` controls access to the backend command and defaults to operator
level three. Players still need the corresponding `rift.perms.*` grants
on the proxy. The plugin displays Adventure replies and uses the proxy's
plain text if Pumpkin cannot render a component.

### Use the service from another Pumpkin plugin

Depend on the adapter with `default-features = false` and
`features = ["pumpkin-api"]`. This omits the plugin entry point. Look up
the service after the provider has loaded.

```rust
use rift_permissions_pumpkin::service;

if let Some(perms) = service(context).await {
    let allowed = perms.check_player(player, "build.place").unwrap_or(false);
    let groups = perms.groups_player(player);
    let meta = perms.meta_player(player);
}
```

The service also exposes `revision`, `is_available`, `subject`, `contexts`,
`add_context_calculator`, `refresh_contexts` and `command`. Keep the calculator
handle alive while registered. Callbacks run during checks and must be fast
and thread-safe. Call `perms.permissions()` to obtain the shared
[Rust permission service](permissions-clients.md#rust-permissions) for typed
mutations and change listeners. The provider owns its network runtime.

## Refresh and outages

The proxy publishes a snapshot before forwarding a login or transfer.
Clients subscribed to `rift.perms.update.>` can reuse a matching UUID on
the same connection after checking the peer, start time, revision, next
expiry and forced sync counter against the current revision watch. The
pending cache holds up to 1,024 snapshots or 8 MiB for one minute. Pending
data cannot answer checks or reach the offline cache until the backend
requests that player. Disconnects discard pending snapshots.

Both plugins prefetch a snapshot at login, wait up to `join_timeout_ms`
(default 2,000), and track the player until departure. Unfinished logins
expire after a minute. A background worker checks for revision, expiry and
proxy restart changes every second. It fetches up to 16 subjects per
request and splits oversized batches. A subject that cannot fit on its own
is denied. Set `messaging.max_payload_bytes` large enough for the largest
compiled subject. The default request timeout is 5,000 ms.

Choose `offline_policy` in the plugin configuration. Both plugins resolve
relative paths from their own data directories.

| Policy | Behavior during an outage |
| --- | --- |
| `deny` (default) | Deny checks without a usable snapshot. |
| `last_snapshot` | Read `snapshot_file` (default `replica.json`) on startup and keep it current as snapshots change and at shutdown. |
| `fallback_file` | Load emergency rules from `fallback_file` (default `fallback.json`) at startup. A missing or malformed file fails setup. |

A disk snapshot contains one revision and a list of compiled subjects.
The clients ignore unreadable caches, mixed revisions and duplicate UUIDs.
They remove inactive entries after ten minutes while connected. The format is
shared with the Rust and C clients. Give each running plugin its own file.

For example, set `offline_policy: fallback_file` in Paper or
`offline_policy = "fallback_file"` in Pumpkin. Save the following JSON as
`fallback.json` to allow every player to use spawn while the proxy is away.

```json
{
  "groups": [{
    "name": "default",
    "nodes": [{"kind": "permission", "key": "essentials.spawn", "value": true}]
  }],
  "users": [{
    "uuid": "0123456789abcdef0123456789abcdef",
    "nodes": [{"kind": "permission", "key": "helpdesk.reply", "value": true}]
  }]
}
```

These files contain permission data. Protect them like server configuration.
Offline rules honor absolute expiry times, but a client can miss revocations
until it reconnects. A successful write response indicates acceptance. In a
replicated store a change can still be pending. Review the committed revision
and audit log.

## Verify the integrations

Build the proxy and Java jars first. Install the [QUIC test dependencies](development.md).
The following commands exercise both Java jars, the standalone Pumpkin
client, the Rust SDK and the C ABI. They use ephemeral certificates, loopback
backends and temporary proxies. The supervisor issues real per-instance logins.
The first broker rejects these credentials so each client must try the next
advertised endpoint. The Java suite also checks player packets, all typed
permission edits, managed instance events and leadership transfer between
three proxies. Build `rift-component` next to `rift` to include the Wasm
component inventory, logs, restart and lifecycle notifications.

The directory test starts voting proxies 254 and 255 in a full cluster
configuration. The 253 learners stay offline.
The test targets a remote player on the last proxy, checks delivery in
the game connection and verifies backend failover and state reports.

```sh
cargo test --locked --manifest-path sdk/backend/Cargo.toml --workspace
cargo build --locked --manifest-path sdk/backend/Cargo.toml --workspace
cargo build --locked --manifest-path sdk/backend/Cargo.toml -p rift-permissions-client --example backend
cargo test --locked --manifest-path adapters/pumpkin/Cargo.toml
cargo build --locked --manifest-path adapters/pumpkin/Cargo.toml --no-default-features --example probe
python3 tests/permissions_backends.py --binary ./rift --java --sdk sdk/backend/target/debug \
  --pumpkin adapters/pumpkin/target/debug/examples/probe
```

To test the shaded plugin against Paper 26.3 or 26.4.1, use a JDK 25 or newer and
an existing Paper runtime containing `server.jar`, `libraries/`, `versions/`,
`cache/` and an accepted `eula.txt`. The test copies those files to a
temporary directory, starts a loopback world and uses a separate Bukkit
plugin to check forwarded identities, contexts and live permission edits.
It leaves the source server and its worlds unchanged. Add `--protocol 779`
for 26.4.1.

```sh
python3 tests/permissions_paper.py --binary ./rift \
  --server-dir /path/to/configured-paper \
  --plugin "java/paper/build/libs/RiftPerms-$(cat VERSION).jar"
```

For the native Pumpkin test pass the matching server executable and plugin library.
The optional `regions` example is a second native plugin. It uses the service
to report `region=spawn` within 128 blocks of the world spawn. The test starts
a temporary world and verifies a forwarded login, a custom calculator,
proxy reports, command access, revocation and restoration on the same connection.

```sh
cargo build --locked --release --manifest-path adapters/pumpkin/Cargo.toml \
  --no-default-features --features pumpkin-api --example regions
python3 tests/permissions_pumpkin.py --binary ./rift \
  --server ../Pumpkin/target/release/pumpkin \
  --plugin adapters/pumpkin/target/release/librift_permissions_pumpkin.so \
  --regions adapters/pumpkin/target/release/examples/libregions.so
```
