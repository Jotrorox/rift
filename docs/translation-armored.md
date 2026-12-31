# Connecting Java 1.20.2 through 1.20.6

Rift translates in both directions between 1.20.2 (protocol 764),
1.20.3–1.20.4 (765) and 1.20.5–1.20.6 (766). A player on 1.20.2
joining a 1.20.6 backend passes through both conversions. A 1.20.5 player
joining a 1.20.6 backend already speaks the same protocol.

Set the release or protocol number on each backend, or use
[backend detection](translation.md). A minimal setup with a 1.20.4 lobby
and a 1.20.6 world looks like this.

```lua
return {
    listeners = { public = "127.0.0.1:25565" },
    backends = {
        lobby = { address = "127.0.0.1:25566", version = "1.20.4" },
        survival = { address = "127.0.0.1:25567", version = 766 },
    },
    routes = { public = "lobby" },
    translation = { enabled = true, detect = false },
}
```

## Configuration and login

All three protocols configure the connection before play. For a 1.20.5
or 1.20.6 client Rift splits the old NBT registry into eight packets.
The order of entries in each packet determines the IDs seen by the client.
When an older server supplies a sparse biome registry, Rift preserves the
IDs used in chunk palettes and tags. It fills gaps with copies of the
plains biome named under `rift:reserved/biome/`. A gap of more than
1,024 missing entries in total or an ID above 65,535 fails the connection.

In the opposite direction Rift requests full registry entries from the
backend and collects the six registries understood by the older client.
Missing vanilla data comes from the embedded
[registry reports](../data/translation/trials.nbt). A custom entry needs
its own data. Rift tracks each connection's dimension type order, including
custom dimensions, for Join Game and Respawn. Armor trim and banner
patterns likewise follow the server's registry order.

An older client can hold one resource pack at a time. When a 1.20.2
backend offers a replacement, Rift clears the previous pack and supplies
a stable UUID derived from the URL. A 1.20.2 client reports results
against the most recent pack. It cannot remove a pack on request.

Before 1.20.5 the client has no cookie storage. During configuration
and play Rift can retain up to 64 cookies of 5,120 bytes each for that
backend connection. A request to transfer to another address becomes
a disconnect message with the destination on those clients.

## Differences in play

- Older clients receive JSON text and the older score actions.
  The newer clients receive NBT text, separate score resets and the
  event that closes their loading screen. A custom number format has
  no equivalent on 1.20.2.
- A 1.20.5 client on an older backend receives the reach attributes
  for its current game mode. Rift updates them when that mode changes.
  The signed chat paths preserve signatures, and a plain command from
  1.20.5 gets the acknowledgement window expected by 1.20.4.
- The converter remaps block states in chunk palettes, block updates,
  falling blocks and particles. A newer block or entity may appear as
  a similar older one. The backend decides what the player can do.
  An older client receives the slots it understands when an equipment
  update includes wolf armor.
- The older client cannot change its tick rate, display debug samples
  or reset chat on request. A 1.20.2 backend cannot toggle crafter
  slots. Rift omits those operations.

## Items

Protocol 766 changed network stacks from a single NBT tag to a set of
added and removed components. Rift translates inventory updates, clicks,
creative slots, trades, recipes, equipment, metadata and advancement
icons. It projects common data into the receiving format, including
display names, lore, enchantments, attributes, trims, potions, books,
fireworks, player heads, beehives, decorated pots and nested inventories.
The adventure-mode lists `CanDestroy` and `CanPlaceOn` support named
blocks, block tags and exact block-state properties.

Unknown plugin tags travel in `minecraft:custom_data`. When an old
client cannot represent an added component or a removed default, Rift
stores a validated copy in the reserved byte-array tag `rift:766`. The
same tag preserves the original item type when a stand-in is needed.
Plugins should leave this field intact on a round trip. A saved patch
is restored only when it parses completely and the item still corresponds
to the expected old type. For client input, restoring a substituted ID
also requires the unchanged server-issued stack. Clicks must match the
original slot. Creative copies can change slots when Rift can identify
a single source in the player inventory.

Nested inventories are projected through eight levels, with up to 256
slots per list. Deeper data remains available for the return trip. A
custom banner pattern, a block predicate with a range or a predicate
requiring an NBT test may survive the return trip without appearing in
the older interface. A recipe with an unknown serializer fails the
connection because individual recipes have no byte length on these
protocols.

Chat item previews use a separate format. For a `show_item` event,
Rift translates the item type and count between 1.20.4 and 1.20.5.
It also converts damage, repair cost, map ID, model data, unbreakable
status, display name and lore. Other item metadata may be omitted from
the preview. Old SNBT tags above 16 KiB and encoded name or lore fields
above 8 KiB are omitted to bound the work per preview.

## Verification

Run the [Gyr packet tests](../src/translate/armored/tests/armored.gyr) and
[compressed TCP tests](../tests/translate_armored.py) from the project
root after building Rift.

```sh
make unit SUITES=src/translate/armored/tests
python3 tests/translate_armored.py --binary ./rift
```

The TCP suite uses independent client and backend peers for all six
client/backend protocol combinations. It checks login, configuration,
registry assembly and splitting, resource packs, terrain, entity metadata,
item previews, equipment, inventory updates and responses. Thirteen paired vanilla item captures
also exercise both directions of the change to components.
