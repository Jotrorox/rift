#!/usr/bin/env python3
"""Exercise the plugin bridge and player suggestions across three Rift peers.

Uses the same temporary local QUIC identities as the other federation tests.
"""
import asyncio
from contextlib import ExitStack
import struct

from bungeecord_wire import (CHANNEL, PluginClient, connection, eventually, fields,
                             payloads, query, registered, send, write_utf)
from bus_gyr import HOST, binary_argument, network
from cluster_gyr import ready, source
from minecraft import string, varint
from network_wire import Backend, identity, nbt_text


def settings(node, nodes, lobby, games):
    return f"""
local rift = require("rift")
local function settings()
{source(node, nodes, lobby, True)}
end
local cfg = settings()
cfg.backends.games = "{HOST}:{games.port}"
cfg.network = {{bungeecord = true, access = {{games = {{allow = {{"Carol"}}}}}}}}
cfg.permissions = {{users = {{Alice = {{permissions = {{["rift.command.server.others"] = true}}}}}}}}
-- Bob's owner (bravo) hides him in games. Alice's peer has the opposite rule.
local hidden = cfg.cluster.peer == "alpha" and "lobby" or "games"
cfg.permissions.users.Bob = {{meta = {{
    ["rift.visible-to"] = {{value = "staff.see", contexts = {{server = hidden}}}}
}}}}
cfg.translation = {{detect = false}}
rift.command("who", {{run = function(p) return p.name end, suggest = "players"}})
return cfg
"""


async def federation(nodes):
    await asyncio.gather(*(ready(node) for node in nodes))


def directory(record, alice, carol):
    query(record, fields("PlayerList", "ALL"), fields("PlayerList", "ALL", "Alice, Bob, Carol"))
    query(record, fields("PlayerCount", "ALL"), fields("PlayerCount", "ALL") + struct.pack(">I", 3))
    query(record, fields("GetPlayerServer", "bOB"), fields("GetPlayerServer", "Bob", "lobby"))
    query(record, fields("UUIDOther", "bOB"), fields("UUIDOther", "Bob", identity("Bob").hex))
    query(record, fields("IPOther", "Carol"), fields("IPOther", "Carol", carol.frontend[0])
          + struct.pack(">I", carol.frontend[1]))

    # The proxy owns the completion. A backend has no record of the
    # players on the other two proxy processes.
    alice.send(14, varint(52) + string("/who c"))
    assert alice.receive() == (15, varint(52) + bytes([5, 1, 1]) + string("Carol") + b"\0")


def privileged_transfer(alice, bob, node):
    def at(server):
        return any(p["name"] == "Bob" and p["server"] == server for p in node.command("cluster players"))

    alice.send(14, varint(53) + string("/server games b"))
    assert alice.receive() == (15, varint(53) + bytes([14, 1, 1]) + string("Bob") + b"\0")
    bob.command("server games")
    bob.until("message", b"cannot join")
    bob.probe("lobby")
    alice.command("server games " + identity("Bob").hex)
    alice.until("message", b"Sending Bob to games")
    bob.joined("games")
    bob.probe("games")
    eventually(lambda: at("games"), "privileged remote transfer")
    # The same command now sees the owner's restriction in both completion
    # and direct lookup. The operator directory above still includes Bob.
    alice.send(14, varint(54) + string("/server lobby b"))
    assert alice.receive() == (15, varint(54) + bytes([14, 1, 0]))
    alice.command("server lobby Bob")
    alice.until("message", b"Player Bob is not online.")
    alice.command("server lobby " + str(identity("Bob")))
    alice.until("message", b"is not online.")
    bob.probe("games")
    bob.command("server lobby")
    bob.joined("lobby")
    eventually(lambda: at("lobby"), "return from remote transfer")
    # The exception must have ended on the receiving peer.
    bob.command("server games")
    bob.until("message", b"cannot join")
    bob.probe("lobby")


def forward(record, destination, same_server):
    for op, target in (("Forward", "ALL"), ("Forward", "games"), ("ForwardToPlayer", "carol")):
        data = (op + "-" + target).encode() + b"\0\xff"
        if op == "ForwardToPlayer":
            data += bytes(range(256)) * 125
        raw = fields("Echo") + struct.pack(">H", len(data)) + data
        send(record, fields(op, target) + raw)
        eventually(lambda: (CHANNEL, raw) in payloads(destination), f"remote {op}")
        assert (CHANNEL, raw) not in payloads(record)
        assert (CHANNEL, raw) not in payloads(same_server)


def messages(record, clients):
    alice, bob, carol = clients
    # Even the peer-wide broadcast path must preserve literal text.
    send(record, fields("Message", "ALL", "mini:<red>hello"))
    for client in clients:
        assert client.until("message") == nbt_text("mini:<red>hello") + b"\0"
    send(record, fields("MessageRaw", "bOB", '{"text":"Rift"}'))
    assert bob.until("message") == b"\x0a\x08" + write_utf("text") + write_utf("Rift") + b"\0\0"
    send(record, fields("KickPlayerRaw", "Carol", '{"text":"Bye"}'))
    assert carol.until("disconnect") == b"\x0a\x08" + write_utf("text") + write_utf("Bye") + b"\0"
    bob.probe("lobby")
    alice.probe("lobby")


def check(binary):
    with ExitStack() as stack:
        lobby = Backend("lobby", 11, threshold=256)
        games = Backend("games", 22, threshold=-1)
        stack.callback(lobby.close)
        stack.callback(games.close)
        nodes = stack.enter_context(network(binary, ["alpha", "bravo", "charlie"]))
        for node in nodes:
            node.start(settings(node, nodes, lobby, games))
        asyncio.run(federation(nodes))
        exercise(nodes, lobby, games)
        # Closing the sockets starts a final replicated directory write.
        # Keep the voters online until each proxy has finished departing.
        for node in nodes:
            eventually(lambda: node.command("status")["active"] == 0, f"{node.name} departures")
            assert "no quorum to update the player directory" not in node.log.read_text()
    print("PASS: cross-peer Bungee queries, transfers, forwards, messages, kicks and player suggestions")


def exercise(nodes, lobby, games):
    with ExitStack() as stack:
        clients = []
        for node, name in zip(nodes, ("Alice", "Bob", "Carol")):
            intent = 3 if name == "Alice" else 2
            client = stack.enter_context(PluginClient(node.game, name=name, chat=False, intent=intent))
            client.joined("lobby")
            client.read_timeout = 5
            record = connection(lobby, name)
            assert record["intent"] == 2  # Internal cluster arrivals start fresh backend logins.
            registered(record)
            clients.append(client)
        for node in nodes:
            eventually(lambda: len(node.command("cluster players")) == 2, "remote player list")
        # All three processes accepted their first player. Their public IDs
        # identify different owners and survive exact JSON number conversion.
        ids = [node.command("players")["players"][0]["connection_id"] for node in nodes]
        assert all(0 < value < 2**53 for value in ids)
        assert {value >> 45 for value in ids} == {1, 2, 3}

        alice, bob, carol = clients
        record = connection(lobby, "Alice")
        directory(record, alice, carol)
        privileged_transfer(alice, bob, nodes[0])
        send(record, fields("ConnectOther", "cARoL", "games"))
        carol.joined("games")
        carol.probe("games")
        destination = connection(games, "Carol")
        registered(destination)
        eventually(lambda: any(p["name"] == "Carol" and p["server"] == "games"
                               for p in nodes[0].command("cluster players")), "remote transfer")
        query(record, fields("GetPlayerServer", "Carol"), fields("GetPlayerServer", "Carol", "games"))
        forward(record, destination, connection(lobby, "Bob"))
        messages(record, clients)


if __name__ == "__main__":
    check(binary_argument())
