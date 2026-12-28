# Dialogs

A Minecraft 1.21.6 or newer client can display an inline dialog sent by
the proxy. Older clients can use [inventory menus](menus.md).

## Show a dialog

Enable [player hooks](lua.md#hooks) in `rift.lua`, then register the
`/survey` command and its response handler before the main `return`.

```lua
rift.command("survey", function(p)
    local ok = rift.players.dialog(p.uuid, {
        type = "notice",
        title = { mini = "<gold>World survey" },
        body = "How often do you play?",
        inputs = {
            { type = "single_option", key = "frequency", label = "Frequency",
              options = { "Weekly", "Daily", "Sometimes" } },
            { type = "boolean", key = "events", label = "Show events", initial = true },
        },
        action = {
            label = "Submit",
            action = { type = "dynamic/custom", id = "survey", additions = { round = 1 } },
        },
    })
    if not ok then return "This survey requires Minecraft 1.21.6 or newer." end
    return true
end)

rift.on("dialog", function(p)
    if p.action ~= "survey" then return end
    local answer = p.values.frequency
    if answer == "Weekly" or answer == "Daily" or answer == "Sometimes" then
        rift.players.message(p.uuid, "Thanks for answering round " .. p.payload.round)
    end
end)
```

`rift.players.dialog(player, definition)` takes a connected player's name
or UUID and a Lua table or JSON string. It returns true when queued.
Invalid definitions, older clients and unavailable players return false.
`rift.players.clear_dialog(player)` closes a Rift dialog. The corresponding
short calls are `rift.dialog` and `rift.clear_dialog`.

## Which clicks come back

An action of type `custom` or `dynamic/custom` with an unqualified ID
such as `survey` delivers a `dialog` event. Rift stores its ID and optional
`payload` or `additions` on the proxy. The client sees a short identifier
for the current dialog and button. A namespaced ID such as
`minigames:vote` goes through to the backend. The `rift:` namespace is
reserved.

When the player connects through another peer, that peer checks the
active dialog, button and input values. The event goes back to the Lua
interpreter or plugin that showed the dialog. Reloading it retires the
dialog and prevents the replacement from receiving old clicks.

| Event field | Meaning |
| --- | --- |
| `name`, `uuid`, `server`, `listener`, `protocol`, `peer_ip` | The player and connection that submitted the dialog |
| `action` | The original short action ID |
| `payload` | Optional stored `payload` for `custom` or `additions` for `dynamic/custom` |
| `values` | Input values by key for `dynamic/custom`, otherwise an empty table |

Treat values as client input. Only declared keys of the expected type
are included. A modified client can omit a value or choose a value outside
the displayed range. Check such constraints in the handler. For nested
dialogs each button sees only the fields of its own dialog. The handler is
an observer and returns no value.

## Definition

Each dialog requires `type` and a [text](text.md) `title`. Optional common
fields are `body`, `inputs`, `external_title`, `can_close_with_escape`,
`pause` and `after_action`. Types may include the `minecraft:` prefix.

| Type | Additional fields |
| --- | --- |
| `notice` | Optional `action` button |
| `confirmation` | Required `yes` and `no` buttons |
| `multi_action` | Nonempty `actions` button list, optional `columns` and `exit_action` |
| `server_links` | Optional `columns`, `button_width` and `exit_action` |
| `dialog_list` | Nonempty `dialogs` list of inline definitions, optional `columns`, `button_width` and `exit_action` |

A body can be text, a list of messages or a plain message object such as
`{type = "plain_message", contents = "Hello", width = 240}`. Use widths
between 1 and 1024. Item bodies and dialog registry references are
unsupported. Lists contain up to 64 entries. Inline dialogs can nest four
levels below the root.

### Buttons

Each button has a text `label` and optional `tooltip`, `width` and `action`.
The action specifies a type and fields.

| Action type | Fields |
| --- | --- |
| `custom` | `id` and optional `payload` |
| `dynamic/custom` | `id` and optional object `additions` |
| `open_url` | An HTTP or HTTPS `url` |
| `run_command`, `suggest_command` | `command` |
| `dynamic/run_command` | `template` with declared input variables such as `$(name)` |
| `change_page` | Positive `page` number |
| `copy_to_clipboard` | `value` |
| `show_dialog` | Inline `dialog` |

A screen can hold up to 64 proxy actions. Each dialog, including a nested
one, can define up to 32 inputs. Each proxy action can keep up to 8 KiB of
payload, within the 256 KiB private screen storage budget.

### Inputs

Each input needs a text `label`, a `type` and a unique `key` of 1–64 ASCII
letters, digits or underscores.

| Type | Event value | Options |
| --- | --- | --- |
| `text` | String | `initial`, `width`, `label_visible`, `max_length` (default 32) and `multiline = {max_lines = 3, height = 60}` |
| `boolean` | Boolean | `initial`, `on_true`, `on_false` |
| `single_option` | String | Nonempty `options`, plus `width` and `label_visible`. Use strings or tables with `id`, `display` and `initial`. Only one option can be initial |
| `number_range` | Number | Required `start` and `end`, optional `initial`, positive `step`, `width` and `label_format`. In Lua write `["end"] = 10` |

## Lifetime

A new Rift menu or dialog replaces the previous one. Backend screens,
server switches and disconnects also end the current dialog. Clicks from
an older dialog are ignored. A backend-owned dialog stays untouched by
`clear_dialog`.

The default `after_action = "close"` ends the dialog after a response.
Use `"wait_for_response"` to keep the client waiting for the next screen or
`clear_dialog`. With `pause = false`, `"none"` keeps the dialog open for
more clicks.
