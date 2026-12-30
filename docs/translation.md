# Protocol translation

Players on Java Edition 1.12 through 26.4.1 can join servers across the
supported release range. Rift keeps the client on its own protocol during
the first login, fallbacks and `/server` switches. Players on earlier
releases need a backend with the same protocol number.

## Choosing a backend version

Declare the release name or protocol number on the backend. A declaration
takes precedence over discovery.

```lua
return {
    listeners = { public = "127.0.0.1:25565" },
    backends = {
        lobby = { address = "127.0.0.1:25566", version = "1.21.8" },
        games = { address = "127.0.0.1:25567", version = 770 },
    },
    routes = { public = "lobby" },
    translation = { enabled = true, detect = false },
}
```

A 1.21.6 client can join both backends in this example. The proxy uses
protocol 772 for the lobby and 770 for games. The client keeps protocol 771
throughout the transfer.

| Setting | Default | Behavior |
| --- | --- | --- |
| `translation.enabled` | `true` | Allow cross-version connections. The shorter setting `translation = false` disables it globally. |
| `translation.detect` | `true` | Send a status request to a backend with no declared version before login. |
| `translation.clients` | `"all"` | Select the client versions to translate by default. |
| `backends.<name>.version` | Unset | Use a known release name or a protocol number. Without a declaration or discovery, Rift uses the client's protocol. |
| `backends.<name>.translation` | Inherited | Replace `translation.clients` for one backend. |
| `service_groups.<name>.version` | Unset | Declare the protocol for all instances of a [service group](managed-servers.md#route-and-scale-service-groups). |
| `service_groups.<name>.translation` | Inherited | Replace `translation.clients` for every instance of the group. |

## Choosing which clients to translate

Clients using the backend's own protocol always pass the version check.
For other clients, Rift uses the backend or group setting if present.
Otherwise it uses `translation.clients`. A global `translation = false`
or `translation.enabled = false` disables translation even when a backend
would allow it.

In this example, the lobby accepts its own version and newer clients.
The arena accepts only its own protocol. The building server accepts its
own protocol, all 1.20 clients and clients on 1.21.4 or later.

```lua
translation = { clients = "newer" },
backends = {
    lobby = { address = "127.0.0.1:25566", version = "1.21.4" },
    arena = { address = "127.0.0.1:25567", version = "1.21.4", translation = false },
    building = {
        address = "127.0.0.1:25568",
        version = "1.21.1",
        translation = { "1.20.*", ">=1.21.4" },
    },
},
```

| Selector | Additional clients accepted |
| --- | --- |
| `"all"` or `true` | All supported versions. |
| `"none"`, `false` or `{}` | No other versions. |
| `"newer"` or `"older"` | Clients with a higher or lower protocol number, respectively. |
| `"1.20.4"` or `"765"` | A single protocol. Both examples include 1.20.3 because it shares protocol 765 with 1.20.4. |
| `"1.20.*"` or `"1.20.x"` | Every release from 1.20 through 1.20.6. Use `"26.*"` for all 26.x releases. |
| `"1.16-1.18.2"` | Every release in the range, including both ends. Wildcards are allowed at either end. |
| `">=1.19"` or `"1.19+"` | 1.19 and later. |
| `"<=1.16.5"` | 1.16.5 and earlier, down to 1.12. |

Quote protocol numbers in selectors. Combine up to 64 strings in a Lua
array with consecutive indices starting at one. A client only needs to
match one entry. A group's selector applies to new connections to
already running instances as well as future instances.

## Discovering versions and choosing a fallback

With discovery on, Rift probes backends that allow translation and have
no declared version. It sends the client's protocol number in a separate
status handshake. It caches the backend's reported protocol for 30 seconds,
keyed by socket address and client protocol. A status failure or a two-second
timeout falls back to the client's protocol for five seconds. The cache has
128 entries. For a known server version, a declaration avoids the extra
round trip and the fallback.

When the backend version is known, Rift skips that backend if the
requested translation is unavailable or the client selector excludes it.
Normal routing can still select a compatible fallback. When relaying a
server-list response, Rift adjusts `version.protocol` only if the selector
permits translation between the client and the reported version. The
displayed version name stays intact.

## Supported groups

Connections using the same protocol bypass the translator. This includes
release aliases such as 1.21.7 and 1.21.8. The [release table](../src/translate/versions.gyr)
lists accepted names from 1.8.9 through 26.4.1. The first eight protocols
through 1.11.2 require a matching backend.

The table covers the other 44 protocols. Each row highlights changes in
that part of the range. Rift combines the necessary conversions in order,
in **both directions**, including between rows. A 1.20.1 client on a
1.21.8 server, for example, gets the registry inside Join Game and older
item stacks in its inventory. The server sees a 1.21.8 connection.

| Releases | Protocols | Changes handled |
| --- | --- | --- |
| 1.12–1.12.2 | 335, 338, 340 | Moved play packet IDs and conversion between VarInt and 64-bit keep-alives. |
| 1.13–1.13.2 | 393, 401, 404 | Flattened item and block IDs, packed chunk states, entity metadata, recipes, advancements, books, trader lists, command suggestions and boss bars. See [the flattening and Village & Pillage](translation-flatten.md). |
| 1.14–1.15.2 | 477, 480, 485, 490, 498, 573, 575, 578 | Villager metadata, merchant demand and restocking, repair recipes, dig corrections, 3D biomes, world changes, respawns, entity spawns, inventory, blocks, particles and sounds. |
| 1.16–1.16.5 | 735, 736, 751, 753, 754 | Dimension and biome registries, book editing, recipe books, chunks, block updates, piglins, inventory and sounds. |
| 1.17–1.17.1 | 755, 756 | Window state, cursor stacks, book pages, signing and batched entity removals. See [world height and inventory changes around 1.17](translation-caves.md). |
| 1.18–1.18.2 | 757, 758 | Dimension registries, respawns, biome and block tags, and widened effect IDs. |
| 1.19–1.20.1 | 759, 760, 761, 762, 763 | Chat and command formats, player lists, signed arguments, damage types, bundles, signs, trims, portals and light updates. See [The Wild Update and Trails & Tales](translation-wild.md). |
| 1.20.2 | 764 | Configuration packets, acknowledgements, registry synchronization and chunk batches. See [the configuration phase](translation-trails.md). |
| 1.20.3–1.20.6 | 765, 766 | Network text components, resource packs, split registry data and item stacks with data components. See [1.20.2 through 1.20.6](translation-armored.md). |
| 1.21–1.21.3 | 767, 768 | Enchantments, painting variants, recipe displays, player movement and inventory data. See [1.20.5 through 1.21.4](translation-trials.md). |
| 1.21.4–1.21.11 | 769, 770, 771, 772, 773, 774 | Configuration registries and tags, dimension and biome attributes, timelines, chunk palettes, block states, entity metadata, commands, packed motion, rotations, inventory, nested item components, recipes, particles, sounds and world border timing. |
| 26.1–26.3 | 775, 776, 777 | World clocks, interactions, session UUIDs, world settings, block palettes and bed rendering, light masks, attributes, entity movement and metadata, registries, item templates, particles, chat masks, teleport acknowledgements and team colors. |
| 26.4–26.4.1 | 778, 779 | Login encryption and delayed compression, packed teleports and head turns, seedless worlds, explosions, block sound and dispenser registries, command argument types, item components, sounds, particles, tags and game rule updates. |

## What players get

When a client lacks an inventory item, Rift labels its substitute with
the original item's name. Server-supplied names take precedence. For
example, a 26.2 client sees a yellow bed named Straw Bed on a 26.3 server.
Returning the exact stack in creative mode restores the straw bed. A
player can copy it to a different inventory slot when Rift can identify
one source. Moves can also clear the source immediately before placing
the stack in another slot. A click can restore the item when it returns
the full stack for the same window and slot. For a 1.21.4 or earlier
client on a newer backend, Rift restores the carried item before computing
the component hashes the backend expects. Clients from 1.21.5 onward
send item IDs, counts and component hashes during clicks. Without the
full components, the backend may need to correct those predictions.

Rift checks each return against the stack it sent and consumes the record
once. A different count, tag or component follows the ordinary mapping
for the visible item. So does an ambiguous copy, for example when two
harnesses share the same custom name and both appear as the same saddle.
Only the player inventory supplies creative copies. A container snapshot
cannot restore an item in the hotbar. Clicking another slot leaves the record
intact unless the operation can also change the saved slot. A stage
that needs these records uses up to 4 KiB from the shared pool.
The [Caves & Cliffs stages](translation-caves.md)
use a smaller inline cache. Oversized or evicted stacks still display
their names and follow the ordinary mapping on return.

* A 1.12 client and a 1.12.1 or 1.12.2 backend use incompatible recipe-book
  placement actions. Across that boundary, players craft manually. The proxy
  tracks up to 16 simultaneous 64-bit keep-alive requests for older clients.
* A 1.13 client sees dead coral fans in place of dead coral plants. A 1.13
  backend edits only the main hand. To edit an off-hand book on that backend,
  Rift sends a Swap Hands action on each side of the edit.
* A 1.14 client sees parrots for bees, hay for bee nests and barrels for
  beehives. On a 1.15 server the proxy requests immediate respawn for the
  older client when the game rule is on. The 1.14 format samples biome
  cells at sea level. In the other direction, a 1.15 client receives a
  zero seed hash and the same biome samples at every height.
* A 1.16 or 1.16.1 client sees piglins in place of piglin brutes. The
  old biome format uses vanilla IDs. Unrecognized custom biomes and IDs
  above 511 use plains. When an older backend adds a dimension type or
  overrides a vanilla type, Rift retains up to 256 KiB of changed entries
  for respawns. Identical registries can share storage across players.
  The join fails if the retained data exceeds the limit.
* On 1.17, a cursor stack arrives separately from the rest of the window.
  Rift forwards it immediately. A later full-window refresh on a 1.17.1
  client repeats the most recent cursor stack when it fits in 64 KiB
  and storage is available.
* When an older 1.18 server supplies no biome tags, Rift supplies the vanilla
  1.18.2 tags in vanilla registry order. Custom biome order can change their
  meaning.
* Some releases use incompatible chat signing formats. When Rift cannot
  preserve a signature, a server that requires signed chat may reject
  the message. See [chat across the 1.19 releases](translation-wild.md).
* The [1.20.2 configuration phase](translation-trails.md) lets a server
  send registries before the player enters a world. For older clients
  Rift puts those registries into Join Game and acknowledges chunk batches.
* A 1.21.2 or newer client sees recipe displays for an older server's
  named recipes. In the other direction Rift generates names for the
  older recipe book. See [recipes, inventory and player movement](translation-trials.md#what-players-see)
  for the differences between 1.20.5 and 1.21.4.
* Between 1.21.4 and 1.21.5 Rift translates experience orbs, equipment,
  heightmaps, animal variants and inventory predictions. Older clients
  display the smallest experience orb when its value is only available in
  a later metadata packet. On an older backend, Rift retains up to 16 KiB
  of server-supplied component patches per player for click predictions.
  Individual patches over 4 KiB are skipped. The backend can correct a
  prediction by sending the authoritative slot again. The 1.21.4 and
  1.21.5 protocols share signed chat bodies and signatures.
* A 1.21.5 client sees a ghast for a happy ghast, a heavy core for a dried
  ghast, and saddles for harnesses. The new music discs use available
  stand-ins on older clients. Dialog controls and waypoints are unavailable
  on 1.21.5. The proxy supplies the vanilla dialog registry when a newer
  client connects to a 1.21.5 backend.
* A 1.21.8 or earlier client sees allays for copper golems, armor stands for
  mannequins and trapdoors for shelves. The proxy maps packed motion to the
  available velocity range and uses the last known player rotation for
  relative turns. Spawn positions use the last dimension entered by the
  player. Debug subscriptions retain server tick times. If a 1.21.9 or
  later server requires a code of conduct, Rift
  disconnects older clients. It never accepts on the player's behalf.
* Clients before 1.21.11 see swords in place of spears and squid in place
  of nautiluses. Breath of the Nautilus uses Water Breathing. Spear stabs
  have no effect on an older backend. A 1.21.11 client receives vanilla
  timeline and zombie nautilus defaults when connecting to older servers.
  Biome audio uses the first music choice, and bee and wolf anger times
  use the last game clock update.
* A 26.1 client on an older server gets overworld and End clocks driven by
  the server's day time. Earlier clients use the overworld clock and see
  dandelions in place of golden dandelions. Their item format cannot
  represent animal sound variants or direct holder sets in components
  that require tag names. Rift leaves these components out. The 26.1
  game rule screen cannot query or change rules on earlier servers.
  An operator can still use the server's `/gamerule` command. Clients
  before 26.1 see the new spawn-protection warning in English, with
  the original player name and formatting.
* A 26.2 or newer client connecting to a backend before 26.2 receives a
  fresh telemetry session UUID. A 26.1 client sees slimes for sulfur
  cubes. Rift restores the bed block entities needed for rendering and
  caches the floor heights of up to 256 dimension types per backend.
* A 26.3 client receives vanilla block transformers, state providers and
  decorated pot patterns when the backend lacks these registries. Older
  clients skip transient blocks and post-processing effects and see the
  endpoint of each movement path. Rift splits long relative moves to fit
  signed shorts. Paths longer than 4,096 steps are rejected. The proxy uses
  the client’s actual movement after a teleport to fill the acknowledgement
  required by 26.3. A client on an older backend receives mining feedback
  for up to 6,000 ticks without another block update. Particle effects
  from 26.3 have three speed components. Earlier clients get the largest
  component as a single speed and use their built-in randomization.
  In the other direction Rift repeats the single speed on all three axes
  and selects the default randomization.
* A 26.3 or earlier client sees quartz, diorite and concrete shapes for
  the calcite, snow brick and packed ice brick blocks of 26.4. Icicles
  look like pointed dripstone and ice crystals like amethyst clusters.
  A frostbite appears as a zombie and an ice ball as a snowball. 26.4
  sends knockback in a packet of its own, which these clients receive as a
  silent explosion.
* 26.4 sends the biome of every block and no longer the seed's hash.
  Earlier versions send one biome for each cube of four blocks. Rift
  converts between the two, so grass and sky colors can change a few
  blocks away from the real border.
* A 26.4 client on an older server receives the vanilla block sound sets,
  dispenser behaviors, ice cave biome and other entries it expects. Rift
  fills in the tags that only 26.4 defines unless a data pack supplies
  them. An older client completes commands from a 26.4 server with the
  closest argument type it knows. The server still checks the command.
* 26.4.1 numbers the game rules that an operator's client changes.
  Otherwise it behaves like 26.4.
* Each conversion stage tracks the first 512 entities requiring
  type-specific metadata changes inline. Crowded worlds can use up to 96
  additional 4 KiB pages per stage from the shared 128 MiB pool, for a
  total of 65,984 tracked entities. Rift frees empty pages on removal and
  releases all remaining pages on a world change or disconnect. A spawn
  that requires more tracking space than remains available fails the
  conversion. Nested item data is limited to 32 levels.
* Registry conversions target vanilla Java Edition. Rift translates channel
  names, registration lists and vanilla payloads such as trader lists at
  the 1.13 boundary. The proxy forwards custom plugin data without
  interpreting mod-specific packet layouts, item semantics or registry IDs.

## Implementation and checks

The [Gyr translator](../src/translate/translate.gyr) receives complete,
decompressed packets. A [route](../src/translate/route.gyr) keeps separate
state for each conversion, including request IDs, inventory state and
entity types. Matching protocols need no conversion storage. For different
protocols, Rift allocates space for the route's actual steps and releases
it when the route closes. A pending transfer has its own route, so a failed handover
does not overwrite the current world's state. A conversion can emit zero,
one or several packets. Replies travel back through the appropriate stages.
Rift validates the conversion before queuing the output and applies each
connection's compression and encryption independently.

The compact tables in the Gyr sources preserve the vanilla protocol numbers,
packet order, tag contents and registry changes from Rift's previous data
reports. These came from Mojang's server data generators and recorded vanilla
sessions. Earlier packet order used [ViaVersion packet enums](https://github.com/ViaVersion/ViaVersion/tree/22ea5afea51b01ec3e1d3f6d94cdf173d3dd3947).
Some early registry information came from [PrismarineJS minecraft-data](https://github.com/PrismarineJS/minecraft-data/tree/9b995542ab4a17837dee785439954e43d031b33e).
The [embedded registry defaults](../data/translation/README.md) are
compiled into the executable. The implementation has no runtime
dependency on external data files or those projects.

Run the Gyr tests and the local TCP checks from the project root.

```sh
make unit SUITES=src/translate
make build
python3 tests/translate_wire.py --binary ./rift
python3 tests/translate_standins.py --binary ./rift
python3 tests/network_gyr.py --binary ./rift --translated
python3 tests/translate_matrix.py --binary ./rift
```

The [wire tests](../tests/translate_wire.py) use local scripted clients and
backends to exercise compressed traffic, switching, probing, client selectors,
fallbacks, status replies and rejected connections. The [item tests](../tests/translate_standins.py)
exercise creative copies and moves across registry changes, including a
stack of four custom-named straw beds sent to every older client.
The [transfer tests](../tests/network_gyr.py)
switch players between native and translated backends for selected version
families. The [full matrix](../tests/translate_matrix.py) checks every
directed pair with captured registry data. Use `--smoke` for a shorter run,
`--pair 763 772` to check a single client and backend or `--deep` for
full terrain columns. Add `--concurrent` to hold all sessions open and test
traffic in both directions. The TCP tests require Python 3.11 or newer and
a built Rift binary.
