# The Nether Update and Caves & Cliffs

Rift translates the three boundaries below in both directions. The proxy
selects and combines them with the other [protocol stages](translation.md)
from the client and backend versions. Each stage keeps its own state for
the lifetime of that connection. A backend switch starts with a fresh
inventory, entity list, dimension table and light cache.

| Releases | Protocols | Changes at this boundary |
| --- | --- | --- |
| 1.15.2 and 1.16 | 578 and 735 | Named dimensions, client attributes, item and skull UUIDs, packed terrain, equipment lists, chat, commands and player controls |
| 1.16.4–1.16.5 and 1.17 | 754 and 755 | Variable world height, container transactions, metadata, map icons, registry tags, titles, combat and world borders |
| 1.17.1 and 1.18–1.18.1 | 756 and 757 | Combined chunk and light packets, biome palettes, compact block entities, simulation distance, scoreboard names and player listing |

## World changes and terrain

* A 1.16 client on a 1.15.2 server receives the three vanilla worlds and
  the dimension codec. In the other direction, a custom dimension uses
  the closest legacy appearance based on its ceiling, skylight and heat.
  A transfer between two worlds of the same type takes a 1.15.2 client
  through a temporary dimension so it discards old chunks. When the
  server asks to keep player attributes, Rift replays their latest values.
* The 1.15.2 format packs block states and heights across 64-bit word
  boundaries. Rift reads and writes that layout and the padded layout
  introduced in 1.16. It rebuilds palettes when several newer states
  share an older substitute. New Nether biomes use the old Nether biome.
* A 1.17 client receives partial 1.16 updates as section changes and
  block-entity packets. Clients through 1.16.5 can only display blocks
  at Y 0 through 255. Rift selects that range from a taller dimension,
  shifts the biome and light arrays to match and clamps its heightmaps.
  A 1.17.1 client can display a 1.18 world's full height.
* On the way to 1.18, early light updates are combined by chunk position
  and section. An explicit empty section supersedes earlier light data.
  Once the chunk arrives, later light packets pass through immediately.
  Unloading the chunk clears this state. On the way to 1.17.1, the light
  is sent before the column.
* Some 1.18 servers end the section array with one unused zero byte per
  singleton block palette. Rift accepts the exact zero-filled tail and
  unpadded data. It validates the section count against the dimension
  height when available. Block entities move between absolute NBT
  coordinates and the packed local position. Spawner data gains or
  loses its nested entity compound.

## Items and interactions

The Gyr registry tables come from Rift's per-release protocol reports
and its adjacent-version rules for renames and substitutions. The 1.16
dimension codec is embedded from the same vanilla capture as the other
Nether stages. No runtime mapping download is required.

* Items missing on an older client use a substitute with the original
  item's name, unless the server supplied a custom name. For example, a
  1.15.2 client sees a diamond sword labelled Netherite Sword. A click
  must return the matching stack in the same window and slot. Creative
  copies can also restore it in a different slot when the source is
  unambiguous in the player inventory. The snapshot is consumed once. Rift
  checks the count and the generated name or a digest of the complete
  custom stack. Creative input cannot select an ID through a private tag.
  Each stage keeps up to 512 bytes of these records, enough for 102
  tagless substitutions or 24 custom stacks. On eviction or mismatch
  the visible item follows the usual registry mapping. Creative changes,
  drag actions and double-clicks invalidate affected observations.
* Nested inventory and crossbow entries follow their item names. The
  1.16 boundary converts skull owner IDs and attribute modifier UUIDs.
  An older client gets separate equipment packets and skips smithing
  recipes. The enchanting window alone receives remapped enchantment
  hints. Older maps display the nearest supported Nether wood colors.
* On a 1.16.5 backend, a newer client reports changed slots after a
  click. The proxy keeps the preceding server stacks for the player's
  inventory and one open menu. Rejected transactions use a ping
  round trip. On a 1.17 backend, the proxy tracks up to 256 outstanding
  pings and remembers icon lists for up to 64 recently updated maps.
  When a 257th ping arrives, Rift replies to the oldest outstanding
  ping before adding the new one.
* Interactions carry the last observed sneak state when the sender has
  no sneak flag. Flight changes use the speeds last supplied by the
  backend. Jigsaw generation has no equivalent on 1.15.2.
* Entity metadata is adjusted for each tracked type. Newer mobs use
  available older forms, for example sheep for goats. Fields that only
  the newer mob supports are omitted. The server still controls
  movement, behavior and inventory authority.

## Text and unsupported features

A 1.15.2 client receives the nearest named chat color for RGB text.
Custom fonts are omitted. On clients before 1.16, advancement announcements
use literal square brackets around the original, localized title.
The component walker handles text hover
events, item and entity hover data, signs, book pages, names and lore.
It preserves ordinary server JSON without invoking the script formatting
language. The older chat packet has no sender UUID, so an upgrade uses
the zero UUID.

On the way to 1.17.1, the proxy replaces registry-backed command
arguments such as `minecraft:resource_or_tag` with a greedy string and
server-provided suggestions. It consumes each parser's registry name
and keeps command children and redirects intact. UUID arguments use the
same fallback on 1.15.2.

A client before 1.18 receives no separate simulation distance. In the
opposite direction the initial value follows the backend's view distance.
Scoreboard references use the same UTF-16 truncation as their names.
Older clients default to allowing a server listing and have text filtering
off. Unsupported light and vibration effects are omitted on 1.16.5.

## Verification

Run the focused Gyr tests and compressed TCP sessions from the project
root with a built proxy.

```sh
make unit SUITES=src/translate/caves/tests
python3 tests/translate_caves.py --binary ./rift
python3 tests/translate_matrix.py --binary ./rift --versions 393-758 --deep
```

The native suite checks every block state at the two boundaries where
their numeric IDs change. It also checks item, block, entity, sound,
particle and custom statistics registries and replays malformed packet
bodies.
The direct tests use scripted clients and backends for all six directions.
They compare the actual packet bodies, including independently encoded
terrain, command graphs, player settings and inventory clicks. The 1.17
backend also sends a burst of 257 pings to exercise the pending limit.
The deep matrix checks longer routes with captured vanilla registries,
complete columns, light masks and compressed traffic. These tests run
without downloading or starting a Java server.
