# Queues and capacity

A player can wait for a place in another world while continuing to use
the current server. Add these fields to the table returned by `rift.lua`,
using the name of a configured backend or service group.

```lua
queue = {
    capacity = { survival = 40, arena = 20 },
    timeout_ms = 300000,
    max_waiting = 1024,
},
```

The [network example](../examples/network.lua) configures a lobby and a
limited survival server. The capacity applies to first logins, fallback
and transfers, including requests from operators and plugins. Put an
uncapped lobby in the initial route if players should always have a
place to wait. Without a current world, a player cannot hold a ticket.

## Player commands

| Command | Result |
| --- | --- |
| `/server survival` | Try to move immediately, subject to access, health, pending reservations and queued players |
| `/queue survival` | Enter the line or read the existing position |
| `/queue` | Show the current position |
| `/queue leave` | Cancel a ticket |

The local queue checks the next eligible player every 250 milliseconds.
A ticket belongs to a session. A successful transfer, cancellation,
expiry or disconnect removes it. Repeating the same request preserves
arrival order. If a replacement queue is at its limit, the previous
ticket stays in place. Once a transfer starts, a failed destination
login releases the reservation and removes the dispatched ticket.
The player can try again from their current world.

During a destination login, `/queue leave` still cancels the queued move
while the original world is active. A new ticket gets its own position.
If another transfer is already in progress, dispatch waits for its result.
A refusal of that other transfer preserves the ticket.

## Priority and bypass

Rift orders tickets by descending priority and then by arrival. It reads
the integer [permission metadata](permissions.md) value
`queue_priority.<destination>`, falling back to `queue_priority`. The
default is zero. Negative priorities are allowed. The following example
gives builders priority 5 for survival and lets moderators enter even
when that server is full.

```lua
permissions = {
    groups = {
        builder = { meta = { ["queue_priority.survival"] = 5 } },
        moderator = { permissions = { ["rift.queue.bypass.survival"] = true } },
    },
},
```

The global permission `rift.queue.bypass` applies to every destination.
Bypass does not grant access to a restricted backend. Give it only to
players who may exceed the capacity, and leave room for them on the
game server. Enable [online authentication](authentication.md) before
relying on membership for public traffic.

## Limits and groups

| Setting | Default | Range |
| --- | --- | --- |
| `capacity[name]` | Unlimited for regular backends | 1–65,535 locally or 1–16,711,425 with shared queues, per backend or group instance |
| `timeout_ms` | 300,000 | 100–86,400,000 |
| `max_waiting` | 1,024 | 1–65,535 locally or 1–16,711,425 with shared queues, per destination |

You can also set `capacity` on a backend table alongside its address.
The queue mapping takes precedence. Service group members share one
line. A per-instance capacity of 20 allows 40 places with two available
members. Moving between members keeps the player's group seat, even
when the pool is full. A numbered move can proceed while players
outside the group wait for a seat. A separate limit such as `["arena-2"] = 10`
still applies to that member. Use `/queue arena-2` to wait for that
particular instance or `/queue arena` from outside the group to take
the next available member. A numbered ticket expires if that instance
retires. The supervisor uses queued demand to make
[scaling decisions](managed-servers.md). A transfer holds the old place
and a pending reservation at the destination until the new login succeeds.

## Multiple proxies

Enable `cluster.queues` and configure storage on every member for a
coordinated queue. After initial setup, you can add, remove and reorder
backends or change capacity and `max_waiting` on an existing group.
See [changing shared queues](clustering.md#queue-reservations) for how
peers agree on a change. The shared maximum counts 65,535 session slots
on each of 255 members. A smaller network or a lower login limit reduces
the number of players who can actually join. The leader records
reservations and order through Raft.
During a loss of quorum, new coordinated reservations wait or fail.
If a proxy disappears, the leader releases its reservations and waiting
tickets after `cluster.peer_timeout_ms`. A restart can release them sooner.
See [failure detection and fencing](clustering.md#failure-detection-and-fencing)
for how the cluster prevents two proxies from using the same seat.
The [network login limit](clustering.md#login-identities) applies separately.

Use `rift admin status` or the [metrics endpoint](monitoring.md) to
inspect `rift_players_queued`, `rift_backend_waiting`,
`rift_capacity_rejections_total` and `rift_queue_expirations_total`.
