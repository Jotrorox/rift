# The Wild Update and Trails & Tales

The Gyr play translator converts each adjacent pair in both directions. Each stage owns one connection's conversion state. Packet numbers first resolve to a packet type and then to the destination ID. The 1.20 packet numbers are used internally, with additional identifiers for packets retired in earlier versions. A missing target operation can be consumed locally without reusing its number for an unrelated operation.

## 1.19.4 and 1.20–1.20.1

* Join Game and Respawn carry an extra portal cooldown in 1.20. A 1.20 client connecting to an older server starts with zero cooldown. The death location, world, seed and modes are preserved.
* The server controls the numeric IDs in synchronized registries. Rift normally appends new entries above the highest server ID. A 1.20 client gets its missing damage types, trim templates and cherry grove.
* A 1.19.4 client receives the update experiment flag and the eleven compatible vanilla trim patterns. The other five templates reference items unavailable in that version. When converting back to 1.20, Rift restores missing trim patterns into unused positions so the list can be sent to 1.20.5 and newer clients. Existing server entries keep their IDs.
* Sign block entities are converted both in chunk columns and in standalone updates. An older client sees the front text. When the backend opens the back for editing, the next edit at that exact position is sent to the requested side. A write to a synthetic back on an older server is ignored. Filtered lines, colors, glow and unrelated block entity data survive a round trip.
* Chunk columns, section updates and standalone light packets translate their light flags independently. The translator checks packed lengths, section bounds, light masks and 2,048-byte arrays. Block states are remapped in single-value, indirect and global palettes.
* Recipes, advancements, inventory updates, equipment, trades and clicks convert the item IDs in every embedded stack. Item NBT is preserved. Recipes that the receiving release cannot deserialize are omitted. New advancement telemetry flags default to false.
* Displayed items, entity metadata, particles, sounds, statistics, menu types and tags follow the same registry mappings. Existing data-pack tag definitions win over defaults. A missing block or item can look like its closest available counterpart on an older client. Gameplay remains authoritative on the backend.

## 1.19.3 and 1.19.4

* Hurt sounds and animations use the backend's damage-type registry, including customized entry IDs. A dismounting teleport generates a passenger list update first. Other riders stay seated.
* Older clients receive the packets inside a bundle in order. The delimiters and the standalone biome refresh have no equivalent in 1.19.3. Those biome changes appear the next time the chunk is sent.
* Biome precipitation, sound references, damage types, trims, menu IDs, horse metadata and recipe notifications use the recipient's schema. Unsupported display entities have an armor-stand substitute. A 1.19.3 client sees an infinite effect as the maximum representable positive duration.
* The command graph retains redirects and suggestions. A missing parser becomes a greedy argument with backend suggestions. Server icons convert between data URLs and PNG bytes. The secure-chat flag is preserved and signed chat packets keep their original signatures.

## 1.19.1–1.19.2 and 1.19.3

* A 1.19.3 client receives the vanilla feature flag immediately after Join Game. On respawn, the proxy retains entity metadata and refreshes a dead player's health once. The backend's next health update takes effect normally.
* The player list keeps profile properties, including skin signatures. Combined updates split into one legacy packet per affected action. A legacy client needs a player profile to render the entity, so it cannot hide an individual profile from the list while keeping that player visible.
* Newer clients apply the server's own chat decoration to unsigned content. Older clients receive the decorated component as system chat, including the server's chosen translation key, parameter order and styles. Full filters suppress delivery. Partial filters replace masked UTF-16 units with `#` before formatting.
* Chat signatures, profile keys, previews and signed arguments cannot be reused across this boundary. Messages sent to a different signing format retain the text, timestamp and salt with empty signature fields. The proxy advances delivery offsets without asserting that a client accepted any message. Backends requiring signed chat may reject these messages.
* Sound events, explosion coordinates, resource command arguments, recipe categories and metadata serializers are converted in both directions. The retired door and gate events become sounds at the center of the original block.

## 1.19 and 1.19.1–1.19.2

The server keeps its assigned chat-type IDs and receives unsigned chat in its own format. The proxy uses the registry sent at Join Game to render player messages. The 1.19 `team_name` parameter becomes `target` in 1.19.1, and the conversion reverses for 1.19 clients. Each direction keeps the distinction between ordinary chat and the action bar. Missing `system` and `game_info` types receive new IDs after the last server entry. A subsequent Join Game clears the old registry and its ID assignments.

## 1.18.2 and 1.19

* Join Game and Respawn convert between a dimension element and its registry key. Custom dimension data is retained for later respawns. Matching ignores the order of dimension fields. A missing death location remains absent.
* The 1.19 entity spawn packet combines older object and mob spawns. Falling blocks use the destination block-state registry. A painting's motive moves between the old spawn and the new entity data. If a 1.19 server omits the motive, an older client receives the default painting before the next packet.
* Legacy vibration signals become particles. Loom button indices, beacon selections, merchant offers and 1.19 effect data adapt to the selected protocol.
* Digging and placement keep a bounded queue of 64 pending predictions per connection. Translated block updates precede their acknowledgements, including changes inside section updates. Using an item without a target gets an immediate response when the backend cannot supply one.
* A legacy slash command becomes a command packet. Ordinary chat remains chat. A 1.18.2 server's 256-character limit includes the slash. Commands that would exceed that limit and chat text beginning with a slash are dropped to avoid executing a truncated or unintended command.
* Messages from legacy clients use the current time without letting timestamps move backwards. Unsigned conversion cannot provide a signing identity to a server requiring secure chat.

## Data and verification

The checked-in Gyr tables and the named-root NBT in `data/translation/wild.nbt` come from Rift's per-release protocol reports, registry rules and vanilla synchronization data. The asset stores each distinct registry once, under the first protocol using it. The translator reads it at compile time. No reference implementation or separate mapping service is required at runtime.

Run `make unit SUITES=src/translate/wild/tests` for focused packet and state tests. Run `python3 tests/translate_wild.py --binary ./rift` for the TCP checks against a built Gyr proxy. The scripted clients and backends cover all 30 directed combinations of protocols 758 through 763, including commands, chat and digging replies through all five stages. No separate Java server is required.
