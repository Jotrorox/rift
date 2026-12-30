# Deploy Rift

Use an [archive or a local build](install.md) for the target operating
system and CPU. The proxy can route to an existing fleet of game servers
or launch [managed servers](managed-servers.md) on its own host. Each proxy
owns its own configuration and writable data directory.

## Prepare a service

Start with the [online example](../examples/online.lua) for public traffic.
Pick a listener address for the host, use reachable backend addresses, and
set up matching forwarding. An address of `127.0.0.1` always refers to the
network environment of the running proxy. Restrict backend access and
read the [deployment checklist](hardening.md).

Keep a distinct directory for world data, permission storage, cluster
state and [backups](backups.md). Use absolute paths when writable data
lives outside the configuration directory. Relative configuration paths
resolve beside the Lua file. Grant the service account read access to
the configuration and write access only where needed.

## systemd

The [unit](../examples/rift.service) expects an existing `rift` user and
group. Run the following installation commands as a system administrator
from the extracted Linux distribution.

```sh
install -m 0755 rift rift-component rift-database rift-luajit /usr/local/bin/
install -m 0644 RiftPerms-*.jar /usr/local/bin/
install -d -o root -g rift -m 0750 /etc/rift
install -m 0644 examples/rift.service /etc/systemd/system/rift.service
```

Install your reviewed configuration at `/etc/rift/rift.lua`, readable by
the `rift` group. Put service variables such as `RIFT_FORWARDING_SECRET`
and any operator tokens in `/etc/rift/environment`, owned by root with mode
`0600`. Use one `NAME=value` assignment per line. The unit runs `rift check`
with this environment before starting the proxy.

The unit cannot write to `/etc/rift`. Configure [`messaging`](messaging.md)
yourself before you set [`permissions = true`](managed-servers.md#install-permissions)
on a managed server, since the automatic private broker keeps its files there.

```sh
systemctl daemon-reload
systemctl enable --now rift
systemctl status rift
journalctl -u rift -f
```

The example keeps `/etc/rift` read-only and uses `/var/lib/rift` for
writable data. Edit the file as an administrator and let `--watch` load
it, or use `systemctl reload rift` to request a reload. For durable history
set [records_directory](admin.md#records-on-disk) to
`/var/lib/rift/operator-records` in the operator service settings. For
dashboard editing or [shared configuration](cluster-configuration.md), put
the Lua file under `/var/lib/rift` and update both unit commands. Treat
dashboard editors as trusted operators.

`KillMode=mixed` lets Rift drain players and stop managed children first.
Set the service stop deadline above the player drain and managed server
stop budgets. For service groups without a database, set `managed_state`
to a writable path such as `/var/lib/rift/instances.json`. Its default
location is beside the Lua file. If Linux cgroup controls are enabled, separately configure
delegation for the required controllers and a writable subtree as described
in [managed servers](managed-servers.md).

### Cluster peers and witnesses

Install one of the two cluster units as `/etc/systemd/system/rift.service`
on each machine. Both use the same binary and the `rift` account above.

| Unit | Startup check |
| --- | --- |
| [Serving peer](../examples/cluster/rift-cluster.service) | `rift peer` requires a cluster listener and a serving role. |
| [Witness](../examples/cluster/rift-witness.service) | `rift witness` requires this member in `cluster.witnesses`. |

These commands check the configured role before opening the listeners.
The ordinary `rift --config FILE` command still selects the role from Lua.
A witness stores the complete replicated data and opens only the peer and
operator endpoints. Each host needs its own private state directory.

1. Prepare `/var/lib/rift` and the configured `cluster.storage_path` on
   local storage, owned by `rift:rift` with mode `0700`. Place the launch
   source at `/var/lib/rift/rift.lua`. Keep its modules, CA, certificate
   and private key accessible to this service. Use a distinct certificate
   and name for each host.
2. Install a root-owned `/etc/rift/cluster.env` with mode `0600`. Include
   the variables named by the configuration, such as `RIFT_PEER`,
   `RIFT_CLUSTER_TOKEN`, `RIFT_FORWARDING_SECRET` and `RIFT_ADMIN_TOKEN`.
3. Follow the [cluster startup sequence](clustering.md#enable-durable-state)
   and start enough voters to reach quorum. Check `rift admin cluster`
   on each host. Configure subsequent starts with bootstrap disabled.
4. Use the [shared configuration workflow](cluster-configuration.md)
   for replicated edits. These units let Rift recover a committed deployment
   before validating the active file. They do not watch for local edits.

### Dedicated game hosts

For a host that only runs games, see [game-only hosts](nodes.md).
`rift node init` generates the setup. The [agent service](../examples/rift-node.service)
starts the host without joining it to the Raft group.

## Container

Tagged releases build an AMD64 and ARM64 image from the verified static
Linux archives and publish the joined image as `ghcr.io/jotrorox/rift:VERSION`.
Use the version without the leading `v`. Prereleases leave `latest` unchanged.
To build locally, use the [Dockerfile](../examples/Dockerfile) in an
extracted Linux archive for the image's CPU. It copies the proxy and its
three workers, including the bundled LuaJIT interpreter, into a Debian
runtime with Git and system CA certificates. The image runs as
UID and GID 10001. Only enable native code in [trusted plugins](plugins-lua.md).

```sh
docker build -f examples/Dockerfile -t rift:local .
```

Create a separate `deployment` directory with `rift.lua` and any relative
dependencies, readable by that account. The process must bind a container
interface such as `0.0.0.0:25565`. Use backend names reachable on a
private container network. The following example assumes an existing
network named `games` and a forwarding secret already in your environment.

```sh
docker run --name rift --network games --restart unless-stopped \
  --stop-timeout 90 -p 25565:25565 \
  -e RIFT_FORWARDING_SECRET \
  --mount type=bind,src="$PWD/deployment",dst=/srv/rift,readonly \
  rift:local
```

Mount a separate writable volume for any stores, backups and managed
worlds and configure their absolute paths. Use a directory mount so
atomic replacements of `rift.lua` are visible to the watcher. Deploy the
corresponding Java runtime and game server assets separately if you want
to run game servers in the same container.

### Compose

The [Compose example](../examples/compose.yaml) builds from the same
extracted distribution. Use Docker Compose v2 with BuildKit. Keep the
[build input list](../examples/Dockerfile.dockerignore) beside the
Dockerfile so the build receives only the four release executables.
Create `deployment/rift.lua` in the distribution root and put imported
modules beside it. Grant UID 10001 read access to these files and search
access to their directories. Keep secrets out of the image and source
control. Set the environment variables referenced by your Lua configuration
before starting the service.

Configure a listener on `0.0.0.0:25565`. Use backend addresses reachable
from the container. To use game containers by name, attach the Rift service
to their private Docker network as well. Use absolute paths under
`/srv/rift` for stores such as `/srv/rift/rift.sqlite3` or
`/srv/rift/instances.json` for file-backed `managed_state`.

```sh
docker compose -f examples/compose.yaml config --quiet
docker compose -f examples/compose.yaml up --build -d
docker compose -f examples/compose.yaml logs -f rift
```

The example publishes only the game port, watches the read-only configuration
directory and mounts the named volume `rift-state` at `/srv/rift`. Use that
volume for persistent writes. For example, set `web.records_directory` to
`/srv/rift/operator-records`. Set the stop grace period above the sum of
your drain and child shutdown timeouts. To stop the service while retaining
the volume, run `docker compose -f examples/compose.yaml down`.

## Upgrade and rollback

1. Save the current executables, configuration, world backups and durable
   state. Check the [change notes](../CHANGELOG.md) for format changes.
2. Run `rift check` with the candidate build and service environment.
   Test backend connectivity, forwarding and operator access in staging.
3. Drain one instance at a time, keeping a majority when using
   [Raft](clustering.md). Replace the proxy and its workers together after shutdown.
4. Confirm readiness, new logins and a transfer before putting the
   instance back into service. A rollback must use the matching
   configuration and data formats.

See [operations](operations.md) for the commands to drain, reload,
inspect and shut down an instance.
