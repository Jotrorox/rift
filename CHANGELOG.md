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
- The proxy includes local server supervision, templates, service groups,
  scaling, stopped-server backups, permission storage, queues, QUIC messaging
  and optional Raft coordination. A proxy can [wake games on a trusted
  peer](docs/managed-peers.md). Named persistent servers on Linux and macOS
  can stay up through a proxy restart. The dashboard and CLI share operator APIs.
- Clusters can add learners, promote voters and witnesses, transfer leadership
  and recover when a majority returns. Raft can also coordinate
  [shared configuration](docs/cluster-configuration.md), durable streams
  and named leases.
- [Managed hosts](docs/managed-peers.md) can place service groups across
  peers with instance and memory budgets. They can sync Git templates,
  download game software and [mirror backups to S3](docs/backups.md#mirror-snapshots-to-s3).
- The optional [database worker](docs/database.md) supports SQLite,
  PostgreSQL and MariaDB, with standby takeover and transactional copies.
- [Lua services](docs/host-services.md) include persistent storage, outbound
  HTTP and leader jobs. [Remote decisions](docs/remote-decisions.md) cover
  login, initial routing, transfers and kicks.
- Releases include sources, tests, licenses, the Gyr workers, the
  [guest SDKs](docs/plugins.md#guest-sdks), the [Java network client](docs/network-java.md)
  and [backend permission adapters](docs/permissions-backends.md).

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
