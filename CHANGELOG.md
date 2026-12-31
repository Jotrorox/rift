# Changes

## 1.0.0-rc.1

This is the first release candidate for the Gyr proxy. If you run the Rust
proxy, keep your current installation and state intact. Start the candidate
in a separate directory and follow the [deployment changes](#deployment-changes)
before moving any players.

### Changes since the first Gyr builds

- [Protocol translation](docs/translation.md) covers Minecraft 26.4 and
  26.4.1. Their clients can join servers from 1.12 onwards, and older
  clients can join their servers. Online logins use the new X25519 key
  exchange.
- Set [`permissions = true`](docs/managed-servers.md#install-permissions) on
  a managed server or service group to install RiftPerms. Rift copies the
  matching jar at each launch, supplies the server's login and grants, and
  runs a private broker when no messaging listener is configured. Release
  archives include the jar.
- RiftPerms reconnects sooner after a proxy restart when its only broker
  is on `127.0.0.1`. Remote and multi-broker connections keep their existing
  timeouts. A failed restart preserves the private broker port that a
  running game needs to reconnect.
- Clustered saves check for unpublished edits on the submitting peer
  before committing a change. `cluster init` imports the configured
  operator history, and recovery discards unfinished private store uploads
  from the old cluster.
- The Java client and RiftPerms accept broker certificates whose key may
  only sign, such as those from `rift dev`. RiftPerms now logs why it
  cannot connect.
- [Service groups](docs/managed-servers.md) can grow inside their reserved
  port ranges without renaming existing games. Distributed groups can
  use spare ports on available hosts. Queued players keep their group seat
  while switching members. Players can withdraw a dispatched ticket
  during login. Queue limits and unused destinations can change live.
- [Standalone game hosts](docs/nodes.md) can run managed servers for one
  or more controllers. World moves preserve permissions and modification
  times on supported hosts. Games can inherit selected host variables.
- [Backups](docs/backups.md) can keep their only retained copy in S3.
  Local and remote repositories support sharing identical blocks across
  games.
- [Cluster upgrades](docs/clustering.md#rolling-upgrades) negotiate features
  before using new replicated formats. Peers compare live replica checksums
  and can repair divergent copies. New peer and witness launch commands
  verify the configured role. The release includes dedicated systemd units
  and a [Compose example](docs/deployment.md#compose).
- [Operator records](docs/admin.md#records-on-disk) can live in a separate
  directory or in memory. Transfer responses report whether the destination
  delivered a playable world. Ordinary backend names resolve when connecting.
  The dashboard adds release previews, scoped template controls, console
  commands and log cursors. Public status distinguishes unmeasured health.
- [Database connections](docs/database.md) support PostgreSQL primary
  selection and PostgreSQL and MariaDB Unix sockets.
- [Plugins](docs/plugins.md) and Lua scripts can manage servers and check
  the outcome of asynchronous operations. Per-plugin limits cover memory,
  storage, subscriptions and timers. A plugin's own translations are
  available in commands and menus.
- Commands follow enabled services and configured aliases. Localized
  completions include tooltips. Redrawing a menu preserves unchanged
  actions and its window ID. Successful recovery retains styled kick text.
- [Permissions](docs/permissions.md) support longer metadata, namespaced
  context keys and values with spaces. Backend integrations can fetch
  permissions before join. Paper adds contextual completions and rich replies.
- Disposable game groups reclaim failed slots after exhausting their
  retries. Login and `/hub` try eligible members and configured fallbacks
  when a destination is unavailable. Explicit login refusals still apply.
- Translation preserves the original item and its custom data when a
  client returns a matching substitute or copies it into another creative
  slot. Cross-version sessions can track more than 512 entities.
- The [permission audit](docs/permissions.md) retains older revisions and
  full batch operations. Offline names stay associated with their UUIDs
  after restart. LuckPerms imports handle more export formats and report
  skipped entries.
- [Raft](docs/clustering.md) supports durable storage on Windows x86-64.
  Existing groups can change player limits and peer timeouts in place.
  An alternate broker can keep [managed game logins](docs/bus-logins.md)
  working while a kept game's owner is offline.
- Unmanaged backends can be removed on reload while existing players stay
  connected. Successful file reloads appear in the rollback history.
- Rebuild hot-reloadable plugins with [Rust](docs/plugins-rust.md)
  `Plugin::reload` or [Go](docs/plugins-go.md) `rift.OnReload`. The SDKs
  reject changed settings when a handler is missing.
- After a PostgreSQL or MariaDB outage, the controller resumes once it
  verifies database ownership and the outcome of any pending write.
  Upgrade the [database worker](docs/database.md) with the controller.
- Reload with `SIGHUP` on Linux or macOS and Ctrl+Break on Windows.
  Manual maintenance and drain settings survive a reload. A configured permission can admit
  staff during maintenance. Use `rift check --strict` to validate host state
  and `rift dev` for a disposable local network.
- The default menu reply is local. Rift probes undeclared backend versions
  before login. Use `server_list = false` for backend replies and
  `translation = { detect = false }` to disable discovery. An unmatched
  hostname or unavailable backend still receives a menu reply and a pong.
- Route hooks run on raw connections. Use `on_handshake` for hostname and
  protocol. Login hooks can resolve an unmatched hostname. Transfers report
  the original game names, trigger and outcome even if a slot is reused.
  Player hooks require verified identities unless local development is
  explicitly enabled on loopback. Test session URLs require a test build.
- Player lookup, actions and interfaces work across proxies. Remote tab
  entries retain signed profile properties. Replicated permission edits can
  enter through a follower, and reloads reconcile Lua grants.
- Deployments compare shared configuration after evaluation on every peer.
  Changes that need a rolling restart can be staged. New members can fetch
  configuration, and a standalone installation can seed a group. A broker
  can advertise its own endpoints and delegate logins to an alternate.
- Managed registries and generation counters survive portable recovery.
  Controllers can view remote logs and send console commands. Host placement
  supports labels, measured resources and disk thresholds. Keepers can
  retain games indefinitely.
- Public status supports branding and backend panels, and omits hidden
  players from totals. The dashboard adds permission inspection, inheritance,
  track editing and change history. Web permission writes require a separate
  grant. Under `/ext`, the configuration's HTTP handler runs first, followed
  by registered persistent plugins. Handlers can inspect filtered headers,
  serve HTML and exchange up to 256 KiB in each direction.
- The release includes LuaJIT. Plugin worker pools support up to 16 workers,
  1,024 jobs and 4 MiB payloads. Metrics include plugin latency, worker
  restarts, Raft proposal times and individual peer lag.
- SQLite startup validates the player directory in pages. The startup
  watchdog accepts progress while checking a full directory. Upgrade
  `rift-component` and `rift-database` together with the proxy.
- A proxy can be configured for 65,535 simultaneous connections, 256 game
  listeners and 1,024 backend slots. The broker supports 1,024 clients,
  128 streams per connection, 65,536 subscriptions and 1,024-byte subjects.
  Permission stores can hold 65,536 groups and 4,096 tracks.
  The integration catalog includes five optional Spigot builds.

### Gyr migration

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

The translator connects the 44 protocols from 1.12 through 26.4.1 in both
directions. The eight older protocols still work with matching backends.
Review the [content substitutions and limitations](docs/translation.md#what-players-get)
before moving a live world.
