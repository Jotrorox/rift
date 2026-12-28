# Inventory menus

Rift can show a chest, hopper, dispenser or anvil on Minecraft 1.12 and
newer. Menu buttons are display items. Clicking a button reports an event
to the proxy, and the player's actual inventory stays on the backend.
No backend plugin is required.

## A server selector

Enable [player hooks](lua.md#hooks) and define `survival` and `creative`
backends in `rift.lua`. A player can open the selector with `/choose`.

```lua
rift.command("choose", function(p)
    local shown = rift.players.menu(p.uuid, {
        id = "servers",
        title = { mini = "<dark_gray>Choose a server" },
        layout = {
            "#########",
            "# S   C #",
            "####X####",
        },
        keys = {
            ["#"] = { item = "gray_stained_glass_pane", name = " " },
            S = { item = "grass_block", name = { mini = "<green>Survival" },
                  id = "join", payload = { server = "survival" }, close = true },
            C = { item = "bricks", name = { mini = "<gold>Creative" },
                  id = "join", payload = { server = "creative" }, close = true },
            X = { item = "barrier", name = "Close", close = true },
        },
    })
    if not shown then return "Use /server to choose a server." end
    return true
end)

rift.on("menu", function(p)
    if p.menu == "servers" and p.kind == "click" and p.action == "join" then
        rift.players.transfer(p.uuid, p.payload.server)
    end
end)
```

## Functions

| Lua call | Effect |
| --- | --- |
| `rift.players.menu(player, definition)` | Open a menu, replacing any Rift menu or [dialog](dialogs.md) |
| `rift.players.update_menu(player, id, patch)` | Change a menu that still has the given ID |
| `rift.players.close_menu(player, id)` | Close that menu. Omit the ID to close any Rift menu |
| `rift.on("menu", handler)` | Observe clicks, typing and closing |

Use a connected player's name or UUID. The three player functions return a
boolean. A missing player, unsupported client, invalid definition, mismatched
ID or allocation failure returns false. Definitions and patches
accept Lua tables or JSON strings. A definition, patch and the merged
result must each fit in 256 KiB of JSON. A rejected request leaves any existing
menu intact. The same calls are available directly under `rift`.

## Definition

Set `id` to 1–64 lowercase letters, digits or characters from `_.-/`.
`title` accepts [text](text.md) and defaults to blank. The default type is
`chest`. Set `rows` to a number from 1 to 6 for a chest, or let the number
of layout lines choose the height. A chest with no height or layout has
three rows.

| `type` | Layout | Numbered slots |
| --- | --- | --- |
| `chest` | 1–6 lines of 9 characters | 0 through rows × 9 − 1 |
| `hopper` | 1 line of 5 | 0–4 |
| `dispenser` | 3 lines of 3 | 0–8 |
| `anvil` | 1 line of 3 | 0 left, 1 right, 2 result |

`layout` contains strings. A space leaves the cell empty. Each other
character looks up a button in `keys`. Slot numbers start at zero and run
left to right, then top to bottom. To position buttons by number, add
`slots = { { slot = 2, item = "stone" }, { slots = {0, 4}, item = "paper" } }`.
These placements override the layout. Use `{ slot = 2, empty = true }` to
clear a cell. The 36 player inventory slots below the menu are never part
of the layout.

`state` is an optional JSON-compatible value of up to 16 KiB returned with
each event. Button `payload` values have a 4 KiB limit each. The combined
private storage for a screen, including names, is 256 KiB. Rift keeps this
data on the proxy. The client never supplies the destination in the server
selector example.

## Buttons

| Field | Default | Meaning |
| --- | --- | --- |
| `item` | Required | Minecraft item name, optionally prefixed by `minecraft:`. Rift uses the inventory translator's substitute for items absent on older clients |
| `count` | 1 | From 1 to 99. Clients before 1.20.5 get at most 64 |
| `name`, `lore` | Original name and no lines | Formatted text and up to 32 lines of formatted text |
| `glint` | Item default | Add a glint or, from 1.20.5, suppress it with `false` |
| `details`, `tooltip` | `false`, `true` | Show additional item properties or hide the tooltip, subject to client support |
| `color` | Item default | RGB color such as `"#d14a3d"` for dyed items |
| `model` | Omitted | Number for custom model data from 1.14. A table with `floats`, `flags`, `strings` and `colors` supports up to 64 values per list from 1.21.4 |
| `item_model` | Omitted | Resource identifier for 1.21.2 or newer |
| `head` | Omitted | For `player_head`, supply `{player = "Alex"}` for an online player or `{texture = "...", signature = "..."}`. The signature is optional |
| `id` | Omitted | Action name, with the same character rules as a menu ID. A button without an ID sends no click event |
| `payload` | Omitted | Private JSON-compatible click data for a button with an ID |
| `clicks` | Four mouse clicks | A list of click names or `"all"` |
| `close` | `false` | Close on an accepted click. A close-only button needs no ID |

The default click names are `left`, `right`, `shift_left` and `shift_right`.
Other supported names are `number_key`, `offhand`, `middle`, `drop` and
`drop_all`. Drags, double-click collection and clicks outside the upper
slots do not fire button actions.

## Events

The handler receives a table containing `name`, `uuid`, `protocol`,
`listener`, `server`, `peer_ip`, `menu`, `kind` and optional `state`.
Anvils also supply `text`. The handler is an observer and returns no value.

A menu can target a player connected to another peer. The session owner
checks the window, state and click before sending the event to the Lua
interpreter or plugin that opened it. Only that owner can patch the menu.
Reloading it or losing the peer connection retires the screen. A
`head.player` button can use a signed skin from any connected peer.

| `kind` | Additional fields |
| --- | --- |
| `click` | `action`, `slot`, `click`, optional `payload`, and `key` from 1 to 9 for `number_key` |
| `text` | The current anvil input, when `typing` is enabled |
| `close` | `reason` is `player`, `button`, `plugin`, `replaced`, `backend`, `switch` or `quit` |

## Changing an open menu

A patch can replace `title`, `state`, `text` or `typing`, update individual
layout `keys` and add or replace numbered `slots`. The current menu ID and
shape stay fixed. For example, a handler can change one button and keep
the rest of the screen.

```lua
local function mark_ready(player)
    return rift.players.update_menu(player, "servers", {
        slots = { { slot = 13, item = "emerald", name = "Ready" } },
        state = { ready = true },
    })
end
```

Calling `menu` again from the same owner with the same ID, type and size
also updates the open window. Rift sends changed slots and keeps the
window ID, even when a title change requires resending the full contents.
These updates send no close event.

Minecraft 1.17.1 and later include a state ID in each click. A click
already in flight still works after a label, lore or icon changes. Rift
rejects an older click if the button's action, payload, allowed clicks,
close behavior or shared menu state changed. The window ID rotates before
the state counter wraps. Older clients send no state ID.

## Anvil prompts

When `type = "anvil"`, `text` sets the initial field and `typing = true`
reports edits. The default input and result use paper. The result sends
`action = "submit"` unless a custom button replaces it. The field holds up
to 35 UTF-16 units before 1.17 and 50 thereafter. Validate player text in
the handler before using it.

```lua
rift.command("nick", function(p)
    return rift.menu(p.uuid, { id = "nickname", type = "anvil", title = "Nickname" })
end)
rift.on("menu", function(p)
    if p.menu == "nickname" and p.kind == "click" and p.action == "submit" then
        rift.close_menu(p.uuid, p.menu)
        rift.players.message(p.uuid, rift.mini("<green>You chose <nick>", { nick = p.text }))
    end
end)
```

See [menu internals](menus-internals.md) for wire formats, inventory
refreshes, resource limits and test coverage.
