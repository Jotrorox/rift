# Server list and tab list

Use `server_list` for the Minecraft multiplayer menu. Use `tab_list` for
the player list that opens with Tab in a game. Both settings live in
`rift.lua` and accept [formatted text](text.md).

## Multiplayer menu

Rift answers locally by default, even when the backend is down. Customize
the local reply with `server_list`. Set `server_list = false` to ask the
routed backend instead. In that mode `status_cache = { ttl_ms = 1000 }`
reuses backend replies. In the two-address command, use `--backend-status`
for passthrough.

Maintenance always uses a local reply. If no backend can provide a valid
passthrough response, Rift replies with an unavailable message and zero
players. It still answers that client's latency ping. Neither the message
nor malformed backend replies enter the cache.

An unmatched hostname gets a separate reply with zero players, the
network's configured player limit and a message that no server matches
the address. It inherits no sample, icon or branding from a routed host.
The [status callback](#per-ping-overrides) can customize this reply.

```lua
rift.config.server_list = {
    motd = { mini = "<gold>Orchard<newline><gray>Survival and creative" },
    maintenance_motd = "World update in progress",
    version = { legacy = "&aOrchard" },
    max_players = 120,
    sample = { "Survival", { mini = "<green>Creative" } },
    hosts = {
        ["*.games.example"] = { motd = "Games" },
        ["build.games.example"] = { motd = "Build contest", max_players = 32 },
    },
}
```

All fields are optional. An empty table enables the local defaults.

| Field | Default | Effect |
| --- | --- | --- |
| `motd` | `Rift` | Main description, with an optional newline |
| `maintenance_motd` | `The network is under maintenance.` | Description while maintenance is on |
| `version` | `Rift` | Text next to the protocol number |
| `protocol` | The client's protocol | A number from -1 to 2147483647. Set -1 to show the version label in place of the usual count |
| `max_players` | `limits.max_players` | Displayed capacity. Admission still follows the configured limits |
| `sample` | Omitted | Up to 16 lines in the count tooltip, in order |
| `favicon` | Omitted | Path to a 64×64 PNG up to 16 KiB, relative to the config file, or a `data:image/png;base64,` URL |
| `hosts` | Empty | Up to 256 host-specific overrides |

For a matching hostname, each omitted field inherits from the main entry.
An empty `sample` list clears the inherited lines. Rift ignores case and a
trailing dot, checks exact hosts first and then takes the longest matching
`*.` suffix. A wildcard matches subdomains only. Hosts cannot contain their
own `hosts` table. These settings affect the displayed information and
leave backend selection to the routing rules.

Rift renders the MOTD for the pinging client's protocol. Version and sample
labels use legacy colors. The [message catalogue](text.md#messages) accepts
`status.motd`, `status.maintenance` and `status.version` for the default
entry, plus `status.unknown_host` and `status.unavailable` for the two
fallback messages.
Rift loads the image and checks the 32767-byte response budget when the
configuration is loaded. A refused reload leaves the current responses intact.

The online count includes connected players on this proxy and its cluster
peers. A public ping excludes players hidden through `rift.visible-to`.

### Per-ping overrides

Register a status callback when the reply depends on the individual ping.
Returning `nil` or an empty table leaves normal status handling in place.
Returning a nonempty table builds a local reply using the matching
`server_list` entry, the defaults above or the unmatched-host reply.
The changes apply only to this ping.

```lua
rift.on("status", function(p)
    if p.hostname == "event.example" and not p.maintenance then
        return {
            motd = { mini = "<gold>Build contest starts at 18:00" },
            sample = { "Teams of two", "Sign up in the lobby" },
            max_players = 64,
        }
    end
end)
```

The callback receives `listener`, `host`, `hostname`, `protocol`, `peer_ip`,
`backend`, `maintenance`, `online` and `max_players`. The two counts reflect
the public reply, including the displayed capacity of a matching entry.
For an unmatched host, `backend` is `nil` and `online` is zero. You can
also register the callback as `on_status` in the configuration table.

A reply may set `motd` (4096 bytes), `version` (512 bytes), `protocol`,
`online`, `max_players`, `sample` (32 lines of up to 512 bytes each) and
`favicon`. The hook accepts icons as PNG data URLs only. An explicit
`online` count replaces the visible count. Use `sample = {}` to clear
inherited tooltip lines. The complete response must fit in 32767 bytes.
A malformed override leaves the ordinary status reply available.

## Tab list

```lua
rift.config.tab_list = {
    header = { mini = "<gold>Welcome, {player}!" },
    footer = "{server} · {server_online} here · {online} on the network",
    players = "network",
    names = "all",
    format = "&7[{server}] &r{prefix}{name}{suffix}",
}
```

| Field | Default | Effect |
| --- | --- | --- |
| `header`, `footer` | Backend text | Set either to let Rift supply both. An omitted counterpart becomes blank |
| `players` | `"server"` | Choose `"server"`, `"network"` or `"group"` |
| `groups` | All service groups | Optional list of eligible group names when `players = "group"` |
| `names` | `"network"` | Apply formatted names to entries Rift adds. Use `"all"` to include entries the backend sends for known players |
| `format` | Prefix, name, suffix | A legacy-color pattern of up to 256 bytes containing `{name}` |

Header and footer each accept up to 4096 bytes. `{player}` and `{server}`
identify the viewer and current backend. `{online}` and `{server_online}`
count the players visible to the viewer across the network and on that
backend. Rift updates the display after joins, departures, transfers,
configuration changes and cluster roster updates. While Rift supplies the
header and footer, it suppresses replacements from backends.

### Network-wide players

With `players = "network"`, Rift adds players from other backends, including
cluster peers. The UUID prevents duplicates when the backend already lists
someone. Rift keeps the backend's game mode, latency and listed state for
entries the backend owns. For other entries, the session's peer supplies
the tab order, prefix, suffix, group and authenticated profile properties.
This preserves signatures for skins and capes. An offline login has no
authenticated properties. Visibility checks apply before Rift adds an
entry or counts it in a header.

With `players = "group"`, only other instances of the viewer's service group
contribute entries. A viewer on a static backend sees the backend's own list.
Use `groups = { "games", "creative" }` to restrict this behavior to named
groups. The network counts in the header and footer retain their usual scope.

### Name format

Patterns can contain `{name}`, `{server}`, `{prefix}`, `{suffix}` and
`{group}`. Rift resolves [permission metadata](permissions.md) against
the listed player's server. The `{group}` placeholder uses the primary
group's display name, falling back to its name. Colors use `&` or `§`.

From Minecraft 1.21.2, Rift includes the primary group's weight as the list
order alongside the formatted name. Higher weights sort first. Older clients
receive the formatted name and use their usual ordering. Without a format
or rank decoration, Rift leaves the player's ordinary name and order alone.

### Hidden players

The `rift.visible-to` metadata value names a permission the viewer needs
to see a player. It applies to counts and entries the proxy adds. On the
same server, the backend still controls which players it lists.

### Per-player changes

A script can override one player's header, footer or both. Unset fields
inherit from the configuration. The override follows the player between
servers until cleared or disconnected. Enable [player hooks](lua.md#hooks)
to register the following commands.

```lua
rift.command("score", function(p)
    return rift.players.tab_list(p.uuid, { header = "Scoreboard for {player}" })
end)
rift.command("resetscore", function(p)
    return rift.players.tab_list(p.uuid)
end)
```

The three-argument form `rift.players.tab_list(player, header, footer)`
sets both lines. Each connected player can have an independent override.
