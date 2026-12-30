# Integration fixtures

## Packet layouts

[protocols.xz](protocols.xz) contains the inputs to the independent
[packet decoder](../protodef.py). The [manifest](../minecraft_data.json)
pins 40 PrismarineJS minecraft-data schemas by revision, path and SHA-256.
The decoder checks the digest of each original JSON file before applying
the documented stream codec corrections.

The [four additional layouts](../schema_patches.py) build on 26.1.2.
From 26.1.2 onwards the fixture includes the configuration and play
packet IDs and six registry mappings from the official data reports.
Every observed packet must have a known layout and consume its entire body.
An unverified layout fails the test if it appears.

The matrix and real-world checks use the local fixture. To regenerate it
with Java 25, run the following command at the repository root.

```sh
python3 tests/refresh_protocols.py
```

Set `RIFT_JAVA_25` to an absolute executable path if needed. The script
fetches checksummed inputs, runs the data generator in a temporary directory
and writes the compressed fixture. To use existing reports, pass
`--reports DIR_26_1_2 DIR_26_2 DIR_26_3 DIR_26_4 DIR_26_4_1`. Each directory must contain
`packets.json` and `registries.json`. Use `--schemas DIR` to select the
minecraft-data cache and `--output PATH` to compare a separate build.

## World registries

[The translation matrix](../translate_matrix.py) uses
[translate_registries.xz](translate_registries.xz) for the vanilla registry
payloads of protocols 735 through 779. Up to 777 the source is Rift's synchronized
registry reports in `crates/rift-translation/data/registries` at commit
`69bbf7dca1f869c75c4e822313f49437b6e32110`. Those reports came from sessions
with the vanilla versions pinned in [servers.json](../servers.json).
The 26.4 and 26.4.1 payloads are encoded from the registry data in the
server jars pinned there.
Running the matrix needs only Python and the proxy.

The XZ stream contains records in protocol order. Each starts with the
unsigned 16-bit protocol and unsigned 16-bit payload count. Each payload has
an unsigned 32-bit byte length followed by its bytes. All three integers are
big-endian. Payloads omit packet IDs, frame lengths and transport compression.

| Protocol | Payloads |
|---|---|
| 735–736 | Named NBT dimension list from Join Game |
| 751–763 | Named NBT registry codec from Join Game |
| 764–765 | Anonymous NBT registry codec from configuration |
| 766–779 | One configuration Registry Data body per registry, with all elements present |

When adding versions, preserve the reports' registry and entry order, sparse
IDs and exact NBT numeric types. The proxy uses its own registry data.

## Permissions

[Permission fixtures](permissions/README.md) cover group resolution and imports.
