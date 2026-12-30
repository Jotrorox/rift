# Network protocol

Rift speaks 52 Minecraft Java Edition protocols, covering 68 release labels
from 1.8.9 through 26.4.1. Each connection has its own framing, compression,
encryption and protocol state. A backend switch keeps the player's existing
client connection.

The [release table](../src/translate/versions.gyr) maps version strings to
protocol numbers and defines the [supported translation pairs](translation.md).
Rift translates in both directions between all 44 protocols from 1.12
through 26.4.1. The eight earlier protocols require a matching backend.
When the backend and client differ, configure the backend's `version` or
enable detection. Rift rejects unsupported pairs before relaying play packets.

## Release matrix

The table groups releases by the fields Rift reads during switching. See
[packet IDs](../src/ids/ids.gyr) and [play-state mappings](../src/network/protocol.gyr)
for the exact packet numbers. The [loopback test](../tests/network_gyr.py)
exercises each protocol with scripted peers.

| Java release | Protocol | Relevant changes |
| --- | --- | --- |
| 1.8.9 | 47 | String login UUID, slash commands, byte Join Game dimension, play-state compression changes |
| 1.9–1.9.4 | 107, 108, 109, 110 | Boss bars, integer Join Game dimension from 1.9.1 |
| 1.10–1.10.2 | 210 | Same world layout as 1.9.4 |
| 1.11–1.11.2 | 315, 316 | Title reset action changes |
| 1.12–1.12.2 | 335, 338, 340 | Keepalive changes from VarInt to 64 bits in 1.12.2 |
| 1.13–1.13.2 | 393, 401, 404 | Brigadier command trees, namespaced plugin channels, login plugin messages |
| 1.14–1.14.4 | 477, 480, 485, 490, 498 | Join view distance, removal of Respawn difficulty |
| 1.15–1.15.2 | 573, 575, 578 | Seed hash and respawn-screen flag |
| 1.16–1.16.1 | 735, 736 | Binary login UUID, world list, dimension codec NBT, previous game mode |
| 1.16.2–1.16.5 | 751, 753, 754 | Separate hardcore flag, dimension NBT, VarInt player limit |
| 1.17–1.17.1 | 755, 756 | Separate title reset packet |
| 1.18–1.18.2 | 757, 758 | Simulation distance |
| 1.19–1.19.2 | 759, 760 | Signed commands, numeric argument parsers, death location, last-seen signatures in 760 |
| 1.19.3 | 761 | Chat acknowledgement offsets, dynamic command suggestions |
| 1.19.4 | 762 | Packet bundles, time parser properties |
| 1.20–1.20.1 | 763 | Respawn portal cooldown |
| 1.20.2 | 764 | Configuration phase, JSON components, string dimension type |
| 1.20.3–1.20.4 | 765 | Network NBT components and resource-pack pop |
| 1.20.5–1.20.6 | 766 | Numeric dimension type, separate unsigned command and transfer intent |
| 1.21–1.21.1 | 767 | Login strict-error flag, same spawn layout as 766 |
| 1.21.2–1.21.3 | 768 | Sea level and updated client information |
| 1.21.4 | 769 | Player Loaded acknowledgement |
| 1.21.5 | 770 | Chat checksum and resource-selector argument |
| 1.21.6 | 771 | New argument parsers and serverbound IDs |
| 1.21.7–1.21.8 | 772 | Item and sound registry changes |
| 1.21.9–1.21.10 | 773 | Changed clientbound IDs |
| 1.21.11 | 774 | Same switch packet IDs as 773 |
| 26.1–26.1.2 | 775 | Changed clientbound and serverbound IDs |
| 26.2 | 776 | Login session UUID and Join Game online-mode flag |
| 26.3 | 777 | VarInt game modes, additional command parsers and new packet IDs |
| 26.4 | 778 | X25519 login, compression after the login acknowledgement, numeric command suggestions and no world seed |
| 26.4.1 | 779 | Numbered game rules in one serverbound packet |

## Login and forwarding

The [session](../src/session/session.gyr) reads a handshake, resolves the
listener and hostname, and sends status requests to the listing handler.
Login uses intent 2. Clients from protocol 766 can also arrive with transfer
intent 3. A standalone offline proxy passes that intent to its first backend
when the backend also supports it. Online-mode logins, cluster arrivals,
older backends and every subsequent switch use intent 2.

When a cluster member drains for a rolling restart or leaves explicitly,
Rift can send a Transfer packet in configuration or play to clients on
protocol 766 or later. The client reconnects to another proxy. That proxy
authenticates it again, obtains the cluster claim and opens a normal
intent 2 login to the destination backend. Older clients and clients with
no reachable replacement may need to reconnect manually. An expired
cluster lease ends the session. See [clustering](clustering.md).

Rift reserves a player name and UUID before starting the first backend login.
Online mode verifies the profile at the proxy. Offline mode derives the
Java offline UUID from the player name. The backend login handler supports
Velocity forwarding from protocol 393 and BungeeCord or BungeeGuard handshake
forwarding. A backend asking the proxy to perform another online-mode login
is refused. The [BungeeCord plugin bridge](bungeecord.md) is a separate
play-state feature.

## Server switching

A transfer starts with destination access rules, managed-server availability,
capacity and any installed transfer hook. The candidate then gets its own
connection and login while the proxy continues to relay the current
backend's packets. A kick from the current backend interrupts the attempt.
A failed manual transfer keeps the previous attachment until the client
starts changing worlds. A failure during the world change can end the session.

An unexpected backend close can send the player to a configured hub or
fallback. `network.on_kick = "disconnect"` keeps an explicit play kick final.
With recovery enabled, Rift preserves the original kick component if it
cannot connect to a replacement. On successful recovery it displays the
reason, including styles and nested components, after the new world loads.
The [message catalog](text.md) can customize `connection.kicked` with
`<server>` and `<reason>`. A backend login refusal stops retries.

### Protocol 764 and later

1. Close any unfinished packet bundle. Send Start Configuration and wait
   for the client's Configuration Acknowledged packet.
2. Drain old play traffic before the acknowledgement. The transition has a
   ten-second timeout and a limit of 1,024 client frames.
3. Acknowledge login to the destination and replay remembered client
   information and brand in its configuration protocol.
4. Starting at protocol 765, pop the old resource-pack stack. Forward the
   destination's configuration exchange, then resume play.

The destination's Join Game supplies the new entity ID and world. Rift
allows 30 seconds for the configuration relay and world entry, even with
play idle timeouts disabled. Exchanging other packets does not restart this
timer. A transfer succeeds only once the player receives the new world.
The proxy does not synthesize Respawn or replay a previous backend's signed
chat session during this transition.

The current backend can also start its own configuration exchange. In that
case Rift cancels any pending transfer, closes an open bundle and forwards
the client's acknowledgement to the current backend. Join Game or Respawn
resumes the existing world. A later transfer can then proceed normally.

### Protocols before 764

1. Read the candidate's Join Game before changing the client. If translated,
   convert it to the client protocol first. Validate the entire packet,
   including dimension registries, optional death location and portal
   cooldown where applicable.
2. Prepare a Join Game and Respawn pair. Keep the candidate's entity ID
   and registry. Before 1.16 the Join Game uses an alternate dimension so
   the subsequent Respawn forces a reload even between two overworlds.
3. Close any open bundle and send a random keepalive. Discard old client
   traffic until the exact echo arrives. Remember the most recent client
   information and brand and replay both once to the destination. The barrier
   ends after ten seconds, 1,024 frames or 8 MiB of decoded traffic.
4. Remove tracked player-list entries and boss bars, reset header, footer
   and titles, then deliver both world packets in order.

The [legacy switch codec](../src/network/legacy.gyr) uses the caller's login
scratch buffer to stage a world. Invalid input stops the transfer before
the client sees the candidate world. Boss-bar tracking has a shared pool of
65,536 entries with at most 4,096 per player.

When several players join at once, a server can broadcast a system message
before it sends the candidate's Join Game. Rift holds these messages on
the pending route and delivers them in order after the new world opens.
A failed transfer discards them. This also applies when an older server
must supply the registry for a modern client's configuration phase.

## Proxy commands

Through protocol 758 a leading slash
distinguishes commands from ordinary chat. Later versions send command
packets. From protocol 766 clients can send a separate unsigned command.

On a plain single-backend route the backend handles its own commands.
Multiple backends, service groups, network routing or access settings and
player hooks enable `/server`, `/hub`, `/perms` and its alias `/rp`. A permissions
configuration alone enables `/perms` and leaves `/rp` to the backend.
Queue settings, backend capacity or a service group
enable `/queue`. The `/lobby` alias is opt-in. Set individual flags under
`network.commands` to override these defaults.

```lua
network = {
    hubs = { "spawn" },
    commands = { lobby = true, perms = false },
},
```

In this example Rift handles `/lobby`, and the backend handles `/perms` and `/rp`.
All six flags (`server`, `hub`, `lobby`, `queue`, `perms`, `rp`) accept booleans.
An explicit `rp` setting takes precedence over `perms` for the alias. Lua
or Wasm commands named `lobby`, `queue`, `perms` or `rp` take precedence
over the corresponding built-ins.
The permission commands appear in the tree for players with a matching
permission management grant in their current context.
The same settings control command execution, suggestions and which roots
Rift adds to each command tree. A reload applies to subsequent commands,
requests and command trees.

`/server` shows the current game and accessible destinations. `/server <name>` moves the
caller. To restrict both, set `network.server_permission` to a single
permission node, for example `"rift.command.server"`. With no node these
forms are available to everyone. Access to the destination itself is
checked separately. This setting leaves `/hub` and `/queue` unchanged.

`/hub` and `/lobby` try the eligible destinations in `network.hubs` in
order. A player already on a hub stays there. If a candidate refuses
login or none completes login, Rift keeps the original connection open.
Without configured hubs these commands use the listener's route.

`/server <name> <player>` accepts a player name or UUID, with or without
hyphens. It requires `rift.command.server.others`
independently of the caller's own command gate. It can move a visible
local or cluster player, including the caller, to a destination outside
the target's ordinary access and development permissions. Availability,
protocol, capacity and transfer hooks still apply. The exception lasts
for one move. Grant this permission only to trusted operators.

The [message catalog](text.md) accepts `server.list` with `<current>`
and `<servers>`, `server.already_on` with `<current>`, and `queue.joined`
with `<server>` and `<position>`. Use `server.transfer_sent`,
`server.transfer_failed`, `server.player_already_on` and
`server.player_unavailable` with `<player>` and `<server>`.
`server.player_not_found` takes `<player>`. `switch.failed` and
`queue.transfer_failed` take `<reason>`.

Commands carrying argument signatures belong to the backend. The chat
hook can moderate these and signed messages under the
[signed chat policy](authentication.md#signed-chat). When Rift consumes
a command or denies a chat packet, protocol 760 can
carry a last-seen signature list and protocols 761 onward can carry an
acknowledgement offset. Rift preserves these acknowledgements for the
backend that received the original chat.

Starting at protocol 393, Rift augments the [Brigadier tree](../src/network/tree.gyr).
It keeps the backend's node numbers and redirects, removes colliding edges
from the root and appends executable literals with unsigned arguments. An
unrecognized parser or malformed node leaves the original tree untouched.

From protocol 761, the [suggestion handler](../src/network/suggest.gyr)
answers destination prefixes for `/server` and `/queue`. It filters by
availability and access, omits the current backend and includes `leave` for
queue cancellation. With permission to move others, `/server` also
suggests administrative destinations and visible player names in the
second argument. Lua and component commands can suggest visible players,
available servers, a fixed list or values computed for each request.
Fixed lists and callbacks support up to 1,024 entries. The proxy uses
ASCII case-insensitive prefix matching, drops exact duplicates and sends
up to 100 matches. Dynamic results can include [rich tooltips](lua.md#player-commands).
Rift checks command permissions before invoking a callback and again before
sending its results. A configuration reload discards outstanding callback
results. The client receives matches for the current word, with replacement
ranges in UTF-16 code units. Requests for unrelated commands continue to the
backend.

With [player hooks](lua.md#hooks) enabled, a Lua command can suggest the
second argument based on the first. The callback receives the command
name, arguments, one-based word position and current word.

```lua
local rift = require("rift")
rift.command("travel", {
  run = function(p) return p.args end,
  suggest = function(p)
    if p.position == 1 then return {"to", "from"} end
    if p.position == 2 and p.args:sub(1, 3) == "to " then
      return {"lobby", "survival"}
    end
    return {}
  end,
})
```

## World contexts

[Join Game, Respawn and Game Event decoding](../src/network/context.gyr)
updates the player's `dimension` and `gamemode` permission contexts. Modern
custom dimensions retain their resource keys. Classic world IDs −1, 0 and
1 map to the Nether, overworld and End. An unknown mode or dimension stays
unset. A new Join Game clears stale contexts even when its fields cannot
be decoded. An unrecognized game event is relayed unchanged.

## Compression and framing

The [frame codec](../src/link/link.gyr) keeps each link's negotiated threshold.
A negative threshold disables compression. Zero compresses every packet.
A positive threshold applies to the decoded packet size, including its
VarInt ID. A backend switch can change the backend's threshold while the
client keeps the one it negotiated during login.

Protocol 47 also permits Set Compression in play. Rift applies the new
threshold to the next backend frame, even when it arrives in the same read
or before a replacement server's Join Game. The client keeps its existing
framing.

The outer frame length fits in three VarInt bytes, at most 2,097,151 bytes.
Decoded packets are limited to 8 MiB. Encryption, when active, wraps both
the frame length and payload. The [relay](../src/session/relay.gyr) processes
bounded batches of complete packets and queues writes to each connection in
order.

## Verification

Run the Gyr unit tests and the independent loopback suites from the repository
root. The last command pins the survival backend to a different supported
version and leaves the lobby on the client's version.

```sh
make unit build
python3 tests/network_gyr.py --binary ./rift
python3 tests/network_gyr.py --binary ./rift --translated
python3 tests/network_gyr_preflight.py --binary ./rift
python3 tests/network_wire.py --binary ./rift
python3 tests/session_gyr.py --binary ./rift
python3 tests/bungeecord_wire.py --binary ./rift
python3 tests/network_gyr.py --binary ./rift --protocol 335 --backend-protocol 340
```

The loopback fixtures check world packets, rollback, replay, stale traffic,
bundles, command trees, dynamic suggestions, plugin messages, compression
changes and failure recovery. The preflight suite also verifies delivery
from the current backend during a transfer, simultaneous streams of
requests and replies, and a second player's traffic during a burst of
translated terrain. They run without Java, Minecraft downloads or an account.
For a game client exercising the actual decoder and world loading, see the
[headless test guide](../tests/REAL_CLIENT.md). For online evidence, see
[checking online login and transfers](authentication.md#checking-online-login-and-transfers).
