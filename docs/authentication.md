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

The Velocity and BungeeGuard modes require a secret of 1–1,024 bytes
without ASCII control characters. Omit any trailing newline.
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

Player hooks, commands, context providers and remote login decisions require
`authentication.online_mode = true`. For local development with synthetic
users, `authentication.allow_offline_hooks = true` explicitly allows unverified
names when every game listener binds to loopback. Keep that setting off
behind a public relay. Route, handshake, status and HTTP callbacks work
without a player identity.

Only the `rift-session-test` executable built by `make session-test` can direct
session lookups to `RIFT_TEST_SESSION_URL=http://127.0.0.1:PORT/PATH`.
It prints a startup warning and uses the loopback verifier. Release builds
reject this override. The standard tests use generated keys, an independent
encrypted client and a synthetic session response.

## Signed chat

`authentication.signed_chat` defaults to `true`. Rift chooses the policy
when the client connects. Changing it on reload restarts persistent plugins
and applies the new policy to subsequent connections.
For servers that accept unsigned chat, you can keep online authentication
and disable downstream chat verification independently.

```lua
authentication = { online_mode = true, signed_chat = false },
forwarding = { mode = "velocity", secret_env = "RIFT_FORWARDING_SECRET" },
```

In this mode Rift still completes the client's encryption and identity
checks. On 1.19–1.19.2 it then omits the profile key from the backend
Login Start and uses Velocity forwarding version 1. From 1.19.3 onward
it withholds Player Session packets, including key refreshes. The backend
cannot verify the player's chat. Clients may mark these messages as
insecure and signed chat reports are unavailable. Configure Paper with
`enforce-secure-profile=false` on each backend that may receive an
unsigned session. A backend requiring secure profiles can refuse it.

### Moderating signed messages

The chat hook can inspect messages and backend commands, including
commands with signed arguments. With signing enabled, allowing a message
preserves the original signature on a native route. When a hook denies
one, Rift sends the last-seen acknowledgement to the old backend and
discards the message. Each signature depends on the earlier messages in
the chain, so continuing that chain would fail verification.

On the first such denial, Rift closes the backend connection and logs the
same player into that server again without signing material. The player
sees a world reload. Their connection to Rift, identity and reservation
stay in place. The new login skips transfer hooks and the queue. Normal
hub recovery applies if that login fails. Further chat remains unsigned on
every backend until the player reconnects to Rift.

During an initial join or a pending move, Rift passes messages on an
intact signature chain through without invoking a moderation hook. For
details see [proxy commands](network-protocol.md#proxy-commands) and the
[translation table](translation.md).

## Checking online login and transfers

The [login tests](../tests/login.py) and [session tests](../tests/session_gyr.py)
run locally with generated keys and synthetic profiles. To exercise a
licensed Java 1.21.11 client, use the [interactive harness](../tests/manual_online.py)
with a JDK 21 or newer and `RIFT_TEST_SESSION_URL` unset. Only pass
`--accept-eula` after reviewing and accepting the Minecraft EULA. The
harness downloads the pinned server and plugins, creates two temporary
Paper worlds and starts a loopback Rift listener.

```sh
python3 tests/manual_online.py --accept-eula --binary ./rift --preflight
python3 tests/manual_online.py --accept-eula --binary ./rift --plugin-stack baseline
```

Preflight checks the encryption challenge and the backends' rejection of
an incorrectly signed profile. It cannot certify a player login. For the
second command, sign in with the game launcher, join the printed address
and follow the prompts. Supply only your public player name. The harness
checks player identity, chat signatures, inventory, resource packs,
permissions, failed transfers and recovery against server evidence.
`--plugin-stack essentials` and `--plugin-stack protocol` exercise the
additional [pinned plugin sets](../tests/online_plugins.json). Keep logs
and evidence private because they contain player identifiers.

The [observer test](../tests/online_probe_wire.py) runs against Paper
with an unsigned wire client. The [headless client guide](../tests/REAL_CLIENT.md)
covers offline protocol tests. Neither verifies a live account.
