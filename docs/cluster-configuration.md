# Deploy one Lua configuration to a cluster

Enable `cluster.configuration = true` to commit the main Lua file to the
[cluster's Raft log](clustering.md). Every serving peer can submit an edit.
Each one checks the proposed source in its own Lua interpreter. The cluster
keeps serving the previous configuration during validation.

## Set up the first revision

Start a fresh group with `storage_path` on every member. Give each host a
private copy of the same main file and set `RIFT_PEER` in its environment.
Rift exposes the name as `rift.peer` during Lua evaluation and requires it
to match `cluster.peer`. Other hosts and files are unaffected when the
variable is absent.

For example, use the [three-peer configuration helper](../examples/cluster/lua/local_cluster.lua)
and the [certificate setup](clustering.md#try-three-peers-on-one-machine).
Save this as each proxy's main Lua file, with one copy per host or a
different file per process when testing locally.

```lua
local config = require("local_cluster")(rift.peer, require("first_boot"))
config.cluster.configuration = true
config.limits = { max_players = 500 }
return config
```

On each new host, create `lua/first_boot.lua` alongside the helper with
`return true`. Start that proxy with its own name, for example
`RIFT_PEER=alpha ./rift --config alpha.lua`. After the first successful
start, change the local module to `return false` for the next restart.
The first leader commits its validated source once it has a quorum. A
distributed configuration with `bootstrap = true` still reopens an
existing checkpoint. A deployment record with missing Raft state blocks
a fresh bootstrap.

The main source travels in the log. Distribute imported Lua modules,
plugins, certificates and keys separately. Use environment references for
credentials. Protect each Raft directory, the local configuration history
and the private launch copy beside the main file. Anyone who can deploy
Lua can change behavior across the cluster.

## Start with a standalone installation

Stop the standalone proxy and back up the installation. Keep its configuration
path, database and template root. Update the main file for a single founding
voter with a fresh group name, its own transport credentials, `peers = {}`,
`configuration = true`, `bootstrap = false` and a `storage_path` that
**does not exist**. Its parent directory must exist. Enable
`cluster.permissions` to import grants.

If the standalone Lua store used `storage.path`, remove that field from the
new configuration and pass its previous path on the command line. Do the
same for a separate permission store. Omit the corresponding option for
data already in the configured instance database. File arguments are
relative to the current working directory. Keep a permission file's
`.audit` archive alongside it. Init verifies and copies its committed
history, including any archived pages stored in a source database.

```sh
export RIFT_PEER=alpha
./rift cluster init rift.lua --extension-store extensions.bin --permission-store grants.json
./rift --config rift.lua
```

With only a database, run `./rift cluster init rift.lua`. Init reads the
configured player history, managed registrations, grants, Lua and component
stores, the template tree and the local operator and configuration records.
It records the current main file as the first deployment, writes a
one-voter checkpoint into a staging directory and verifies it before
publishing the directory. The old files remain in place. Check the
registrations, grants and active revision before adding learners. The
checkpoint contains registrations and template contents. Keep each game's
working files and worlds backed up separately.

## Restore a missing main file

Once a revision has committed and validated, the host keeps a private
checksummed copy beside the main file, for example `alpha.lua.deployed`.
A normal start with a missing main file uses this copy, validates its Lua
and its match to the original Raft disk, and restores the working file.
Linux and macOS use owner-only access. On Windows, restrict the configuration
directory because new files inherit its permissions.
The peer then catches up with the cluster. A damaged
copy or missing Raft disk stops this recovery. If a crash leaves the main
file at a previous deployment, Rift recognizes the exact bytes of the last
64 revisions and restores the current one before opening game listeners.

To replace a hand edit at startup, including Lua that no longer parses, run
`RIFT_PEER=alpha ./rift --config alpha.lua --adopt-deployed`. Rift preserves
the edit as `alpha.lua.hand-edited` before replacing it. Move an existing
backup to a safe place before repeating the command. Rift leaves unrecognized
edits in place unless you explicitly request adoption.

## Enroll a new host

First [add the learner](clustering.md#change-membership-while-running) on
a live member. The committed Lua must already evaluate to the correct
settings on the new host. For a single founder `alpha` and first learner
`bravo`, give `bravo` a route to `alpha` and `join = { "bravo" }`.
Leave the founding peer map unchanged on `alpha`. Install local Lua modules
and credentials on `bravo`, set the shared cluster token in the environment,
and create a connection descriptor such as `join.json`.

```json
{
  "via": "alpha",
  "address": "10.0.0.11:7444",
  "group": "demo",
  "certificate": "bravo.pem",
  "private_key": "bravo.key",
  "ca": "ca.pem",
  "token_env": "RIFT_CLUSTER_TOKEN"
}
```

Paths in this descriptor are relative to its directory. The default group
is `rift` and the default token variable is `RIFT_CLUSTER_TOKEN`. Use a
missing configuration path for the first start.

```sh
RIFT_PEER=bravo ./rift --config bravo.lua --join-from join.json
```

This connection uses mutual TLS, the cluster token and the group name.
Only an enrolled member can fetch a deployment from a peer with quorum.
The temporary connection can fetch one source and cannot carry membership
or application messages. Rift evaluates the source and checks the assigned
slot, shared settings and membership identity before installing the file.
It can initialize a fresh learner directory. An existing voter needs its
original Raft state. For a lost voting disk, replace the member through the
membership procedure. On subsequent starts omit `--join-from`.

## Shared settings

Rift compares the results of Lua evaluation. A different backend address
on one peer, for example, prevents deployment even if the source text is
identical. The rejection identifies the peer and section. Lua map order
has no effect. List order and value types matter.

Use `rift.peer` for game and operator listeners, web and status endpoints,
routes and routing hooks, limits, health checks, PROXY protocol, server
and tab lists, and the host's transport credentials, addresses and local
storage locations. Keep backend inventories, authentication, permission
and access policies, service definitions, queues, replicated messaging
rules, plugins and other shared settings consistent. The transport also
checks founding membership, replicated state settings and peer identities.
`rift check --strict` compares the evaluated local settings and main file
with the last validated deployment.

For [broker failover](bus-logins.md#failover-brokers), set
`messaging.advertise` and `messaging.failover` for each game host. An
ingress peer can set `messaging.delegated` for the games it serves as an
alternate. The owner's login works there only with matching grants.
`messaging.storage_path` and `messaging.changes_path` also belong to the
local broker. Keep the advertised TLS name, manual principals, stream
definitions and each game's launch policy identical across peers.

## Edit, verify and roll back

Use the [dashboard or configuration API](http.md) on any serving peer.
The following commands use the [operator CLI](admin.md).

```sh
./rift admin cluster configuration
./rift admin config
./rift admin config validate candidate.lua
./rift admin config save candidate.lua CURRENT_REVISION
./rift admin history
./rift admin config rollback ARCHIVED_REVISION CURRENT_REVISION
```

Replace each revision argument with the full 64-character SHA-256 printed
by the appropriate command. Validation alone runs locally, including
evaluations under the other member names. A save, rollback, manual reload,
file watch or authorized bus reload of an edited file starts
a deployment. A reload of the committed source refreshes the local Lua VM.

1. The submitting peer checks the candidate and asks each connected serving
   peer to validate it. Each reply includes the serving peers visible to
   that validator. When two followers lack a direct link, the leader can
   relay the validation request and reply. A rejection, busy interpreter or
   validation timeout stops the change. See that peer's log for details.
   The submitter evaluates the file under disconnected member names as
   well. A host-specific import available only on its owner is verified on
   that owner before it can serve the revision.
2. The leader checks that every serving peer it sees has approved the edit
   before proposing it. If a peer connects too late for validation, retry the
   deployment. Raft orders submissions against the previous committed revision. Two
   different changes based on the same revision cannot both win. If the
   leader changes or the request times out while committing, inspect the
   current revision before retrying.
3. Raft archives the replaced source. Each peer validates again, writes
   the new file atomically and activates the new interpreter for a live
   reload. A 200 response confirms installation on the submitting peer. The other
   peers apply it independently. A disconnected voter does not block a
   deployment while the group retains quorum. It catches up from the log or
   a snapshot and validates the source on return.

## Roll out a change that needs a restart

A change to game listeners, messaging or
Lua storage settings and some cluster, authentication and managed server
changes require a restart. Identity changes that would invalidate the Raft
disk, such as a different group or storage path, cannot be deployed. A
multi-peer rollout also requires the same cluster token, forwarding secret
and online authentication mode so restarted peers can rejoin the quorum.
For a token or secret rotation, schedule a coordinated outage. Stop all
members, update the existing credential on every host and restart the
group together. Never bootstrap replacement voters to work around an
authentication failure.

The [network admission limits](clustering.md#change-network-limits)
`cluster.max_players`, `cluster.peer_timeout_ms` and
`cluster.partition_grace_ms` take effect in Raft order. Changing just
these settings allows a live reload. If a revision also changes a
restart-only setting, the log still applies the network limits immediately
so all replicas make the same decisions during the rollout.

If any validating peer needs a restart, each host writes the new file and
keeps its previous interpreter, listeners and other local settings until
restart. A save, rollback or
`POST /api/reload` returns HTTP 202. The response sets
`pending_restart = true` and names the affected sections. A save or
rollback also reports `applied = false`. Use `rift admin reload` to
deploy a hand edit while a restart is pending. A dashboard save on that
peer returns 409 until it restarts.

Follow the [rolling restart procedure](clustering.md#rolling-restarts).
Wait for each restarted peer to report `pending_restart = false` and
`installed = index` in `rift admin cluster configuration` before continuing.
Before submitting another edit, check `rift admin cluster` on the submitting
peer for an elected leader and `state.ready = true`. A connected peer can
still be catching up. If the editor reports that it needs a leader and a
quorum, wait for that readiness check and reread the committed revision
before resubmitting the edit.
A peer can keep serving its previous revision during this process. A
pending restart is reported in `reload_error` and does not set `failed`.

A returning voter that missed a listener change catches up before opening
its game ports. If the private launch copy was also behind, the proxy
allows up to 30 seconds after quorum for that first installation. Other
resources such as the cluster transport and database are already open
during catch-up. Check `pending_restart` before putting the peer back
into service.

## Resolve a conflict

Check `rift admin cluster configuration` on each peer. The `revision` is the
committed source hash and `local` identifies the running source. The
`installed` index catches up to `index` after a successful reload. A failed
reload leaves the previous interpreter running and sets `failed`. A peer
with `conflict` has a local edit outside the current and last 64 deployed
source hashes. Rift preserves that file.

Inspect the edit before choosing which version to use. To deploy the local
version, submit a reload from that peer. To install the committed version
instead, use `rift admin config adopt REVISION` with the exact current
cluster revision and the `config` grant. This queues a local installation
and archives the previous file. Verify `ready` and the local hash afterward.
The previous 64 deployed sources and the last 1,024 committed operator
audit records are [shared across the cluster](shared-data.md). Peers
that were offline during a deployment recover those revisions from the
log or a snapshot. A hand edit saved during adoption remains in that
host's local archive.

The metrics endpoint exposes `rift_cluster_configuration_index`,
`rift_cluster_configuration_installed`,
`rift_cluster_configuration_pending_restart` and
`rift_cluster_configuration_ready` when this feature is enabled.
