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
- The proxy includes local server supervision, templates, service groups,
  scaling, stopped-server backups, permission storage, queues, QUIC messaging
  and optional Raft coordination. A proxy can [wake games on a trusted
  peer](docs/managed-peers.md). Named persistent servers on Linux and macOS
  can stay up through a proxy restart. The dashboard and CLI share operator APIs.
- The Make build pins its Gyr toolchain. Each release includes the matching
  sources, examples, tests, component host and licenses.

### Deployment changes

Use `rift init` and copy settings deliberately. The old schema, plugin
manifests, compiled plugins and persisted state have no automatic upgrade
path. Use the supported [LuckPerms import](docs/permissions.md) where
appropriate. Start new cluster storage with a consistent membership list.

Each game host runs its own Rift process. To share a managed server, name
its owner and explicitly export it on that peer. The separate remote-node
controller, external database adapters, cloud backup uploader, old
language-specific SDK distributions and Java companion build have been
retired. A remote game server can still be an ordinary TCP backend.
Use the [WIT contract](wit/rift-plugin.wit) for component development.

The translator connects the 42 protocols from 1.12 through 26.3 in both
directions. The eight older protocols still work with matching backends.
Review the [content substitutions and limitations](docs/translation.md#what-players-get)
before moving a live world.
