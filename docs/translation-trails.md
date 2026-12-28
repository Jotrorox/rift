# Connecting Java 1.20 and 1.20.1 to 1.20.2

1.20 and 1.20.1 share protocol 763. Protocol 764 introduced a configuration
phase between login and play. Rift translates in either direction, including
when a player uses `/server` to move between backends.

Set each backend's release or protocol number in the [Lua configuration](lua.md).
For example, a 1.20.2 player can enter the older lobby, then use
`/server games` to move to a 1.20.2 world.

```lua
return {
    listeners = { public = "127.0.0.1:25565" },
    backends = {
        lobby = { address = "127.0.0.1:25566", version = "1.20.1" },
        games = { address = "127.0.0.1:25567", version = 764 },
    },
    routes = { public = "lobby" },
    translation = { enabled = true, detect = false },
}
```

See [protocol translation](translation.md) for backend detection and the
other supported releases.

## What happens during login

* **1.20.2 client, older backend.** Rift extracts the registry from the
  backend's Join Game packet. The client receives it during configuration,
  followed by a Join Game packet in the newer layout after acknowledgement.
  Send the brand, feature flags and tags with Join Game, especially if a
  data pack changes registry IDs. Rift waits up to 50 ms for each following
  packet in the opening sequence. A server that waits for player settings
  can therefore finish login. Missing feature flags default to
  `minecraft:vanilla` and missing tags use the vanilla 1.20.2 values.
  Later brand and tag updates reach the client in play. Feature flags can
  only change during configuration.
* **Older client, 1.20.2 backend.** Rift acknowledges the login and
  configuration exchanges with the backend. It places that backend's
  registry inside the older Join Game packet and sends the corresponding
  feature, plugin and tag updates in play. The client cannot consent to a
  resource pack offered during configuration. Rift declines that pack,
  which can prevent a connection if the server requires it.

A backend can disconnect a player after login but before Join Game.
Rift sends the reason in the phase and text format the player expects.
For an older backend waiting for a ping or keep-alive before Join Game,
Rift answers during login so that the server can send its registry.
After Join Game, the client receives and answers these packets itself.

New joins preserve the server's world list, dimension keys, seed, game
mode, death location and portal cooldown. Rift keeps the active registry
separate from the destination's during a transfer. A second configuration
on the same connection can replace the registry. On an older client a
respawn follows the repeated Join Game to reset the world.

## Differences visible in play

* The trade rebalance experiment and the limited crafting indicator cannot
  be displayed on 1.20.1. The backend still decides which actions succeed.
* Powered skulls and waterlogged barriers lose those properties on 1.20.1.
  In the other direction, skulls start unpowered and barriers start dry.
  The converter handles single-value, local and global chunk palettes,
  block updates, falling blocks, particles and block break effects.
* The 1.20.2 trim pattern `decal` field defaults to false for older worlds.
  The proxy converts potion effect IDs and names, including hidden effects
  and potions inside containers. A sponge uses grass sounds on 1.20.1,
  with the bucket fill sound for absorption.
* A newer client receives one chunk per batch from an older server.
  For an older client, Rift acknowledges batches at 64 chunks per tick.
  The older protocol also needs separate player spawn, head rotation
  and velocity packets. Rift [tracks display entities](translation.md#what-players-get)
  and omits their interpolation duration on older clients.
* A recipe with an unknown serializer cannot be skipped safely because
  this protocol carries no length for an individual recipe. The connection
  fails if Rift cannot decode that recipe. A 1.20.2 advancement can use
  up to 1,024 distinct criteria when converted for an older client.

## Registry data and tests

[trails_tags.nbt](../data/translation/trails_tags.nbt) is a big-endian
uncompressed NBT byte array named `tags`. Its contents are the complete
protocol 764 Update Tags packet, including packet ID 8. The packet uses
Rift's synchronized vanilla tag reports through 764. Registry and tag
names are sorted lexicographically, entries retain report order and
each numeric ID indexes the 764 registry with that name. Rift embeds
this file at build time.

The [native tests](../src/translate/trails/tests/translation_trails.gyr) check packet layouts,
registry replacement, malformed data and release of retained memory. The
[TCP test](../tests/translate_trails.py) uses independent clients and
backends on loopback. It checks all six vanilla registries, compressed
packets, early settings, configuration replies, custom tags after the
initial play packets, inventory changes, chunks and a second configuration.
Transfers in both directions include destinations with truncated registry
data. The current world must remain playable after a refusal. A second
client waits between configuration and Join Game while the first changes
worlds. Both must still receive the exact registry bytes for their world.

The same test exercises two-stage translation between 1.19.4 and 1.20.2,
and between 1.20.1 and 1.20.3 or 1.20.4. It checks ping and keep-alive
replies through a 1.19.3 backend before that backend disconnects the
player. Run these commands from the project root after building Rift.

```sh
make unit SUITES=src/translate/trails/tests
python3 tests/translate_trails.py --binary ./rift
```
