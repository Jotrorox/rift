# Vanilla registry defaults

Rift embeds these files when compiling the [protocol translator](../../docs/translation.md).
The executable needs no separate data directory. When changing a table,
update its byte offsets, network IDs and corresponding protocol tests together.

## Early releases and configuration

| Files | Data used by the translator |
| --- | --- |
| [flatten.nbt](flatten.nbt) | Vanilla packet and registry mappings for protocols 340, 393, 404 and 477, indexed by the [flattening tables](../../src/translate/flatten_tables.gyr). |
| [flatten_legacy.nbt](flatten_legacy.nbt) | Recipes, tags, command root and [named registry mappings](../../src/translate/flatten_names.gyr) for the transition from 1.12 to 1.13. |
| [flatten_world.nbt](flatten_world.nbt) | Block geometry, neighbor masks and language entries for protocols 340 and 393. The [table checks](../../src/translate/flatten/tests/data.gyr) verify all 4,275 lookup offsets and the key order in each direction. |
| [wild.nbt](wild.nbt) | Synchronized vanilla registries for [1.18.2 through 1.20.1](../../docs/translation-wild.md). Identical registries use the first protocol's snapshot. |
| [trails_tags.nbt](trails_tags.nbt) | The vanilla Update Tags packet for the [1.20.2 configuration phase](../../docs/translation-trails.md). |
| [trials.nbt](trials.nbt) | [Registry snapshots for protocols 766–769](../../docs/translation-trials.md) with the serialized payloads stored as byte arrays. |

## 1.21.11 registries

[environment.nbt](environment.nbt) is a big-endian, uncompressed NBT file
with an empty root name. Rift embeds it at compile time. It holds the small
set of protocol 774 defaults that a 773 backend cannot send.

| Root member | Source in Rift’s vanilla 1.21.11 server registry reports |
| --- | --- |
| `minecraft:timeline` | All four timeline entries in network order |
| `minecraft:zombie_nautilus_variant` | Both variant entries in network order |
| `dimension_defaults` | The `attributes` compounds of the overworld, Nether and End. Rift derives cloud height from the server’s dimension settings. |
| `minecraft:lunge` | Lunge’s synchronized enchantment data |
| `minecraft:spear` | The spear damage type |

The source reports were the registry captures for protocol 774 in Rift’s
former translation data. Each member keeps the original tag types and
names. When replacing an entry, preserve the order of the timeline and
variant compounds because registry IDs and tag membership depend on it.
The [Gyr checks](../../src/translate/tests/translate_mounts.gyr) cover both
directions of the conversion.

## Nether Update codecs

[nether_legacy.nbt](nether_legacy.nbt) is the protocol 736 vanilla
dimension list. [nether.nbt](nether.nbt) is the protocol 751 Join Game
codec, including the 79 biomes with their original sparse IDs. These
are uncompressed, big-endian named roots with an empty name, encoded
from Rift’s synchronized server registry reports.

The [converter](../../src/translate/nether_registry.gyr) uses the vanilla
entries as defaults on respawn and copies the biome compound when an
older backend provides only dimensions. When replacing these reports,
update the corresponding byte ranges and the biome IDs. The
[world tests](../../src/translate/tests/translate_nether.gyr) identify the
four entries independently by name and check the complete wire bytes.

## 26.x registry additions

[clocks.nbt](clocks.nbt) holds the two vanilla world clocks and the
cat, cow, pig and chicken sound registries from the synchronized 26.1
reports. As with the timeline entries, the order determines the network
IDs. The [clock converter](../../src/translate/clocks_registry.gyr)
uses the world's own clock indices when a server supplies them.

[fluids.bin](fluids.bin) is a bit per protocol 774 block state in the
original registry order. For state `n`, bit `n % 8` of byte `n / 8`
is set for water, lava, bubble columns, kelp, kelp plants, seagrass,
tall seagrass and any state whose `waterlogged` property is true. The
[chunk converter](../../src/translate/clocks_chunk.gyr) counts those
cells as it translates each section to the 26.1 format. The
[tests](../../src/translate/clocks/tests/clocks.gyr) cover single,
local and global palettes.

[releases.nbt](releases.nbt) is a named compound with an empty root name
in the same uncompressed format. Its `minecraft:sulfur_caves` biome and
`minecraft:sulfur_cube_hot` damage type come from Rift’s synchronized 26.2
registry reports. The [registry converter](../../src/translate/sulfur_registry.gyr)
appends missing defaults after the backend entries so the backend’s assigned
IDs stay valid. A data pack supplying the same key takes precedence.

[poplar.nbt](poplar.nbt) holds the 26.3 defaults from the corresponding
Rift registry reports. Its named root contains the dappled forest biome
and the complete block state provider, block transformer and decorated
pot pattern registries. Block transformer values are lists. Other values
are compounds. The [26.3 converter](../../src/translate/poplar_registry.gyr)
adds missing registries before the first tag update or configuration
finish, preserving custom server entries. The
[tests](../../src/translate/clocks/tests/translate_poplar.gyr) cover registry
ordering, dynamic biome tags, movement paths and the 16-bit block palette.

[frost.nbt](frost.nbt) holds the 26.4 defaults from the vanilla server's
own data. Its named root contains the complete block sound set and dispense
behavior registries, the ice cave biome, the cold sulfur cube archetype,
the Flurry jukebox song and the honeycomb block transformer. The
[26.4 converter](../../src/translate/frost_registry.gyr) appends whatever a
server leaves out, and the [ID tables](../../src/translate/frost_ids.gyr)
and [tags](../../src/translate/frost_tags.gyr) come from the reports of the
same release. The [tests](../../src/translate/clocks/tests/translate_frost.gyr)
cover registries, items, movement, explosions, commands and settings.

## Spring to Life registries

[spring.nbt](spring.nbt) contains the eight registries added in 1.21.5,
encoded from the synchronized vanilla reports in the same format as
[environment.nbt](environment.nbt). The
[registry converter](../../src/translate/spring_registry.gyr) also tracks
the server’s assigned cat and frog indices for older clients. If updating
the cat or frog order, update the corresponding ID lists in
[spring_tags.gyr](../../src/translate/spring_tags.gyr). The
[Spring to Life checks](../../src/translate/tests/translate_spring.gyr)
cover both directions of the conversion.
