# Connecting Java 1.20.5 through 1.21.4

Rift translates in either direction between these four protocols. A 1.20.6
client on a 1.21.4 backend traverses all three boundaries. Each boundary
keeps its own registry order, player state and inventory bookkeeping.

| Java releases | Protocol | Change at this boundary |
| --- | ---: | --- |
| 1.20.5, 1.20.6 | 766 | Starting point with component-based item stacks |
| 1.21, 1.21.1 | 767 | Data-driven enchantments, paintings and jukebox songs |
| 1.21.2, 1.21.3 | 768 | Recipe displays, separate cursor updates, movement flags and instrument registry |
| 1.21.4 | 769 | Winter Drop features, world-load acknowledgement and richer custom model data |

Declare the actual backend versions in Lua. With this configuration, a
player on any of the four protocols can join the lobby and use
`/server garden` to visit the newer world.

```lua
return {
    listeners = { public = "127.0.0.1:25565" },
    backends = {
        lobby = { address = "127.0.0.1:25566", version = "1.20.6" },
        garden = { address = "127.0.0.1:25567", version = 769 },
    },
    routes = { public = "lobby" },
    translation = { enabled = true, detect = false },
}
```

See [protocol translation](translation.md) for automatic detection,
backend overrides and the adjacent releases.

## Registries and data packs

Rift preserves the backend's registry order and appends missing vanilla
entries for the client. Where a release has no registry packet for an
entry type, the translator supplies the client's vanilla registry before
tags or before Finish Configuration. An older client gets its built-in
IDs for enchantment hints, painting variants, goat horns and related tags.
An enchantment from a custom pack with no corresponding built-in ID has
no hint on 1.20.6.

The proxy adds the relevant experiment flag when the server already has
the feature. These flags are `minecraft:update_1_21`, `minecraft:bundle`
and `minecraft:winter_drop`. Namespaced flags from other mods can pass
through. Custom enchantment attribute names, armor trim overrides and
biome music fields follow the client's layout. A client expecting one
biome music track receives the first choice from a weighted list.

The [embedded registry data](../data/translation/trials.nbt) comes from
the vanilla protocol reports for 766–769. Each named compound contains
registry keys and their network NBT payloads as byte arrays. Identical
snapshots share the same bytes. The [registry index](../src/translate/trials_packs.gyr)
records their offsets and missing tag groups. The [numeric maps](../src/translate/trials_ids.gyr)
encode consecutive ID ranges and the available substitutions for missing
entries. The executable reads these tables directly, without downloading
server data at startup.

## What players see

* **Recipes.** A server running 1.21.1 or earlier sends named recipes.
  Rift builds the client's recipe displays, furnace and smithing inputs,
  and sorted stonecutter choices. Placement and seen-recipe messages use
  the original backend names. In the other direction, a client with the
  old recipe book sees generated names such as `rift:recipe/311`.
  Consecutive unlock packets produce one replacement list followed by the
  unlocks when the next different play packet arrives. Unknown recipe
  names and displays without an available result are skipped.
* **Inventories.** Cursor, inventory and equipment updates follow the
  receiving client's menu layout. The proxy splits and combines food,
  consumable and remainder components. When a 1.21.4 model uses multiple
  data values, 1.21.3 can display only its first numeric value. A model
  with no numeric value loses the model override. Some newer items use
  older visual substitutes.
* **Movement.** A 1.21.2 or 1.21.3 client can send motion before it
  accepts a teleport. Rift pairs the teleport with a ping and forwards
  acceptance first to the older backend. Older clients also get motion
  or a silent impulse for teleports carrying velocity. Experimental
  minecarts jump to the last track step. A relative vehicle teleport
  needs a known mount. Older worlds use a sea level of 63.
* **Blocks and entities.** Rift translates block states in chunk palettes,
  block updates, falling blocks and minecart displays. Older clients see
  available substitutes for new blocks and mobs. Boat types and wood
  metadata are converted in both directions. Rift remembers the two
  latest legacy boat spawns for delayed wood updates.
* **World loading.** When a client predates 1.21.4, Rift sends the
  1.21.4 backend a load acknowledgement after each Join Game and Respawn.
  An earlier backend never receives the new acknowledgement or the new block and
  entity picking requests. Legacy inventory picking can swap a main
  inventory item into the selected hotbar slot.

The backend decides the result of all actions. A substitution cannot add
a mechanic, recipe serializer or resource-pack asset to an older client.
The book cache is limited to 32,767 recipes and 8 MiB per translated
connection. Its pages come from the proxy's shared translation pool.
Invalid nested displays, excessive counts and malformed variable-length
fields fail the conversion before packets are queued.

## Verification

Run the native packet tests and exercise the built proxy with independent
TCP peers from the repository root.

```sh
make unit SUITES=src/translate/trials/tests
python3 tests/translate_trials.py --binary ./rift
python3 tests/translate_matrix.py --binary ./rift --versions 766-769 --deep
```

The TCP suite covers every directed pair and includes compression, custom
registry entries, nested stacks, teleport ordering, multi-packet recipe
bursts, full creative inventory clearing and chunk data. The matrix adds
captured vanilla registries, full chunk columns, lighting and batch replies.
