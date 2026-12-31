# Minecraft 1.12.2 to 1.14

Rift translates both ways across the 1.13 flattening and the 1.14 Village
& Pillage update. A 1.12.2 player joining a 1.14 server crosses protocols
340, 393, 404 and 477 in sequence. Each step keeps its own state for the
current connection. The [translation guide](translation.md) covers version
selection, discovery and backend switches.

## What changes at each boundary

| Versions | What Rift converts |
| --- | --- |
| 1.12.2 ↔ 1.13 | Numeric item IDs and damage values, block states, named plugin channels, tab completion, recipe IDs, entity metadata, particles, paintings and statistics |
| 1.13.2 ↔ 1.14 | Packed block positions, chunk light and heightmaps, screen IDs, merchant offers, recipe codecs, villager professions, sleeping poses, commands and view centers |

The backend remains authoritative for inventory, recipes and movement.
An older client can see a substitute for an item, mob or window introduced
after its release. It cannot provide all the interactions of a newer UI.
For example, 1.12.2 shows a trident as an iron sword named Trident.
Returning the exact stack in a click on that slot restores the trident.
In creative mode, copying the stack to a different player inventory
slot also restores it when Rift can identify a single source.
Newer crafting stations with no corresponding recipe kind on the client
are omitted from the recipe list.

## Recipes and commands

A 1.12.2 server sends numeric recipe IDs. On join, Rift gives a newer
client the corresponding vanilla declarations, tags and command root.
In the opposite direction it reads server declarations and matches
recipes by identifier or a known result. Unknown recipes are omitted from
legacy unlock lists. A 1.14 server still sends four book switches with
unlocks, even though its client sends eight in a settings update.

For a 1.13 client completing commands on a 1.12.2 server, Rift remembers
the transaction ID, leading slash and replacement range. Completion
positions count UTF-16 code units, including characters outside the
basic multilingual plane. Command arguments with an unsupported registry
parser use server suggestions.

## Plugin channels

Rift converts vanilla channels and BungeeCord messages in both directions.
A custom 1.12 channel with uppercase characters or punctuation travels as
a reversible name in the `rift:legacy/` namespace. The mapping also applies
to the NUL-separated names in registration packets. A channel too long
for a legacy recipient cannot be registered there.

## World state and lighting

A 1.12.2 client derives some shapes from nearby blocks. For newer clients,
Rift calculates those shapes when it receives a column, a block update or
an explosion. It can correct the edge of a visible column after a neighbor
arrives. This applies to connected fences, walls, panes, stairs, redstone
and other blocks whose appearance depends on adjoining cells. Block
entities supply details such as bed colors, banner dyes and skull rotation.
An older client gets synthesized block entities for those states when the
server omits them.

Each connection to a 1.12.2 backend retains neighbor information for up
to 32 columns of 4 KiB each. A column that exceeds that space keeps only
the cells needed for special states and connections when possible. A
column that still exceeds the limit is sent normally and left out of the
cache. If the necessary neighbor has been evicted, a boundary shape can
remain approximate until the server updates it.

Minecraft 1.14 separates light from chunk data. Rift splits inline light
out of older columns, builds the motion-blocking and surface heightmaps,
and sends a view center. For an older client it merges pending partial
light updates by column and section before sending the chunk. The newest
value for a section wins. Pending light is bounded to 64 packets and
1 MiB per connection. A missing sky array defaults to full light in the
Overworld, and missing block light defaults to zero. A light-only update
after the chunk has been sent cannot relight that chunk on an older
client until another chunk packet arrives.

## Text and entities

The 1.13 boundary translates vanilla message keys in chat, titles, menu
names, player lists, signs, advancements and other components. For a key
without an older equivalent it uses the English template from the server
language file. Message arguments remain components, preserving styles
and nested translations. Unknown plugin keys pass through unchanged.

Each step tracks entity classes and sleeping poses, acquiring additional
[tracking space](translation.md#what-players-get) after 512 entities.
The 1.14 step also keeps twelve recent sound sources. If a
server sends a moving sound for an entity with no known position, the
older client skips that sound. A respawn clears world-specific state.

## Embedded data and verification

The three `data/translation/flatten*.nbt` files are uncompressed NBT
compounds containing named byte arrays. Rift reads these files at build
time. The version reports, packet ordering and registry sources are
listed in [the third-party notices](../THIRD_PARTY_NOTICES).

| File | Contents |
| --- | --- |
| `flatten.nbt` | Packet ID pairs, big-endian registry mappings, object and metadata layouts, item variants and the motion-blocking mask |
| `flatten_legacy.nbt` | Initial vanilla recipes, tags and command root, names indexed in both directions, and legacy recipe results |
| `flatten_world.nbt` | Protocol 393 block properties, neighbor attachment masks, language key renames and English templates |

Run the native fixtures from the repository root with the project's
pinned Gyr compiler. The TCP suite requires a built proxy.

```sh
make unit SUITES=src/translate/flatten/tests
python3 tests/translate_flatten.py --binary ./rift
```

The TCP suite uses compressed connections in both directions across each
individual boundary and across the full 1.12.2 ↔ 1.14 route. It checks
packet contents in each recipient's protocol, including the packets
the client sends back to the backend.
