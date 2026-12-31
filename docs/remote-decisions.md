# Remote player decisions

A [message bus](messaging.md) subscriber can check bans, assign a lobby,
approve a transfer or choose where a kicked player should go. Rift waits
asynchronously on the player's task. A pending transfer keeps the current
world usable. No Lua worker, component request slot or subscription slot
is held while waiting for the verdict.

## Configure a service

The following example delegates admission to an independently running
service. Set `RIFT_POLICY_TOKEN` to a distinct secret of at least 32 bytes.
Give the service that token and the CA for the broker's certificate.
Keep a login responder available independently of servers started on demand.

This loopback example lets test clients choose their own names. Before
using the service for real admission decisions, replace `allow_offline_hooks`
with [online authentication and forwarding](authentication.md).

```lua
return {
    authentication = { allow_offline_hooks = true },
    listeners = { public = "127.0.0.1:25565" },
    backends = { lobby = "127.0.0.1:25566" },
    routes = { public = "lobby" },
    messaging = {
        listen = "127.0.0.1:7443",
        certificate = "broker.pem",
        private_key = "broker.key",
        principals = {
            {
                name = "policy",
                token_env = "RIFT_POLICY_TOKEN",
                subscribe = { "policy.login", "policy.move" },
                publish = { "_INBOX.decision.>" },
            },
        },
    },
    plugins = {
        decisions = {
            login = {
                subject = "policy.login",
                responder = "policy",
                timeout_ms = 2000,
                max_in_flight = 256,
                deny_message = { text = "Ban check unavailable. Please retry.", color = "red" },
            },
            before_transfer = {
                subject = "policy.move",
                responder = "policy",
                timeout_ms = 300,
                on_timeout = "deny",
                on_no_responders = "deny",
            },
        },
    },
}
```

Connect using the [QUIC client protocol](messaging.md#connect-a-client).
Subscribe to each decision subject and publish one JSON reply to the
message's exact reply address. Set a common queue group across replicas
that provide the same service. A cluster-scoped subscription can answer
requests on another proxy. Use consistent principal names and grants on
trusted peers. Restrict subscriptions to the decision subjects because the
request includes player IP addresses and the reply address.

| Field | Default | Meaning |
| --- | --- | --- |
| `subject` | Required | Literal bus subject outside `rift` and `_INBOX`, including their subtrees |
| `responder` | Any recipient | Require replies from this authenticated principal. Set this for external services. Omitting it also permits trusted Lua and component responders. |
| `timeout_ms` | `1000` | Wait for 1 to 10,000 milliseconds |
| `max_in_flight` | `256` | Per-hook, per-proxy limit from 1 to 65,536. Actual concurrency is also bounded by player and backend capacity. |
| `on_timeout` | `"deny"` | `"deny"` or `"allow"` when the deadline expires or the request queue is full |
| `on_no_responders` | `"deny"` | Apply immediately when there is no matching subscription |
| `deny_message` | `decision.unavailable` | [Player text](text.md) for a policy denial. A custom catalogue key needs a default translation. Rift supplies fallback wording for the built-in key. |

Policy changes can be [reloaded](lua.md). Pending requests keep their own
deadlines, pinned identities and fallback messages. They still count toward
the new limit until completed or cancelled. Transport and principal settings
follow the restart rules for [messaging](messaging.md).

## Hook order

For each event Rift runs Lua, then components, then the remote rule. A local
refusal ends the chain. A Lua login or transfer redirect changes the target
checked by the remaining admission policies. A local server selection for
`initial_server` or `kick` completes that decision immediately.

1. `login` runs after identity and permission setup. A refusal prevents
   initial routing and any backend connection.
2. `initial_server` runs after admission if a login hook has not already
   selected a server. Choosing a server preserves local access, capacity and
   fallback checks.
3. `before_transfer` checks the candidate for a move, including kick recovery.
   A refusal during an ordinary move leaves the player in the current world.
   During recovery Rift skips a refused candidate and tries the next hub.
4. `kick` runs after a play-phase backend kick. Continuing preserves the
   configured recovery policy. An explicit denial disconnects the player.
   Selecting a server attempts recovery there, subject to transfer checks.

## Request and reply

Each request is a UTF-8 JSON object. The UUID is 32 lowercase hexadecimal
digits and the connection ID is a decimal string. Missing fields are null.

```json
{
  "hook": "before_transfer",
  "uuid": "f84c6a790a4e45e0879bcd49ebd4c4e2",
  "name": "Alex",
  "connection_id": "42",
  "peer_ip": "192.0.2.10",
  "hostname": "play.example",
  "protocol": 774,
  "default_server": null,
  "server": "lobby",
  "target": "games",
  "reason": "command"
}
```

Login and initial routing include `default_server`. Transfers include the
source `server`, destination `target` and [transfer reason](lua.md#hooks).
Kicks include `server` and the proxy's readable summary of the backend's reason.

| Exact reply shape | Effect |
| --- | --- |
| `{"action":"continue"}` | Continue normal handling |
| `{"action":"deny","reason":"Please try later"}` | Deny with literal plain text |
| `{"action":"deny","reason":{"text":"Banned","color":"red"}}` | Deny with a rich component or component list |
| `{"action":"server","server":"lobby"}` | Select a configured backend for `initial_server` or `kick` only |

Rift accepts up to 8,192 reply bytes and 1,024 encoded bytes of denial text,
including an internal formatting prefix where needed. Keep both requests
and replies within the broker payload limit. Missing or extra fields, invalid
actions, bad text and unknown servers fail closed even with permissive timeout
settings. A failed kick check preserves the original disconnect.

Reply addresses are private, random and single-use. The first timely reply
from an eligible sender consumes the request, including an invalid reply.
Duplicate, late and untrusted replies are ignored. An expired request might
already have been processed. Keep handlers free of side effects.

## Check service health

Inspect the `rift_decision_` metrics by `hook`. The counters cover requests,
missing responders, timeouts, overloads and invalid replies. The
`rift_decision_in_flight` gauge counts outstanding calls. Use
`rift admin bus subscriptions` to check the local responder registrations.

The [integration suite](../tests/decisions_gyr.py) runs a QUIC service, two
proxies, scripted Minecraft clients and backends. Run it against a build
containing both executables with the [QUIC test dependencies](development.md#build-and-test).

```sh
python3 tests/decisions_gyr.py --binary ./rift
```
