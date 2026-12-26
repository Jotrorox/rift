# Authentication and player forwarding

Rift makes two separate connections. A public client authenticates to
Rift. Rift then logs into a private backend and forwards the verified
profile. The backend must accept proxy logins and use a forwarding mode
that matches Rift's configuration.

## Online mode

Start with [examples/online.lua](../examples/online.lua). Put the matching
forwarding secret in the proxy's service environment. Keep the value out
of Lua, shell history and command arguments. Supply it when validating a
configuration as well as when starting the proxy.

```lua
authentication = { online_mode = true, timeout_ms = 10000 },
forwarding = { mode = "velocity", secret_env = "RIFT_FORWARDING_SECRET" },
```

```sh
./rift check examples/online.lua
./rift --config examples/online.lua --watch
```

Configure the game server's own online login to be off on the private
backend port. Enable its matching proxy forwarding support, including
the online profile flag when available. Restrict the port so only the
proxy can reach it. A backend that requests its own encryption exchange
will be refused. Test the first login and a transfer with a known player
and verify their UUID, inventory and permissions on both servers.

Rift checks the system trust store, generates a process key at startup
and uses the Minecraft encryption exchange for each online login. It
asks the Mojang session service to verify the player name and server hash
over HTTPS. A missing session, mismatched name, invalid profile or failed
request results in a disconnect. The player name and UUID are reserved
before the login hook or backend login. A backend must preserve the
authenticated UUID. For login coordination across multiple proxies, see
[cluster claims](clustering.md).

`timeout_ms` accepts 100–120,000 milliseconds. The client challenge has
this deadline. A separate deadline covers waiting for one of four
session-service workers and receiving its HTTP response. Rate limits
can reject a login before the encryption exchange. Changing
`online_mode` requires a restart.

## Forwarding choices

| `forwarding.mode` | Behavior |
| --- | --- |
| `velocity` | The backend must send a `velocity:player_info` request at login. Rift signs the response with the shared secret. Requires protocol 393 or later. |
| `bungeeguard` | Rift forwards the profile in the backend hostname and adds a `bungeeguard-token` property. Install and configure a matching verifier on the backend. |
| `bungeecord` | Legacy hostname forwarding without a shared token. Restrict the backend to a trusted network. |
| `off` | Default for offline tests. Online authentication requires a forwarding mode. |

The Velocity and BungeeGuard modes require a secret of 1–1,024 bytes.
The default variable name is `RIFT_FORWARDING_SECRET`. BungeeGuard
requires a UTF-8 token. Choose a long random value and give all
participating servers the same value. To change an environment variable
in a process launched by a service manager, restart with the new
environment.

Rift handles Velocity forwarding versions 1–4 according to the requested
version, Minecraft protocol and available profile key. A cross-version
login does not reuse a chat key with a different signature format.
Legacy forwarding keeps the original virtual hostname before any mod
markers. It encodes the extra data separately and removes existing guard
tokens before supplying the configured value.

The [BungeeCord messaging bridge](bungeecord.md) is a separate, opt-in
feature. Enabling forwarding alone does not grant servers access to those
play-state commands.

## Offline mode and testing

With `authentication` omitted, Rift derives the offline UUID from
`OfflinePlayer:` followed by the name. An incoming Login Start UUID
does not establish identity. Anyone who can reach the listener can choose
a name. Keep offline deployments on a trusted network. The first offline
backend can use a different UUID convention, but transfers must preserve
the UUID already shown to the client.

The test suite can direct session lookups to
`RIFT_TEST_SESSION_URL=http://127.0.0.1:PORT/PATH`. This replaces the
external identity check with a local test service and prints a startup
warning. Leave the variable **unset** in a deployment. The standard tests
use generated keys, an independent encrypted client and a synthetic
session response. They do not contact a player's account.

## Chat

Rift handles proxy commands, preserves backend acknowledgements and
passes signed chat or argument signatures through on the native protocol.
A plugin cannot manufacture a player's signed message. Verify policies
that require secure chat with the chosen client and backend versions.
See the [protocol guide](network-protocol.md#proxy-commands) for command
handling and the [translation table](translation.md) for limitations.
