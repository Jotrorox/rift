# BungeeCord plugin messaging

A backend plugin can use a connected player to query the network, transfer players,
send messages or forward binary data to another backend. Rift answers requests
over that player's backend connection. The bridge is independent of login
forwarding and works without a separate messaging listener.

## Enable the bridge

Set `network.bungeecord = true` in the Lua configuration. The default is
`false`. A minimal local setup looks like this.

```lua
return {
    listeners = { public = "127.0.0.1:25565" },
    backends = {
        lobby = "127.0.0.1:25566",
        survival = "127.0.0.1:25567",
    },
    routes = { public = "lobby" },
    network = {
        bungeecord = true,
        hubs = { "lobby" },
        access = { survival = { deny = { "RestrictedPlayer" } } },
    },
}
```

Only enable the bridge for trusted backends. Every plugin able to speak on
this channel can request player addresses, look up permissions, transfer or
disconnect players, and send data to other servers.

Rift filters both reserved channel names in messages from clients, including
during configuration, even with the bridge disabled. Other channels pass
through. With the bridge disabled, backend messages on the reserved channels
also pass through. With it enabled, Rift registers the channel with each
backend, including after a [server switch](network-protocol.md#server-switching).

## Wire format

| Protocol | Channel | Registration channel |
| --- | --- | --- |
| 47–340 | `BungeeCord` | `REGISTER` |
| 393 and later | `bungeecord:main` | `minecraft:register` |

A Bukkit or Paper plugin uses `BungeeCord` in its messaging API. Rift accepts
either spelling in a backend request. Replies use the spelling for that
connection's Minecraft version.

The Minecraft custom payload starts with a VarInt-length channel identifier.
The inner plugin message starts with a subchannel name. Every string inside
the message, including the subchannel, uses Java `writeUTF` and `readUTF`
with an unsigned two-byte encoded length and modified UTF-8. Integers are
big-endian 32-bit values. Shorts are unsigned and big-endian. A boolean is
one byte.

The inner payload may contain up to 32,767 bytes. Rift ignores unknown
subchannels, malformed requests, trailing bytes, bad raw components and
oversized replies. A missing player or server produces no reply. An action
has no reply even on success.

## Queries

Each reply starts with the request's subchannel followed by the fields below.
Names are case insensitive for ASCII letters. Replies use canonical player
and backend names. The special selectors `ALL` and `ONLINE` are uppercase.

| Subchannel | Request fields | Reply fields |
| --- | --- | --- |
| `GetServer` | — | Carrier's backend |
| `GetServers` | — | Sorted configured backend names |
| `GetPlayerServer` | Player | Player, backend |
| `ServerIP` | Backend | Backend, configured hostname or IP, short port |
| `PlayerCount` | Backend or `ALL` | Backend or `ALL`, integer count |
| `PlayerList` | Backend or `ALL` | Backend or `ALL`, sorted player names |
| `UUID` | — | Carrier's UUID |
| `UUIDOther` | Player | Player, UUID |
| `IP` | — | Carrier's address, integer port |
| `IPOther` | Player | Player, address, integer port |

Lists are a single string with a comma and space between names. An empty
list is a zero-length string. Player lists and counts exclude players hidden
from the public by permission rules. If the names would exceed the plugin
message limit, `PlayerList` returns no reply. `PlayerCount` still reports the
full count. Player lookups include joined players reported by cluster peers.
UUIDs use 32 lowercase hexadecimal digits.
`ServerIP` preserves hostnames and omits brackets around IPv6 addresses.

## Actions

| Subchannel | Request fields | Effect |
| --- | --- | --- |
| `Connect` | Backend | Move the carrier |
| `ConnectOther` | Player, backend | Move the named player |
| `Message` | Player or `ALL`, text | Send a literal system message |
| `MessageRaw` | Player or `ALL`, JSON component | Send a formatted system message |
| `KickPlayer` | Player, text | Disconnect with a literal reason |
| `KickPlayerRaw` | Player, JSON component | Disconnect with a formatted reason |
| `Forward` | Backend, `ALL` or `ONLINE`, subchannel, short length, bytes | Deliver a plugin message through one player per destination |
| `ForwardToPlayer` | Player, subchannel, short length, bytes | Deliver a plugin message through the named player |

A transfer is subject to the target player's access and the destination's
availability. Use `GetPlayerServer` to check where a player is attached after
the request. Transfers do not require `network.initial` or `network.hubs`.

`Forward` with `ALL` or `ONLINE` skips the sender's backend. A named backend
can include the sender's backend. Rift picks the longest connected local
carrier for each destination, then checks the remote player directory for
destinations without a local carrier. Backends without connected players
receive nothing. The subchannel, length and data are delivered byte for byte.

Literal text keeps section signs and other formatting characters as sent.
For raw components, clients through protocol 764 receive JSON and newer
clients receive network NBT. Delivery uses bounded player queues. A full
queue, a closed session or an encoded packet larger than 32,800 bytes can
prevent delivery.

## Rift queries

`RiftServers` accepts a backend, a managed service group or `ALL`. The reply
contains the canonical selector, an integer entry count and that many records
sorted by backend name. A known selector with no running instances gets a
count of zero. Managed instances must be running. Other backends are listed
unless a health check marks them unavailable.

| Record field | Encoding |
| --- | --- |
| Backend name | String |
| Service group | String, empty for an ungrouped backend |
| State | `running` or `draining` |
| Visible players | Integer |
| Capacity | Integer from the backend or queue limit, then the managed instance capacity, or zero when unknown |

`RiftInGroup` accepts a player name and a permission group. It returns the
canonical player name, the supplied group name and a boolean membership
result. Rift evaluates inherited group membership using the current player
and server contexts available to the proxy.

## Backend plugin example

Register the incoming and outgoing `BungeeCord` channels in your plugin.
To send the carrier to survival, build the request using Java's data streams.

```java
ByteArrayOutputStream bytes = new ByteArrayOutputStream();
try (DataOutputStream out = new DataOutputStream(bytes)) {
    out.writeUTF("Connect");
    out.writeUTF("survival");
}
player.sendPluginMessage(plugin, "BungeeCord", bytes.toByteArray());
```

For a query, read the subchannel first in your plugin message listener.

```java
try (DataInputStream in = new DataInputStream(new ByteArrayInputStream(message))) {
    if (in.readUTF().equals("PlayerCount")) {
        String server = in.readUTF();
        int players = in.readInt();
        getLogger().info(server + " has " + players + " visible players");
    }
}
```

## Verification

The [bridge](../src/network/bungee.gyr) uses the shared
[modified UTF-8 codec](../src/wire/mutf.gyr). Run the loopback tests after
building the proxy. The tests use scripted peers and require no server
downloads.

```sh
make build
python3 tests/bungeecord_wire.py --binary ./rift
python3 tests/network_gyr.py --binary ./rift
```

The [federation test](../tests/network_gyr_cluster.py) starts three local
proxies with temporary QUIC identities. It exercises player suggestions,
address and UUID queries, transfers, binary forwards, messages and kicks
across peers. In a virtual environment, run the following commands.

```sh
python3 -m pip install -r tests/requirements-quic.txt
python3 tests/network_gyr_cluster.py --binary ./rift
```
