# Shared data and offline recovery

A [persistent cluster](clustering.md) keeps shared data in Raft. Set
`cluster.storage_path` to a separate private directory on each member.
Peers forward changes to the elected leader and apply them in committed
order. A peer can read an older value until it has applied that change.
A returning voter catches up from the log or a snapshot, including changes
made while it was disconnected.

| Data | Retention and scope |
| --- | --- |
| [Player directory](database.md#player-directory) | The 65,535 most recently seen accounts, including preferred language. Use the same `players.record_ip` setting on all serving peers. |
| [Lua store](host-services.md#persistent-state) | One shared store for the main configuration and its Lua modules, subject to the configured entry and byte quotas. |
| [Private plugin stores](plugins.md) | Up to 128 named stores. Each holds up to 128 keys, 4,096 bytes per value and 65,535 encoded bytes including framing inside the record. |
| Operator audit | The last 1,024 committed records in log order. Each host also writes its own rotating operator log. |
| [Configuration history](cluster-configuration.md) | With `cluster.configuration = true`, the current source and the 64 previous deployments, including source bytes for rollback. |
| [Template files](templates.md) | With `cluster.configuration = true`, Git sync and template file manager writes publish complete top-level entries to all serving peers. |

## Confirming changes

The Lua store and active plugin stores wait for a committed result.
Prefer `increment` for counters because it avoids a race between reading
and replacing the current value on different peers. Private plugin names
identify their stores across reloads and restarts. A replacement worker
stages writes during initialization. If another peer commits first,
Rift starts a fresh candidate against the new version and rechecks its
commands and subscriptions. A persistent conflict fails activation.

Directory observations preserve the last committed language choice.
An operator language edit updates any live session for that UUID as each
peer applies the edit. The command can be sent to a different peer from
the one holding the session. The [messaging service](messaging.md)
`rift.players.set_language` confirms the committed change before
replying. A local SQL database can mirror directory records and the Lua
store. Give each peer its own database.

An unconfirmed write can still commit after the caller times out, for
example during a leader change. Inspect the value before retrying.
Restrict access to every member, including witnesses, because each stores
the shared data.

## Audit during an outage

Rift saves each audited event in a local queue under
`cluster.storage_path` and also writes the host's rotating audit log.
Routine successful status polls are excluded. When a majority is
unavailable, check the originating host's log. Shared audit reads show
the last 1,024 committed events and can lag local activity.

Keep the `audit.outbox.*` files with the member's state. Each event
uses 270 bytes in the queue. Allow room for the backlog during an
extended outage. The member resends pending events in order when quorum
returns, including after a restart. A committed sequence number for each
member prevents duplicate entries on retry. Repeated commands are
separate events even when they have the same timestamp and arguments.
Rift releases full queue pages after their events commit.

A cluster backup contains the committed trail. Events still queued on
an isolated host stay there. Reconnect that member and let the queue
drain before retiring it or taking a backup that needs those events.
On the originating host, check that `rift_cluster_audit_outbox_ready`
is 1 and `rift_cluster_audit_outbox_entries` is 0.
If Rift reports an audit storage error, preserve the affected files and
check disk space, permissions and the local log.

## Publishing templates

Give each peer its own `template_storage` path. The leader exports the
requested Git revision and publishes the files. A sync submitted on a
follower asks the leader to fetch it. Multiple followers can share one
fetch. Each reports success after installing the committed revision.
If the fetch fails, each reports the error and keeps the previous
revision. Serving followers also accept file manager uploads and
deletions. Direct filesystem edits stay local and can be overwritten
when the next revision arrives.

Each change transfers a complete top-level file or directory in 512 KiB
pieces. Rift checks the base revision, SHA-256 digest and paths before
publishing. Other peers install the complete revision from a private
staging directory. Keep enough free space for both revisions. Symlinks
and special files are rejected. The limits are 64 MiB per file, 20,000
entries and 128 MiB encoded per tree, and 256 MiB total for 1,024
top-level names including deletion records. Competing uploads can
conflict. Check the current files before submitting another change.

## Snapshots and disk space

Snapshots of up to 4 MiB fit in the Raft checkpoint. Larger snapshots,
up to 1 GiB, use a manifest and immutable 1 MiB blocks under
`cluster.storage_path`. Keep `raft.blob.*` files with the rest of the
state directory. A disconnected transfer can reuse blocks already saved
and verified on the receiver. The receiver persists every block before
accepting the manifest. A missing or corrupt referenced block prevents
the peer from loading a partial image.

Allow disk space for the previous and next snapshots and the intervening
log. Compaction and installation also use memory proportional to the
encoded snapshot size. Use a cluster backup to retain an independent
copy. Portable backups include published templates and omit in-progress
uploads. A local SQL export alone omits cluster state and template files.
