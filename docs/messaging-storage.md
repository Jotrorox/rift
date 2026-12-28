# Messaging journals and recovery

A live subscription receives publications while it is connected.
A retained consumer has a position in a named stream. The
[wire protocol](messaging.md#wire-protocol) uses different operations for
the two. Saving a record with `STREAM_PUBLISH` does not notify live
subscribers. A live `PUBLISH` does not enter a user stream.

## Storage choices

| Data | Where to configure it | What survives a restart |
| --- | --- | --- |
| Standalone memory stream | Omit both storage paths or set the stream's `storage_path = false` | Nothing |
| Local file | Set `messaging.storage_path` or a standalone stream's own `storage_path` | Records, consumer settings, cursors and pending deliveries on that proxy |
| Shared memory on a Raft group | Omit file and replication settings, or set the stream's `replicated = false` | Records and cursors survive follower restarts and reset on election |
| [Replicated user streams](messaging.md#replicated-streams) | Set a stream's `replicated = true` or use `messaging.replicated_streams = true` as the default | Records, consumers and acknowledgements survive leader changes and restarts |
| Permission changes | Set `messaging.changes_path` to a different file or use its default | Each peer has an independent history and independent cursors |

All streams that inherit the broker's `storage_path` share that local
journal. A standalone stream can specify its own path for an independent
file. On a Raft group, a per-stream path selects replication and data lives
in the cluster store. The permission feed always uses a separate writer.
Configure writable parent directories and regular files on
private storage. Each writer takes an exclusive sibling `.lock`. Never point
two proxies at one file. Stop the writer before copying or restoring a local
journal. Keep the stream names and compatible subject patterns and limits in
the restored configuration. Use the [cluster recovery
procedure](clustering.md) for a Raft store.

## Consumer state

Each stream starts at sequence 1. The admin view exposes `first`, the oldest
retained sequence, and `next`, the next sequence to assign. The retained
range is half-open. An empty stream has `first == next`.

1. Open a consumer with its name, subject filter, starting sequence,
   acknowledgement wait in milliseconds and maximum number of pending
   acknowledgements (1–65,536). Start 0 means the oldest retained record. A start below
   `first` advances to `first`, while a future start waits for that sequence.
2. Keep the same principal, stream and consumer name to resume. Reopening
   must supply exactly the original options, including the original start.
   Sharing the same identity and name shares one cursor across workers.
   Delete and reopen to change the options or replay from a new start.
3. Fetch 1–256 records. Each pull returns immediately. It sends due pending
   deliveries first, then scans new records in sequence order. Unmatched
   records advance the cursor. The broker stops at the requested count,
   pending limit or combined response size of 1,114,112 bytes. An empty
   response ends with OK.
4. ACK each processed sequence. The first delivery count is 1. Redelivery
   increments that count up to 4,294,967,295 and renews the waiting period.
   An out-of-order or late ACK succeeds while the sequence remains pending.
   An ACK for an evicted or already acknowledged sequence fails.

The filter must fit a stream pattern and a subscription grant in their
entirety. Every fetch, acknowledgement and deletion checks the caller's
current right to that filter. Changing a token while keeping the principal
name preserves ownership. Removing its grants can leave its consumers
inaccessible. Delete them first if the owner is retiring.

Count and byte limits evict the oldest records from that stream, advance
affected cursors and remove their pending deliveries, even if a worker
has not acknowledged them. Size retention for the longest outage you need
to recover from. Consumers must tolerate duplicates after a lost response,
restart or election. Pending deliveries on a local disk journal become due
immediately on restart. A new Raft leader also makes pending deliveries due
immediately. A follower restarting in the same term retains the deadlines.

## Permission change feed

Every broker has a dedicated stream named `rift.perms.changes`. Its only
subject is also `rift.perms.changes`. Open a consumer with this exact filter
and grant it to the principal in `subscribe`. The [backend
preset](bus-logins.md#backend-preset) includes the grant. Clients cannot
write the stream, rename it or adjust its retention. It has room for 100,000
records, 64 MiB of charged storage, 128 consumers and a 1 MiB payload per
record. It uses none of the 1,024 user stream slots or their retention budgets.

With a listener configured, the default filename appends `.changes` to the
permission database path. If there is a `permissions` table without a file,
Rift appends `.perms.changes` to the configuration filename. Without either
source the feed lives in memory. An explicit `messaging.changes_path`
selects a file. Set it to `false` to keep the feed in memory. Each peer
keeps its own copy even when user streams or permissions use Raft. Reconnect
to the same broker to reuse a consumer.

After a permission commit, Rift publishes `rift.perms.update` and
`rift.events.permissions`, records the change and publishes the live
`rift.perms.changes` message. A live subscription has no replay. Pull the
retained stream to recover missed notifications. The stream sequence and
the permission revision are independent counters. A new in-memory
permission store can start from revision 1 while the journal continues at
its previous next sequence. Use the [permission change
schema](permissions.md#messaging-and-change-delivery) and refresh the
relevant subjects if the operations or affected subjects were truncated.

A failed append cannot roll back the committed permission edit. Monitor
`rift_permission_changes_unavailable` and `rift_permission_changes_retained`
separately from user stream metrics. Check `./rift admin bus streams` for
the storage mode and range. After a storage failure, repair the storage,
restart the affected proxy and refresh permission replicas from the
authority before relying on the feed again.

## Journal format

The following describes the current on-disk layout for diagnostics. Use
the broker API for reads and writes. Integers are unsigned and big-endian.
A `str` is a `u16` byte count followed by exactly that many bytes.

A local journal starts with a checkpoint followed by zero or more changed
records or consumer states. Each frame has a `u32` byte count, a body and
a trailing `u32` CRC32C of the body. The length includes the checksum and
excludes the length field. The Raft snapshot carries the replicated
checkpoint and checksum inside its own envelope.

| Checkpoint prefix | Contents before the stream count |
| --- | --- |
| `RBS2` | Four ASCII bytes for local user streams |
| `RPC1` | Four ASCII bytes and the latest permission revision as `u64` |
| `RBR2` | Four ASCII bytes and the delivery term as `u64` for replicated streams |

The prefix is followed by a `u8` stream count. Each stream has a `str` name,
`u64 first` and `u64 next`, exactly `next - first` records, a `u8` consumer
count and that many consumer states.

| Structure | Ordered fields |
| --- | --- |
| Record | `u64 time_ms, u32 payload_bytes, str subject, str reply, payload` |
| Consumer | `str owner, str name, str filter, u64 start, u32 wait_ms, u32 limit, u64 cursor, u8 pending_count`, followed by pending entries |
| Pending entry | `u64 sequence, u32 delivery_count`, followed by `u64 due_us` only for replicated checkpoints |

When a count exceeds 255, `RBS3`, `RPC2` and `RBR3` use `u32` for the
stream, consumer and pending counts. `RBR3` also stores the byte offset
within a record group after each stream's `next`. A nonzero offset selects
this layout even for smaller counts.

Large local checkpoints begin with `0xffffffff` and use individually
checksummed frames for the start (`RBS4` or `RPC3`), each stream header,
each record and each consumer, followed by a mandatory end frame. Large
replicated checkpoints use an `RBR4` catalog of verified blocks up to 1 MiB
each. Complete groups of immutable records can be reused across snapshots.
Memory-only streams never enter the catalog.

Each incremental frame starts with `u8 opcode, str stream`.

| Opcode | Remaining body |
| --- | --- |
| 10 | `u64 first, u64 sequence`, the `u64 revision` for the permission feed only, then one record |
| 12, 13, 15 | One complete consumer state after open, fetch or acknowledgement |
| 16 | `str owner, str consumer` to remove |
| 17 | `str owner, str consumer, u64 sequence` for a large-window ACK |
| 18 | `str owner, str consumer, u64 cursor` followed by `u64 sequence, u32 delivery_count` pairs for a large-window fetch |

By default Rift syncs each change before acknowledging it. Set
`sync_on_write = false` on a local stream to defer flushing. The operating
system can then lose acknowledged writes after a crash. A flush for another
stream using the same journal can also flush earlier deferred writes.

On opening a file and when
the prior size reaches twice the estimated live size plus 2 MiB, it writes
a fresh checkpoint, replaces the file atomically and syncs its directory.
Allow extra space for this replacement. A short final append can be left by
a crash and is ignored on recovery. A broken checkpoint or a complete frame
with invalid contents or checksum fails recovery. A write failure disables
the affected journal until restart. Other journals remain independent.
