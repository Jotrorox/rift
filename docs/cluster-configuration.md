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
The first leader commits its validated source once it has a quorum.

All peers need a readable local file on startup. Only the main source
travels in the log. Distribute imported Lua modules, plugins, TLS files and
other assets separately. Use environment references for credentials. Protect
the Raft directory and the local configuration history as carefully as the
original file. An operator who can deploy Lua can change behavior throughout
the cluster.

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
by the appropriate command. Validation alone runs locally. A save, rollback,
manual reload, file watch or authorized bus reload of an edited file starts
a deployment. A reload of the committed source refreshes the local Lua VM.

1. The submitting peer checks the candidate and asks each connected serving
   peer to validate it. Each reply includes the serving peers visible to
   that validator. When two followers lack a direct link, the leader can
   relay the validation request and reply. A rejection, busy interpreter or
   validation timeout stops the change. See that peer's log for details.
   Settings that require a restart must be coordinated separately.
2. The leader checks that every serving peer it sees has approved the edit
   before proposing it. If a peer connects too late for validation, retry the
   deployment. Raft orders submissions against the previous committed revision. Two
   different changes based on the same revision cannot both win. If the
   leader changes or the request times out while committing, inspect the
   current revision before retrying.
3. Raft archives the replaced source. Each peer validates again, writes
   the new file atomically and activates the new interpreter. A successful save
   confirms the commit and installation on the submitting peer. The other
   peers apply it independently. A disconnected voter does not block a
   deployment while the group retains quorum. It catches up from the log or
   a snapshot and validates the source on return.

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
`rift_cluster_configuration_installed` and
`rift_cluster_configuration_ready` when this feature is enabled.
