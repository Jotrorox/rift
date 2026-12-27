# Changes

## 1.0.0-gyr

The Gyr implementation replaces the previous proxy and its build system.
The version identifies the new distribution. Start with a new configuration
and a separate data directory. Keep a copy of existing worlds and state.

- One Gyr task owns each Minecraft session. Login, switching, packet
  translation, encryption and independent compression thresholds share the
  same connection state. A pending transfer keeps the current world active.
- Lua configuration supports routing, hooks, command completion, timers,
  player interfaces and live reload. WebAssembly components run in a
  separate Gyr executable built from the same checkout.
- Components can defer player decisions, read authenticated profile
  properties and return command tooltips. Permission edits, managed
  server controls, broker requests and durable stream writes need
  [explicit import grants](docs/plugins.md#install-a-wasm-component).
- [Chat moderation](docs/authentication.md) supports unsigned sessions
  and recovery after denied signed messages. Permission gates control
  self-service and privileged in-game transfers.
- The [dashboard and CLI](docs/admin.md) support group-scoped operators,
  remote files, structured definitions, permission previews and live worker
  management. The HTTP services and metrics endpoint can change on reload.
- Managed games support development mode, scaling, moves, host maintenance,
  cache warming and [live incremental backups](docs/backups.md). On Linux
  and macOS a keeper can supervise named games and group instances across
  restarts. `shutdown all` stops them too.
- Clusters can add learners, promote voters and witnesses, transfer leadership
  and recover when a majority returns. Raft can also coordinate
  [shared configuration](docs/cluster-configuration.md), [player history,
  templates, stores and audit](docs/shared-data.md), durable streams, leases
  and a global login cap. Failed peers lose stale claims. A rolling restart
  hands eligible clients off to another proxy. Portable backups initialize
  a new cluster.
- [Managed hosts](docs/managed-peers.md) can place service groups across
  peers with instance and memory budgets. They can sync Git templates,
  download game software and [mirror backups to S3](docs/backups.md#mirror-snapshots-to-s3).
- The optional [database worker](docs/database.md) supports SQLite,
  PostgreSQL and MariaDB, with standby takeover and transactional copies.
  When the worker is installed, `rift init` enables SQLite to preserve
  player history and languages. The directory retains the 4,194,304 most
  recent accounts. Address recording can be disabled independently.
- [Lua services](docs/host-services.md) include persistent storage, outbound
  HTTP and leader jobs. [Remote decisions](docs/remote-decisions.md) cover
  login, initial routing, transfers and kicks.
- Managed games receive individual [broker identities](docs/messaging.md).
  They can report map properties and stop new admissions independently.
  Permission edits publish a retained change feed and live updates.
- The optional [LuaJIT runtime](docs/plugins-lua.md) runs trusted plugins in
  separate processes. Workers support log tails, replacement, backoff and
  explicit file access. Proxy logs support structured and journal output.
- Releases include sources, tests, licenses, the Gyr workers, the
  [guest SDKs](docs/plugins.md#guest-sdks), the [Java network client](docs/network-java.md)
  and [backend permission adapters](docs/permissions-backends.md). Both
  Linux architectures also have static musl builds. SDKs include
  [Rust and C clients](docs/permissions-clients.md) and Java and Rust test
  implementations. Release jobs build standalone jars and a Maven archive.

### Deployment changes

Use `rift init` and copy settings deliberately. The old schema, plugin
manifests, compiled plugins and persisted state have no automatic upgrade
path. Use the supported [LuckPerms import](docs/permissions.md) where
appropriate. Start new cluster storage with a consistent membership list.

Each game host runs its own Rift process. To share a managed server, name
its owner and explicitly export it on that peer. This replaces the old
standalone remote controller. A remote game server can still be an ordinary
TCP backend. Keep the proxy, workers and cluster peers on the same release.

The translator connects the 42 protocols from 1.12 through 26.3 in both
directions. The eight older protocols still work with matching backends.
Review the [content substitutions and limitations](docs/translation.md#what-players-get)
before moving a live world.
