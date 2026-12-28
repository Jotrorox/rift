# Text and player displays

Pass a string to send plain text. Use markup for styling, a message key
for localization or a vanilla component table for explicit component
fields. A command that returns styled text wraps the result in `message`.
To try these commands, enable [player hooks](lua.md#hooks) in `rift.lua`.

```lua
rift.command("hello", function(p)
    return { message = rift.mini("<gold>Hello, <who>!", { who = p.name }) }
end)

rift.command("tip", function(p)
    rift.players.message(p.uuid, { text = "Try /hello", color = "aqua", bold = true })
    return true
end)
```

The same values work in [server and tab lists](server-list.md),
[inventory menus](menus.md), [dialogs](dialogs.md), titles and boss bars.

| Value | Meaning |
| --- | --- |
| `"Welcome"` | Plain text |
| `{ plain = "mini:<red>" }` | Literal text, including reserved prefixes |
| `{ mini = "<gold>Welcome" }` | Markup, with optional `args` |
| `{ legacy = "&6Welcome" }` | Legacy codes |
| `{ message = "welcome", args = { who = "Alex" } }` | Localized message |
| `{ text = "Welcome", color = "gold" }` | Vanilla text component |
| `{ translate = "menu.quit" }` | A translation key supplied by the client |

`rift.mini`, `rift.legacy`, `rift.localize` and `rift.plain` construct
values for later delivery. Their equivalents in `rift.text` are `mini`,
`legacy`, `message` and `literal`. Treat the results as prepared text.
The string prefixes `mini:`, `legacy:`, `message:`, `json:` and `plain:`
are reserved. Wrap arbitrary strings in `rift.plain(value)` to display
such a prefix literally.

## Markup

Use lowercase tags. An opening tag applies until a matching close tag,
`<reset>` or the end of the string. Tags can nest to 32 levels. In Lua
strings, `"\\<"` prints a literal angle bracket.

| Example | Effect |
| --- | --- |
| `<gold>`, `<#52c3b9>`, `<color:red>` | Named Minecraft colors or RGB |
| `<bold>`, `<italic>`, `<underlined>`, `<strikethrough>`, `<obfuscated>` | Decorations. Use `<!italic>` or `<italic:false>` to disable one |
| `<newline>`, `<br>` | Line break |
| `<gradient:red:gold:yellow>Sunrise</gradient>` | Blend 2–8 colors across the characters |
| `<rainbow>Play</rainbow>` | Cycle through the spectrum |
| `<transition:red:blue:0.5>` | Pick a color along a gradient |
| `<click:run_command:'/hub'>Hub</click>` | Run a command when clicked |
| `<hover:show_text:'Return to spawn'>Hub</hover>` | Show a plain tooltip |
| `<insert:'Example'>`, `<font:minecraft:default>` | Shift-click insertion and resource-pack fonts |
| `<shadow:black:0.5>`, `<!shadow>` | Set a shadow color and opacity or disable the shadow |
| `<lang:menu.quit>`, `<lang_or:menu.quit:'Quit'>` | Translate a client key, optionally with fallback text |
| `<key:key.jump>` | Show the current key binding |
| `<head:Alex>`, `<sprite:item/diamond>` | Insert a player head or an item sprite |

Click actions also include `suggest_command`, `copy_to_clipboard` and
`open_url`. URLs must begin with `https://` or `http://`, and run commands
must begin with `/`. The client decides whether to ask for confirmation.
The renderer uses the client's JSON or network NBT format for delivery.

### How each client sees it

Rift adapts vanilla component tables as well as markup. For example, a
`click_event` with `action = "run_command"` and `command = "/hub"` becomes
`clickEvent` with `value = "/hub"` on clients before Minecraft 1.21.5.
You can supply either spelling. If both are present the client's own
spelling takes precedence.

- Before 1.12 a key binding shows its key name.
- Before 1.15 the proxy omits clipboard clicks.
- Before 1.16 Rift maps RGB colors to the nearest named color and drops
  custom fonts. Item and entity hovers on these clients require an explicit
  legacy `value` string in SNBT format. Text hovers work on all versions.
- Before 1.21.4 the client gets no `shadow_color`.
- From 1.21.5 the proxy uses typed click and hover fields.
- Object components such as sprites and player heads need 1.21.9 or later.
  Older clients receive empty text there and still see the surrounding text.

Rift applies these conversions inside `extra`, `with`, `separator` and
tooltip text. Item contents and custom payloads retain their original
fields. Use item metadata and payloads supported by the target client.

## Legacy codes

`&` and `§` introduce color codes `0` through `f`, decorations `k` through
`o` and reset `r`. A new color clears decorations. RGB works as
`&#52c3b9`. Status labels and older item text use the nearest legacy color.

## Messages

Catalogues store markup strings. Keep player-supplied values in `args`.
An argument such as `"<red>Alex"` is inserted literally and cannot add
markup to the template. Supply up to 32 arguments as strings, numbers,
components or styles. A component retains its formatting. A style changes
the text between the matching tags. Nested `mini` and `message` objects
use the recipient's language.

```lua
local badge = rift.mini("<team>[<tag>]</team> <who>", {
    team = { style = "<green><bold>" },
    tag = "Builders",
    who = { text = "Alex", color = "gold" },
})
```

```lua
rift.config.text = {
    default_language = "en",
    theme = { styles = { greeting = "<gold><bold>" } },
    messages = {
        welcome = "<greeting>Welcome, <who>!",
        ["queue.no_access"] = "<red>You cannot join this server.",
    },
    languages = {
        de = { welcome = "<greeting>Willkommen, <who>!" },
        fr = { welcome = "<greeting>Bienvenue, <who> !" },
    },
}

rift.command("welcome", function(p)
    return { message = rift.localize("welcome", { who = p.name }) }
end)
```

Rift chooses each recipient's locale at delivery. Lookup tries the normalized
locale, the language alone, `default_language` and then `messages`. For
example, `de-DE` tries `de_de` and then `de`. A server-list ping or early
login has no client settings and uses the configured default. A built-in
message without a matching translation uses Rift's original wording.

Common keys include `login.full`, `login.duplicate`, `login.maintenance`,
`login.version`, `server.unavailable`, `switch.starting`, `queue.help`,
`queue.no_access`, `server.list`, `command.no_permission`,
`queue.left`, `queue.absent`, `command.failed`, `status.motd`,
`status.maintenance`, `status.version`, `status.unknown_host` and
`status.unavailable`.

The default catalog and each of up to 64 languages can hold 1024 entries
apiece. A message can contain up to 8192 UTF-8 bytes. Define up to 256
named styles containing colors and decorations.
Built-in names include `heading`, `good`, `bad`, `muted`, `accent`,
`info` and `plain`.

### Plugin catalogs

An enabled script or persistent plugin can ship a `messages.toml` file
in its folder. For example, save this file in `plugins/party/messages.toml`.

```toml
[messages]
welcome = "Welcome to the party!"
invited = { text = "<team><who></team> invited you.", args = ["who"], styles = ["team"] }

[languages.de]
welcome = "Willkommen in der Gruppe!"
invited = "<team><who></team> hat dich eingeladen."
```

In the persistent plugin, `rift.text.message("welcome")` chooses the
plugin's own key first. Use `party:welcome` from any other caller,
including `rift.lua` and script plugins. The `rift:` namespace selects
Rift's built-in messages, for example `rift:queue.full`. To override a
translation set `["party:welcome"]` in the matching `text.languages`
table. At each step of the language lookup the operator's template has
priority over the plugin's. An override in `text.messages` replaces
the default without masking a more specific translation.

Each plugin catalog accepts 256 default messages and up to 64 languages.
Keys contain 1–64 lowercase letters, digits, underscores, hyphens or dots.
Declare up to 16 arguments and styles together. Supply every declared
value when calling the message. Translations refer to keys in `[messages]`
and use the same declarations. Each template holds up to 4096 UTF-8 bytes
and the complete file up to 256 KiB. A configuration reload picks up the
file without restarting the plugin. If a candidate catalog is invalid,
Rift keeps the active translations.

## Converting text

- `rift.text.render(value, language)` resolves the text to a component table.
- `rift.text.plain(value, language)` extracts the visible literal text.
- `rift.text.to_legacy(value, language)` produces a string with `§` codes.
- `rift.text.to_mini(value, language)` returns a Mini markup string, also
  available to components through `text.to-mini`.

The optional language selects a catalogue. These functions use the current
active configuration. Vanilla `translate` components require client language
files, so plain conversion uses their `fallback` or key.

### Exporting Mini markup

The exported string contains balanced tags and has no `mini:` prefix. Pass it
to `rift.mini` to display it again. Rift escapes literal `<` characters
and backslashes so player input cannot introduce new tags.

```lua
local t = rift.text
local markup = t.to_mini({ text = "<guest>", color = "gold" })
assert(markup == "<gold>\\<guest></gold>")
assert(t.plain(rift.mini(markup)) == "<guest>")
```

Conversion resolves messages and theme styles first. Gradients become
individual colors. The result preserves inherited colors, enabled and
disabled decorations, fonts, insertion strings, supported click actions
and plain text tooltips. Quoted tag arguments escape backslashes and their
delimiting quote.

Client translation keys use the fallback or key, key bindings and selectors
use their names, and scores use an explicit value when present. Tooltip
styles, item and entity hovers, unsupported click actions, shadows and
client-only objects have no Mini representation. Keep the component table
when those fields matter. Conversion rejects malformed markup, invalid
language tags, generated tags longer than 4096 bytes inside the brackets
and output exceeding 32767 UTF-8 bytes.

## Titles, action bars and boss bars

```lua
rift.command("round", function(p)
    rift.players.action_bar(p.uuid, { mini = "<green>Ready" })
    rift.players.title(p.uuid, {
        title = "Round one", subtitle = "Find the flag",
        fade_in_ms = 500, stay_ms = 3500, fade_out_ms = 1000,
    })
    rift.players.boss_bar(p.uuid, "round", {
        text = "Time left", progress = 0.75, color = "blue", style = "notched_10",
    })
    return true
end)

rift.command("endround", function(p)
    rift.players.boss_bar(p.uuid, "round")
    return true
end)
```

`title` also accepts a single text value. Missing subtitle text clears
the previous subtitle. Times default to the values above and range from
0 to 60000 ms, rounded down to game ticks of 50 ms.

Boss bars need Minecraft 1.9 or later. Each player can have up to eight named
bars. Reuse a name to change the bar, or omit its options to remove it. Only
changed properties are sent. `text` is required. `progress` ranges from 0 to
1 and defaults to 1. `color` accepts `pink`, `blue`, `red`, `green`, `yellow`,
`purple` and `white`. `style` accepts `progress`, `notched_6`, `notched_10`,
`notched_12` and `notched_20`. Optional flags are `darken_screen`,
`play_music` and `create_fog`. Rift keeps the bars through server changes.
