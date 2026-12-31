# Write a Rift component in Go

The [Go SDK](../sdk/go/README.md) provides handlers, host calls and
builders for [player text](text.md) and [menus](menus.md). A compiled
component runs in the Gyr companion process. Go and TinyGo are only
needed on the build machine.

## Run the example

Use TinyGo 0.42.0 with a compatible Go installation. The tested combination
uses Go 1.25.6, `wasm-tools` 1.263.0 and `wasm-opt` 134. Put the tools on
`PATH` and check `tinygo version` to see which Go installation it selected.
The [example module](../examples/plugins/go/go.mod) resolves the SDK from
this checkout. The first build fetches the Go module dependencies.

From the Rift repository root, build Rift and the guest.

```sh
make OUT=build build
make -C examples/plugins/go
cp examples/plugins/go/rift.lua build/sdk/go/
build/rift check build/sdk/go/rift.lua
build/rift --config build/sdk/go/rift.lua
```

The [example configuration](../examples/plugins/go/rift.lua) expects a
backend on `127.0.0.1:25566`. Join the proxy on `127.0.0.1:25565` and
run `/hello`, then `/hi`. Alex sees `Welcome, Alex! #1` and
`Welcome, Alex! #2`. Each player has a separate counter. Rift persists
the counters in `.rift-hello.store` beside the configuration.
Run `/hello banner` to see the greeting between two rows of equals signs.
The [background worker](#defer-a-player-decision) renders this version
without changing the counter.

The [guest](../examples/plugins/go/main.go) reads `greeting` from
`components.hello.config_json`. Omitting the setting gives `Hello`.
The allowlist grants `store.increment` for player greetings, `meta.name`
for the console reply and three background imports for banners. With the
[operator service](plugins.md#operator-commands-and-http) enabled, an
operator with the `execute` grant can run `rift admin plugins run hi`.
This prints `Welcome from hello` and leaves player counters unchanged.

## Write a handler

Create a Go module for your plugin. Set `RIFT` to the absolute path of a
Rift source checkout and run these commands inside your new directory.

```sh
go mod init example.com/my-plugin
go mod edit -replace "github.com/Jotrorox/rift/sdk/go=$RIFT/sdk/go"
```

In `main.go`, register handlers from the package initializer. Each
instance gets its own Go state. This example registers a player command
with a permission check and a formatted reply.

```go
package main

import "github.com/Jotrorox/rift/sdk/go/rift"

func init() {
    rift.OnInit(func(string) (rift.Registration, error) {
        return rift.Registration{
            Commands: []rift.CommandSpec{{Name: "welcome", Permission: "welcome.use"}},
        }, nil
    })
    rift.OnCommand(func(ctx rift.Context) rift.Decision {
        greeting := rift.Mini("<gold>Hello, <who>!").Arg("who", ctx.Name)
        return rift.Message(greeting.Text())
    })
}

func main() {}
```

Build the `plugin` world from the [WIT contract](../wit/rift-plugin.wit).

```sh
go mod tidy
tinygo build -target=wasip2 -scheduler=none -no-debug \
    --wit-package "$RIFT/wit" --wit-world plugin -o welcome.wasm .
wasm-tools validate welcome.wasm
wasm-tools component wit welcome.wasm
```

The component must export `rift:plugin/handler@0.3.0`. Copy the file
beside your `rift.lua` and add it to the returned configuration table.
This example constructs its reply locally and requires no Rift imports.
Enable [online mode](plugins.md#player-identity) for its player command.

```lua
components = { welcome = { path = "welcome.wasm", allow = {} } },
permissions = { users = { Alex = { permissions = { ["welcome.use"] = true } } } },
```

Run `rift check` with that configuration before starting the proxy. The
check links and initializes the component and verifies its registration.
An error returned by `OnInit` fails validation. Use `ConfigString` for a
single string setting and `DecodeConfig` for structured JSON.

## Reload settings in place

Set `hot_reload = true` to update the primary. Background workers keep the
settings received in `OnWorkInit` until they restart.
Register a `func(configJSON string) error` with `rift.OnReload`. When only
`config_json` changes, Rift calls this handler on the running instance
with the full new JSON. Share a settings function between `OnInit` and
`OnReload` as in the [policy guest](../examples/plugins/go/policy/main.go).
Validate the new values before assigning them. Keep one-time work such as
subscribing to the bus in `OnInit`. An error rejects the edit. The SDK
returns `rift.ErrNoReload` when no handler is installed. Rebuild and deploy
the Wasm file after adding the handler.

To try this with the greeting example, replace `background = true` with
`hot_reload = true` before starting Rift. Edit `greeting` and reload
`rift.lua`. The next `/hello` uses the new greeting. Removing the key
restores `Hello`. The banner command needs the background worker.

## Choose hooks and host services

Leave `Registration.Hooks` nil to register all installed handlers. Set it
to a list of hook constants for explicit selection. An empty non-nil list
invokes the host's default set, which excludes chat, kicks, HTTP and
generic events. The SDK supplies defaults for all required exports.

| Goal | SDK entry points |
| --- | --- |
| Route players and check admission | `OnRoute`, `OnLogin`, `OnInitialServer`, `OnBeforeTransfer`, `OnKick` |
| Observe a session | `OnJoin`, `OnAfterTransfer`, `OnDisconnect`, `OnEvent` |
| Read joined players and authenticated profile properties | `Player`, `Players`, `PlayerInfo.Properties` |
| Query and update player history | `Lookup`, `Search`, `SetLanguage` |
| Answer a status ping or a command | `OnStatus`, `OnCommand`, `OnSuggest` |
| Filter messages or unhandled commands | `OnChat` |
| Build player text | `Plain`, `Mini`, `Legacy`, `Msg`, `Component` |
| Convert localized text | `RenderText`, `PlainText`, `ToLegacy`, `ToMini` |
| Read host metadata | `Name`, `Version` for the Rift release, `API` for the WIT version, `Clock`, `Time` |
| Display interactive screens | `ShowMenu`, `UpdateMenu`, `OnMenu`, `ShowDialog`, `OnDialog` |
| Send and receive bus messages | `Subscribe` from `OnInit`, then `OnMessage`, `Publish`, `Reply` |
| Request a reply or append a retained record | `Request`, `StreamPublish` |
| Schedule a callback | `After`, `Every`, `OnTimer`, `CancelTimer` |
| Run a background job | `Run`, `OnWorkInit`, `OnWork`, `OnJobDone` |
| Answer a player decision later | `Defer`, `Resolve` |
| Serve an operator endpoint | `OnHTTP` with `components.NAME.http = true` |

`OnHTTP` receives both [named API and web extension requests](plugins.md#operator-commands-and-http).
Only web extension calls include an `operator` field in `ContextJSON`.
Return `nil` for unrecognized paths so another plugin can handle `/ext`.

For dynamic completion, set `CommandSpec.Suggest` to `rift.SuggestDynamic()`
and return up to 1,024 entries from `OnSuggest`. Use 1 to 256 UTF-8 bytes
per entry, without control characters. Add an optional tooltip with
`rift.Suggestion{Text: "menu", Tooltip: rift.Plain("Open your mailbox")}`.
Use up to 256 bytes of literal text or 32 KiB of JSON per tooltip.
Rift sends the first 100 distinct prefix matches.

For documentation on a specific type or function run
`go doc github.com/Jotrorox/rift/sdk/go/rift.Context` or
`go doc github.com/Jotrorox/rift/sdk/go/rift.OnLogin` inside the plugin
module. Consult [component lifecycle and services](plugins.md#component-lifecycle-and-services)
for the import names, storage limits and callback budgets. List each
import you use in `allow`. Menu and dialog responses and job completions
go to their owner automatically.

Rift serializes calls to an instance. Return promptly from each callback.
Use [background jobs](plugins.md#background-jobs) for work that can finish
after the callback returns. The worker has separate memory and receives
the same configuration through `OnWorkInit`. Send its result to the primary
through the return value of `OnWork`. The guest has no host filesystem
mounts by default. See [directory grants](plugins.md#live-host-access)
for direct access. Use the private store to persist small values.

## Defer a player decision

The [banner command](../examples/plugins/go/main.go) queues work with
`Run` and returns a normal message immediately if submission fails.
After a successful submission it calls `Defer`, saves the ticket under
the job handle and returns `Continue()`. The primary receives `OnJobDone`
after the command callback. It removes the ticket and calls `Resolve`
with a message for either the banner or the error. Enable
`background = true` and grant `background.run`, `background.defer` and
`background.resolve` for this pattern.

The primary can defer a login, initial server choice, transfer check,
command, chat or kick. Once deferred, the ordinary return value is ignored.
Resolve on the primary within one second of admission, including queue
time. `Resolve` returns `false` for an expired, unknown or answered ticket.
The ticket belongs to the decision. A job handle only identifies work.

## Permission, bus and server grants

Pass player UUIDs to `HasPermission`, `Meta` and `Groups`.
`ListGroupsJSON()` returns all group definitions. To edit
[permissions](permissions.md), grant the specific import and check the
error the host returns. These calls use `uuid` for the player affected.

| Go call | Explicit grant |
| --- | --- |
| `rift.SetPermission(uuid, "chat.read", rift.Ptr(true))` | `permissions.set` |
| `rift.AddGroup(uuid, "guide", uint64(rift.Time()) + 3600)` | `permissions.add-group` and `meta.time` |
| `rift.RemoveGroup(uuid, "guide")` | `permissions.remove-group` |
| `rift.SetMeta(uuid, "color", rift.Ptr("blue"), "", 0)` | `permissions.set-meta` |

Passing `nil` for the value removes a direct permission or metadata
entry. An empty context string selects global metadata. An expiry of zero
is permanent. Other expiries are absolute Unix seconds.

`Request("game.echo", payload, 100)` requires `bus.request` and waits on
the primary or a worker for the first reply. Choose a separate responder and a positive
timeout in milliseconds. `StreamPublish(subject, payload)` requires
`bus.stream-publish` and returns the sequence number when exactly one
[stream](messaging.md) matches. Both calls share the remaining hook budget.
Rift accepts 1 through 60000 ms and reserves at least 100 ms to finish
guest work. A call may time out earlier or fail immediately when little
time remains.

Use `Control("servers", "{}")` with `servers.control` for a JSON inventory.
`Control("nodes", "{}")` uses the same plugin grant. A console or HTTP
operator also needs the `servers` permission to list nodes.
`"groups"` and `"templates"` also take an empty object. Direct operations
`ServerCreate`, `ServerStart`, `ServerStop`, `ServerRemove` and
`TemplateDownload` take a group, instance name or template and return
the operator receipt. They require the corresponding `servers.create`,
`servers.start`, `servers.stop`, `servers.remove` or `servers.download`
grant. Using `Control` for an action requires its grants as well. Send a
JSON object of at most 8 KiB from an active primary callback. See the
[operation list](plugins.md#server-controls) for status, nodes, drain
and the other control grants.

## Respond to policy requests

The [policy guest](../examples/plugins/go/policy/main.go) subscribes to
`policy.login` during initialization. For each request, it sends a JSON
verdict to the single-use address in `BusMessage.Reply`. The
[sample configuration](../examples/plugins/go/policy/rift.lua) points the
[login decision](remote-decisions.md) at the same subject. This local
subscriber works with the in-process broker, so the example needs no QUIC
listener. A rule pinned to a named external `responder` ignores local replies.

```sh
make -C examples/plugins/go policy
cp examples/plugins/go/policy/rift.lua build/sdk/go/policy.lua
build/rift check build/sdk/go/policy.lua
build/rift --config build/sdk/go/policy.lua
```

The example denies the exact test name `Blocked` and allows other names.
Use an authenticated UUID for a production access decision. A Go component
that only needs to check logins on its own proxy can implement `OnLogin`
directly.

## Verify changes

The integration test supplies a temporary backend, two Minecraft clients
and an authenticated operator. It checks the import allowlist, configuration
errors, aliases, deferred replies, worker errors, settings reloads and
persistent counters across component and proxy restarts.

```sh
make -C sdk/go test check-bindings
make -C examples/plugins/go all policy
python3 tests/sdk_go.py --binary build/rift --guest build/sdk/go/hello.wasm \
    --policy build/sdk/go/policy.wasm
```
