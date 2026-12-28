# Permission fixture corpus

[The permissions integration suite](../../permissions_gyr.py) runs the
resolution and import cases against the proxy. The [permission store
guide](../../../docs/permissions.md) describes the configuration and
administrator commands.

Every file is an object with:

| Field | Meaning |
| --- | --- |
| `kind` | `resolve`, `luckperms` or `wire` |
| `name` | The file name without the `<kind>-` prefix and `.json` |
| `description` | Optional prose |

## `resolve`: compile and check

```json
{
  "kind": "resolve",
  "name": "context-pairs-beat-rank",
  "now": 1000,
  "users": {"<uuid>": {"primary_group": "vip", "nodes": [<node>, ...]}},
  "groups": {"<name>": {"weight": 0, "display_name": "VIP", "nodes": [<node>, ...]}},
  "checks": [{"user": "<uuid>", "node": "fly", "contexts": {"server": "survival"}, "now": 1000, "expect": true}],
  "meta": [{"user": "<uuid>", "contexts": {}, "now": 1000, "expect": <meta view>}],
  "compiled": {"<uuid>": <compiled subject>}
}
```

- `users` maps a UUID (32 lowercase hex digits) to the user's optional
  `primary_group` and `nodes` (typed node JSON, possibly with uppercase
  that the reader must normalise). Only these users are checked.
- `groups` maps a group name to `weight` (default 0), optional
  `display_name` and `nodes`. `default` may be absent; it is still the
  implicit last parent of every user and contributes nothing then.
- `now` is the Unix time used for compilation and, unless a check or meta
  expectation sets its own `now`, for evaluation.
- `checks[].expect` is `true`, `false` or `null` (undefined). `contexts`
  defaults to `{}`. `node` is passed to `check()` as written: the
  implementation lowercases it, and an invalid node is `null`.
- `meta[].expect` is a meta view: `{"prefix", "suffix", "meta", "primary_group"}`,
  `null` for a missing prefix or suffix.
- `compiled` contains the exact subject produced for each user at `now` with
  revision 1. Entry order is significant.

Expiry is exclusive. A node or entry with `expires_at` (or `exp`) set to
`t` applies while `now < t`.

After changing a fixture, build the proxy and verify the expected decisions,
metadata and compiled subjects against the running server.

```sh
make build
python3 tests/permissions_gyr.py --binary ./rift
```

## `luckperms`: string node import

```json
{"kind": "luckperms", "name": "chat-meta", "node": {"type": "prefix", "key": "prefix.100.&6[VIP] ", "value": true}, "expect": [<node>, ...]}
```

Decode `node`, one entry of a `/lp export` `nodes` array, into typed nodes
with source `import` and compare with `expect` in order. With
`"error": "regex"` decoding must be refused as a regex node; with
`"error": "invalid"` it must fail for any other reason. An optional
`service_groups` lists the network's service groups (lowercase): a
`server=<name>` pair naming one of them becomes `group=<name>`, the reserved
context Rift fills with a player's service group.

The mixed export in `tests/fixtures/luckperms-export.json` exercises whole-file
imports in `tests/permissions_gyr.py`. It includes a regex grant, an invalid UUID
and an expired reward. Valid rules must survive all three skips in one
revision. A replacement containing only an unsupported regex still fails.

## `wire` protocol messages

The Rust and Java SDK tests use these cases for permission protocol codecs.
The `type` selects a message and `json` contains its wire representation.
Invalid cases must fail decoding. Run the SDK and Java checks described in
[backend verification](../../../docs/permissions-backends.md#verify-the-integrations).
