# Write a Rift component in Rust

The [Rust SDK](../sdk/rust/README.md) provides the `Plugin` trait,
a registration builder and typed host calls for the Gyr component
runner. Rust's `wasm32-wasip2` target links a complete WebAssembly
component. Your plugin can keep state in struct fields between calls.

## Run the welcome plugin

Use Rust 1.88 or newer with Cargo and the `wasm32-wasip2` target.
Install `wasm-tools` on the build machine to validate the result.
The tested build used Rust 1.100.0 and `wasm-tools` 1.263.0.
From the repository root, run the following commands.

```sh
rustup target add wasm32-wasip2
make OUT=build build
make -C examples/plugins/rust
cp examples/plugins/rust/rift.lua build/sdk/rust/
build/rift check build/sdk/rust/rift.lua
build/rift --config build/sdk/rust/rift.lua
```

The [sample configuration](../examples/plugins/rust/rift.lua) expects a
backend on `127.0.0.1:25566`. Join the proxy on `127.0.0.1:25565`.
The [guest](../examples/plugins/rust/src/lib.rs) refuses the test name
`Blocked` during login. Choose a different name to try its commands.

| Player command | Result |
| --- | --- |
| `/welcome` or `/salute` | Read a gold greeting from the proxy [catalogue](text.md#messages) |
| `/welcome menu` | Open a five-slot mailbox. Click the paper in the middle to read its private payload |
| `/welcome language` | Show the client's reported locale and the language used for messages |
| `/welcome language de` | Remember German for this player, including after reconnect |
| `/welcome language en` | Use English, the fallback in this catalogue |
| `/welcome language auto` | Resume using the client locale |

The guest requests separate grants for player messages, menus, online
profiles, history lookup, history search and language changes. It also
uses `permissions.groups`, `text.to-mini` and `meta.version` for operator
queries. The example only changes the calling player's preference. With the
[operator service](plugins.md#operator-commands-and-http) enabled, callers
with the `execute` grant can inspect the guest and the remembered directory.

```sh
rift admin plugins run welcome
rift admin plugins run welcome player Alex
rift admin plugins run welcome search al
rift admin plugins run welcome groups Alex
rift admin plugins run welcome preview Alex
rift admin plugins run welcome version
```

The first command reports how many menus this instance has opened.
`player` looks up a remembered player by name or UUID and `search` lists
up to five recent matches by prefix. `groups` includes inherited
memberships. `preview` prints the greeting as Rift markup using the live
language, saved preference or default catalogue. `version` reports the
running Rift release. The guest checks `ctx.console` before exposing this
information. Restarting the instance resets its menu count. The proxy
owns the player records, so preferences survive component restarts.

## Create a guest

Create a crate with `cargo new --lib greeting`. In its `Cargo.toml`, set
the library type and add a local SDK dependency. Replace the sample path
with the path to your checkout.

```toml
[lib]
crate-type = ["cdylib"]

[dependencies]
rift-plugin = { path = "/path/to/rift/sdk/rust" }
```

Write the handler in `src/lib.rs`. This guest registers a command that
greets the player. Rift checks the permission before delivering the call.

```rust
use rift_plugin::{Action, CommandSpec, Context, Hook, Plugin, Registration, text};

#[derive(Default)]
struct Greeting;

impl Plugin for Greeting {
    fn init(&mut self, _: &str) -> Result<Registration, String> {
        Ok(Registration::new()
            .command(CommandSpec::new("greet").permission("greetings.use"))
            .hook(Hook::Command))
    }

    fn command(&mut self, ctx: Context) -> Action {
        Action::message(text::mini("<gold>Hello, <who>!").arg("who", ctx.name))
    }
}

rift_plugin::export!(Greeting);
```

Build inside the crate directory.

```sh
cargo build --release --target wasm32-wasip2
wasm-tools validate target/wasm32-wasip2/release/greeting.wasm
wasm-tools component wit target/wasm32-wasip2/release/greeting.wasm
```

Copy `greeting.wasm` next to your `rift.lua`. This guest builds its reply
locally, so its import allowlist can be empty. Enable [online mode](plugins.md#player-identity)
for its player command. Add these fields to the configuration and run
`rift check` before starting.

```lua
components = { greeting = { path = "greeting.wasm", allow = {} } },
permissions = { users = { Alex = { permissions = { ["greetings.use"] = true } } } },
```

## Lifecycle and host calls

Rift constructs a fresh `Default` instance and calls `init` with
`components.NAME.config_json`, or `{}` when omitted. For structured
configuration, add `serde` with the `derive` feature and use
`rift_plugin::config` on a type implementing `Deserialize`. Returning
`Err` from `init` rejects the component. Each hook receives `&mut self`.
The SDK drops the instance after `shutdown`.

With `hot_reload = true`, a change to `config_json` alone calls
`Plugin::reload(&mut self, config: &str) -> Result<(), String>` on the
running instance with the full new JSON. Returning `Err` rejects the edit,
as does the default implementation. Validate settings before changing
state. The [welcome guest](../examples/plugins/rust/src/lib.rs) uses
`self.settings = rift_plugin::config(config)?` in `reload` and calls it
from `init`. Try changing `blocked_name` in the sample configuration and
reloading `rift.lua`. The login rule changes and the menu count stays
intact. Rebuild and deploy the Wasm file after adding the handler.
A hot reload updates the primary. Each running background instance keeps
the settings it received at `work_init`. New instances read the updated
settings after the reload commits.

Register only the hooks you need with `hook` or `hooks`. An empty list
enables ordinary hooks. Chat, kick, HTTP and generic events require explicit
registration. Menu clicks, dialog responses and job completions return
directly to their owner.

| Task | SDK entry points |
| --- | --- |
| Route or admit a player | `route`, `login`, `initial_server`, `before_transfer`, `kick` |
| Filter chat or complete commands | `chat`, `CommandSpec::suggest`, `suggest` |
| Send text or open a screen | `players::message`, `players::show_menu`, `players::show_dialog` |
| Read or set a player's language | `players::get`, `players::lookup`, `players::set_language` |
| Read authenticated profile properties | `players::get` or `players::list`, then `PlayerInfo.properties` |
| Render localized text | `text::render`, `text::plain`, `text::to_legacy`, `text::to_mini` |
| Identify the component, Rift release and WIT version | `meta::name`, `meta::version`, `meta::api` |
| Save private state | `store::set_json`, `store::get_json`, `store::increment` |
| Register a subscription or timer during initialization | `bus::subscribe`, `timers::after`, `timers::every` |
| Forward Rust log macros to the host | Call `rift_plugin::log::install()` in `init` and grant `log.log` |
| Run a background job | `background::run`, `work_init`, `work`, `job_done` |
| Defer a player decision | `background::defer`, `background::resolve` |
| Serve an operator endpoint | Register `Hook::Http`, implement `http` and set `components.NAME.http = true` |

The [named API and web extensions](plugins.md#operator-commands-and-http)
call the same `http` method. Only web extension calls include an `operator`
field in `context_json`. Return `None` for unrecognized paths so another
plugin can handle `/ext`.

For dynamic completion, use `SuggestKind::Dynamic`, register `Hook::Suggest`
and return up to 1,024 entries from `suggest`. Use 1 to 256 UTF-8 bytes
per entry, without control characters. Add an optional tooltip with
`Suggestion::new("menu").tooltip("Open your mailbox")`.
Use up to 256 bytes of literal text or 32 KiB of JSON per tooltip.
Rift sends the first 100 distinct prefix matches.

See [component lifecycle and services](plugins.md#component-lifecycle-and-services)
for grants and limits. Host calls return a `Result` when the WIT operation
can fail. Test the returned boolean for actions that require an online
player or an available screen. File access requires explicit
[preopen grants](plugins.md#filesystem-environment-and-network).
Use the private store for small durable values. Enable
[background jobs](plugins.md#background-jobs) for work that can finish
after the current callback returns.

## Permission, bus and server grants

Use `permissions::has`, `permissions::meta` and `permissions::groups` with
a player UUID. `permissions::list_groups()` returns all definitions as JSON.
[Permission edits](permissions.md) require the grant for that operation.

| Rust call | Explicit grant |
| --- | --- |
| `permissions::set(uuid, "chat.read", Some(true))` | `permissions.set` |
| `permissions::add_group(uuid, "guide", Some(expiry))` | `permissions.add-group` |
| `permissions::remove_group(uuid, "guide")` | `permissions.remove-group` |
| `permissions::set_meta(uuid, "color", Some("blue"), None, None)` | `permissions.set-meta` |

Use `None` for a permanent entry, or provide absolute Unix seconds.
Passing `None` as the value removes a direct node or metadata entry.
The fourth argument of `set_meta` accepts a JSON context object as
`Option<&str>`. Omitting it selects global metadata.

Grant `bus.request` to call `bus::request("game.echo", payload, 100)` on
the primary or a worker. Choose a separate responder and a positive timeout
in milliseconds. `bus::stream_publish(subject, payload)` requires
`bus.stream-publish` and returns the sequence number when exactly one
[stream](messaging.md) matches. Both calls share the remaining hook budget.
Rift accepts 1 through 60000 ms and reserves at least 100 ms to finish
guest work. A call may time out earlier or fail immediately when little
time remains.

Use `servers::control("servers", "{}")` with `servers.control` for a JSON
inventory. `"groups"` and `"templates"` accept the same empty object.
`servers::control("nodes", "{}")` uses the same plugin grant. A console
or HTTP operator also needs the `servers` permission to list nodes.
Call `servers::create` with a group, `servers::start`, `servers::stop` and
`servers::remove` with an instance name, and `servers::download` with
a template. Each returns the operator receipt and requires the matching
grant, such as `servers.start`. Calling `servers::control` for an action
requires the action's grants as well. Limit the JSON object to 8 KiB
and make the call from an active primary callback. See the
[operation list](plugins.md#server-controls) for status, nodes, drain
and the other control grants.

## Defer a player decision

The primary can defer a login, initial server choice, transfer check,
command, chat or kick. To let a worker compute the answer, enable
`background = true` and grant `background.run`, `background.defer` and
`background.resolve`. Store a `HashMap<u64, u64>` on your plugin.

1. In the hook, call `background::run(payload)`. On submission failure,
   return a normal decision immediately.
2. Call `background::defer()`. Store the returned ticket under the job
   handle and return `Action::Continue`. After a successful deferral the
   host ignores the hook's return value.
3. Implement `work` in the worker. In the primary's `job_done`, remove
   the ticket by handle and call `background::resolve(ticket, action)`
   for either success or failure. Ignore completions without a ticket.

Resolve within one second of admission, including queue time. An expired,
unknown or answered ticket returns `Ok(false)`. A job does not extend
this deadline.

## Verify the example

The [integration test](../tests/sdk_rust.py) runs the compiled guest on
the paired executables. It checks acknowledgments on a live Minecraft
connection, operator commands, permission to import each history function,
localization across reconnects, inherited groups, markup previews,
the running version and menu state across settings reloads and restarts.

```sh
make -C sdk/rust test docs
make -C examples/plugins/rust
python3 tests/sdk_rust.py --binary build/rift --guest build/sdk/rust/welcome.wasm
```
