#!/usr/bin/env python3
"""Check proxy moderation, privileged movement and connection diagnostics on real sockets."""
import argparse
from contextlib import ExitStack, closing, contextmanager
import io
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import threading
import time
from unittest.mock import patch

from command_choices import check_choices
from minecraft import (Client, PROTOCOLS, bound_loopback, connection_options, login_start, read_varint,
                       status, string, unused_port, varint)
from network_gyr import WorldBackend, bungee_ids, settings_id, world
from network_wire import Backend, NetworkClient, chat_session, identity, read_string
from operations import config, running, wait
from presentation_gyr import component, plain


@contextmanager
def worlds(binary, extra="", *, watch=False, first="lobby"):
    with ExitStack() as stack:
        lobby = Backend("lobby", 11)
        games = Backend("games", 22, threshold=0)
        for peer in (lobby, games):
            stack.callback(peer.close)
        ports = {peer.name: peer.port for peer in (lobby, games)}
        with running(binary, config(ports, extra, first), watch=watch) as rift:
            yield rift, lobby, games, ports


def signed(text, command=False, seen=3):
    header = string(text) + struct.pack(">qq", 123, 456) + b"\1"
    if command:
        header += string("arg")
    return 7 if command else 8, header + b"s" * 256 + varint(seen) + b"\x00\x00\x00\x00"


class ChatWorld(WorldBackend):
    """Observe the wire before and after a moderated backend reattachment."""
    def world_session(self, peer, record):
        kind, data = peer.receive()
        assert kind == 0
        protocol = read_varint(io.BytesIO(data))
        ids = PROTOCOLS[protocol]
        kind, data = peer.receive()
        assert kind == 0
        start = io.BytesIO(data)
        name = record["name"] = read_string(start)
        record["profile"] = start.read()
        profile = identity(name).bytes + string(name) + b"\0"
        if protocol in (766, 767):
            profile += b"\0"
        if protocol >= 776:
            profile += bytes(15) + b"\2"
        profile += connection_options(protocol, None)
        peer.send(2, profile)
        if protocol >= 764:
            finish = 3 if protocol >= 766 else 2
            assert peer.receive() == (3, b"")
            peer.send(finish)
            while peer.receive() != (finish, b""):
                pass
        peer.send(ids["join"], world(protocol, self.entity_id)[0])
        peer.send(ids["payload"], string("rift:joined") + string(self.name))
        while True:
            packet = peer.receive()
            record["packets"].append(packet)
            if packet == (bungee_ids(protocol)[0], string("rift:done")):
                peer.send(ids["payload"], string("rift:done"))


def moderation_matrix(binary):
    profile_key = chat_session(1)[16:]

    def profile_login(name, player, protocol):
        body = login_start(name, player, protocol)
        if protocol in (759, 760):
            at = len(string(name))
            return body[:at] + b"\1" + profile_key + body[at + 1:]
        return body

    with ExitStack() as stack:
        lobby = ChatWorld("lobby", 11)
        stack.callback(lobby.close)
        stack.enter_context(patch("network_wire.login_start", profile_login))
        source = config({"lobby": lobby.port}, moderation_options(True))
        rift = stack.enter_context(running(binary, source))
        for protocol in range(759, 780):
            ids = PROTOCOLS[protocol]
            with NetworkClient(rift.port, name=f"Chat{protocol}", protocol=protocol) as client:
                client.read_timeout = 4
                client.joined("lobby")
                first = lobby.connections[-1]
                signature = b"s" * 256
                ack = None
                if protocol <= 760:
                    tail = varint(len(signature)) + signature + b"\0"
                    if protocol == 760:
                        seen = b"\1" + bytes(16) + varint(256) + signature + b"\0"
                        tail += seen
                        ack = (3, seen)
                else:
                    tail = b"\1" + signature + b"\3\0\0\0" + (b"\1" if protocol >= 770 else b"")
                    ack = (ids["command"] - 1, b"\3")

                def message(text):
                    return ids["chat"], string(text) + bytes(16) + tail

                # The second packet is already in flight when moderation blocks
                # the first. Neither may leak to either backend.
                blocked = [message("muted"), message("in flight")]
                client.send_batch(blocked)
                client.until("message", b"blocked message")
                client.joined("lobby")
                assert client.transitions == 1
                if ids["chat_session"] >= 0:
                    client.send(ids["chat_session"], chat_session(9))
                client.send(*message("ok"))
                client.send(bungee_ids(protocol)[0], string("rift:done"))
                client.until("payload", string("rift:done"))
                last = lobby.connections[-1]
                assert first is not last
                assert not any(packet in record["packets"] for record in (first, last) for packet in blocked)
                if ack:
                    # The first world drains its closing connection on another thread.
                    wait(lambda: ack in first["packets"], f"missing chat acknowledgement for protocol {protocol}")
                assert message("ok") in last["packets"]
                if protocol in (759, 760):
                    suffix = b"\1" + identity(client.name).bytes if protocol == 760 else b""
                    assert first["profile"] == b"\1" + profile_key + suffix
                    assert last["profile"] == b"\0" + suffix
                else:
                    assert (ids["chat_session"], chat_session(1)) in first["packets"]
                    assert all(kind != ids["chat_session"] for kind, _ in last["packets"])
            rift.sample("players_active", 0)
        rift.sample("switches_total", 0)


def moderation_options(signed_chat):
    return """
        authentication = { signed_chat = %s, allow_offline_hooks = true },
        queue = { capacity = { lobby = 1 } },
        on_chat = function(p)
            if p.text == 'muted' or p.text == 'say muted' then return {deny = 'blocked ' .. p.kind} end
        end,
        on_transfer = function(p) if p.target == 'lobby' then return {deny = 'unexpected transfer'} end end,
        on_switch = function(p) error('unexpected switch') end,
    """ % ("true" if signed_chat else "false")


def moderation(binary, command, enabled):
    with worlds(binary, moderation_options(enabled)) as (rift, lobby, _, _), NetworkClient(rift.port) as client:
        client.joined("lobby")
        first = lobby.connections[0]
        good = signed("say allowed" if command else "allowed", command)
        client.send(*good)
        client.probe("lobby")
        assert good in first["packets"]
        assert first["sessions"] == ([chat_session(1)] if enabled else [])
        bad = signed("say muted" if command else "muted", command)
        client.send(*bad)
        client.until("message", b"blocked command" if command else b"blocked message")
        if enabled:
            client.joined("lobby")
        client.probe("lobby")
        assert len(lobby.connections) == 1 + enabled
        wait(lambda: (5, b"\3") in first["packets"], "missing chat acknowledgement")
        assert bad not in first["packets"]
        assert client.transitions == int(enabled)
        assert not lobby.connections[-1]["sessions"]
        client.send(9, chat_session(7))
        client.send(*bad)
        client.until("message", b"blocked")
        client.send(*good)
        client.probe("lobby")
        last = lobby.connections[-1]
        assert not last["sessions"] and bad not in last["packets"] and good in last["packets"]
        assert client.transitions == int(enabled)
        rift.sample("players_active", 1)
        rift.sample("switches_total", 0)
        rift.sample("plugin_failures_total", 0)
        rift.sample("capacity_rejections_total", 0)


def moderation_reload(binary):
    with worlds(binary, moderation_options(True), watch=True) as (rift, lobby, _, ports):
        with NetworkClient(rift.port) as old:
            old.joined("lobby")
            rift.change(config(ports, moderation_options(False)))
            old.send(9, chat_session(5))
            old.probe("lobby")
            assert lobby.connections[0]["sessions"] == [chat_session(1), chat_session(5)]
        rift.sample("players_active", 0)
        with NetworkClient(rift.port, name="New") as fresh:
            fresh.joined("lobby")
            fresh.probe("lobby")
            assert not lobby.connections[-1]["sessions"]


def moderation_recovery(binary):
    extra = """network = { hubs = {'lobby'} },
        on_chat = function(p) if p.text == 'muted' then return 'blocked' end end"""
    with worlds(binary, extra, first="games") as (rift, lobby, games, _), NetworkClient(rift.port) as client:
        client.joined("games")
        games.login_fail = True
        client.send(*signed("muted"))
        client.until("message", b"blocked")
        client.joined("lobby")
        client.probe("lobby")
        assert len(games.connections) == 2 and not lobby.connections[0]["sessions"]
        rift.sample("recoveries_total", 1)


def moderation_preflight(binary):
    extra = "on_chat = function(p) return 'blocked' end"
    with worlds(binary, extra) as (rift, lobby, games, _), NetworkClient(rift.port) as client:
        client.joined("lobby")
        preparing, release = threading.Event(), threading.Event()

        def hold():
            preparing.set()
            release.wait(5)

        games.on_login = hold
        client.command("server games")
        assert preparing.wait(3)
        packet = signed("muted")
        try:
            client.send(*packet)
            client.probe("lobby")
            assert packet in lobby.connections[0]["packets"]
        finally:
            release.set()
        client.joined("games")
        client.probe("games")
        assert games.connections[0]["sessions"] == [chat_session(2)]


def suggestions(client, text):
    client.send(settings_id(client.protocol) + 1, varint(86) + string(text))
    packet_id, payload = client.receive()
    assert packet_id == 15
    body = io.BytesIO(payload)
    assert read_varint(body) == 86
    assert read_varint(body) == text.rfind(" ") + 1
    assert read_varint(body) == len(text.split(" ")[-1])
    matches = set()
    for _ in range(read_varint(body)):
        matches.add(read_string(body))
        assert body.read(1) == b"\0"
    assert not body.read()
    return matches


def command_ownership(binary):
    """Disabled roots and their completions reach the original backend intact."""
    roots = ("server", "hub", "lobby", "queue", "perms", "rp", "ordinary")
    indices = range(1, len(roots) + 1)
    tree = (varint(len(roots) + 1) + bytes([0, len(roots), *indices])
            + b"".join(b"\5\0" + string(root) for root in roots) + b"\0")

    def check(client, record, claimed, *, privileged=False):
        record["peer"].send(client.packets["commands"], tree)
        packet, reply = client.receive()
        assert packet == client.packets["commands"]
        if not claimed:
            assert reply == tree
        data = io.BytesIO(reply)
        assert read_varint(data) >= len(roots) + 1 and data.read(1) == b"\0"
        children = [read_varint(data) for _ in range(read_varint(data))]
        hidden = 0 if privileged else len(claimed.intersection({"perms", "rp"}))
        assert len(children) == len(roots) - hidden
        assert [i for i in children if i in indices] == [
            i for i, root in enumerate(roots, 1) if root not in claimed]
        start = len(record["packets"])
        expected = []
        for i, root in enumerate(roots, 1):
            name = root.upper()
            request = varint(i) + string("/" + name + " a")
            client.command(name)
            client.send(14, request)
            if root not in claimed:
                expected.extend(((client.packets["command"], string(name)), (14, request)))
        client.probe("lobby")
        received = [entry for entry in record["packets"][start:]
                    if entry[0] in (14, client.packets["command"])]
        assert received == expected, (claimed, received, expected)

    with closing(Backend("lobby", 11)) as lobby:
        ports = {"lobby": lobby.port}
        with running(binary, config(ports), watch=True) as rift, NetworkClient(rift.port) as client:
            client.joined("lobby")
            record = lobby.connections[0]
            check(client, record, set())
            rift.change(config(ports, "network={hubs={'lobby'}}"))
            check(client, record, {"server", "hub", "perms", "rp"})
            rift.change(config(ports, "network={commands={lobby='invalid'}}"), valid=False)
            check(client, record, {"server", "hub", "perms", "rp"})
            override = "network={hubs={'lobby'},commands={server=false,hub=false,lobby=true,queue=true,perms=false}}"
            rift.change(config(ports, override))
            check(client, record, {"lobby", "queue"})
            rift.change(config(ports))
            check(client, record, set())

        grants = 'permissions={users={Alice={permissions={["rift.perms.check"]=true}}}}'
        extra = "network={hubs={'lobby'}}," + grants
        with running(binary, config(ports, extra), watch=True) as rift, NetworkClient(rift.port) as client:
            client.joined("lobby")
            record = lobby.connections[-1]
            check(client, record, {"server", "hub", "perms", "rp"}, privileged=True)
            for root in ("perms", "rp"):
                assert suggestions(client, "/" + root + " ch") == {"check"}
            rift.change(config(ports, grants))
            check(client, record, {"perms"}, privileged=True)
            rift.change(config(ports, "network={hubs={'lobby'},commands={rp=false}}," + grants))
            check(client, record, {"server", "hub", "perms"}, privileged=True)

        commands = """
          local rift = require("rift")
          for _, name in ipairs({"rp","perms","queue","lobby"}) do
              rift.command(name, {run=function() return "Managed by extension" end, suggest={"roles"}})
          end
        """
        extra = "network={hubs={'lobby'},commands={queue=true,lobby=true}}," + grants
        with running(binary, commands + config(ports, extra)) as rift, NetworkClient(rift.port) as client:
            client.joined("lobby")
            for root in ("perms", "rp", "queue", "lobby"):
                assert suggestions(client, "/" + root + " r") == {"roles"}
                client.command(root)
                message = plain(component(io.BytesIO(client.until("message")), client.protocol))
                assert message == "Managed by extension"


def incoming_transfer(binary):
    with worlds(binary, "network={hubs={'lobby'}}") as (rift, lobby, games, _):
        lobby.intent = 3
        with NetworkClient(rift.port, intent=3) as client:
            client.joined("lobby")
            assert lobby.connections[0]["intent"] == 3
            client.command("server games")
            client.joined("games")
            assert games.connections[0]["intent"] == 2
            lobby.intent = 2
            client.send(0x15, string("rift:fail"))
            client.joined("lobby")
            assert lobby.connections[-1]["intent"] == 2


def kick_notice(binary):
    def field(name, value):
        return (b"\x08" + struct.pack(">H", len(name)) + name.encode()
                + struct.pack(">H", len(value)) + value.encode())

    text = "Round over " + "x" * 1300
    reason = (b"\x0a" + field("text", text) + field("color", "gold")
              + b"\x09\x00\x05extra\x0a\x00\x00\x00\x01" + field("text", "Again?")
              + b"\x01\x00\x04bold\x01\0\0")
    for template in ("", ',text={languages={en={["connection.kicked"]="Left <server> - <reason>"}}}'):
        with worlds(binary, "network={hubs={'lobby'}}" + template, first="games") as (rift, _, games, _):
            with NetworkClient(rift.port) as client:
                client.joined("games")
                games.connections[0]["peer"].send(0x20, reason)
                packet = client.until("message")
                value = component(io.BytesIO(packet), client.protocol)
                prefix = "Left games - " if template else "You were kicked from games: "
                assert plain(value) == prefix + text + "Again?", value
                assert b"gold" in packet and b"bold" in packet
                client.probe("lobby")
                assert len(client.messages) == 1


def switch_notices(binary):
    settings = """
        queue={capacity={games=1}},
        text={languages={en={
            ["switch.failed"]="Transfer refused - <reason>",
            ["queue.transfer_failed"]="Queue refused - <reason>",
            ["queue.joined"]="Waiting for <server>"
        }}}
    """
    with worlds(binary, settings) as (rift, _, games, _), NetworkClient(rift.port) as client:
        client.joined("lobby")
        games.login_ban = {"text": "World full", "color": "red", "extra": [{"text": " Retry", "bold": True}]}
        for command, prefix in (("server", "Transfer refused"), ("queue", "Queue refused")):
            client.command(command + " games")
            if command == "queue":
                ticket = component(io.BytesIO(client.until("message")), client.protocol)
                assert plain(ticket) == "Waiting for games"
            packet = client.until("message")
            value = component(io.BytesIO(packet), client.protocol)
            assert plain(value) == prefix + " - World full Retry", value
            assert b"red" in packet and b"bold" in packet
            client.probe("lobby")


def command_notices(binary):
    settings = """
        network={hubs={'lobby'}},queue={capacity={games=1}},
        permissions={users={Admin={permissions={['rift.command.server.others']=true}}}},
        text={languages={en={
            ["server.list"]="Here <current>. Choices <servers>",
            ["command.no_permission"]="No permission",
            ["server.already_on"]="Staying on <current>",
            ["server.unavailable"]="Unavailable",
            ["server.transfer_sent"]="Moving <player> to <server>",
            ["server.player_not_found"]="Missing <player>",
            ["queue.server_full"]="No room",
            ["queue.joined"]="Waiting <server> number <position>",
            ["queue.left"]="Cancelled",
            ["queue.absent"]="Absent",
            ["queue.not_configured"]="No queue here",
            ["hub.already"]="Home already"
        }}}
    """
    with worlds(binary, settings) as (rift, _, _, _), ExitStack() as stack:
        def join(name):
            player = stack.enter_context(NetworkClient(rift.port, name))
            player.joined("lobby")
            return player

        def expect(player, command, expected):
            player.command(command)
            value = plain(component(io.BytesIO(player.until("message")), player.protocol))
            assert expected in value, (command, value)
            return value

        alice, admin = join("Alice"), join("Admin")
        expect(alice, "hub", "Home already")
        expect(alice, "server unknown", "Unavailable")
        expect(alice, "server games Admin", "No permission")
        expect(admin, "server games Unknown", "Missing Unknown")
        expect(admin, "server games Alice", "Moving Alice to games")
        alice.joined("games")
        choices = expect(alice, "server", "Here games. Choices ")
        assert "lobby" in choices and "games" in choices.split("Choices ")[1]
        expect(alice, "server games", "Staying on games")
        expect(alice, "queue lobby", "No queue here")
        expect(admin, "server games", "No room")
        expect(admin, "queue GaMeS", "Waiting games number 1")
        expect(admin, "queue", "Waiting games number 1")
        expect(admin, "queue leave", "Cancelled")
        expect(admin, "queue leave", "Absent")


def transfer(binary):
    extra = """
        network = {server_permission = 'servers.list', hubs = {'lobby'}, access = {games = {allow = {}}}},
        permissions = {users = {
            Admin = {permissions = {['rift.command.server.others'] = true}},
            List = {permissions = {['servers.list'] = true}},
            Hidden = {meta = {['rift.visible-to'] = 'vanish.see'}}
        }},
        on_transfer = function(p)
            if p.target == 'games' and p.reason ~= 'command' then return 'bad reason' end
        end
    """
    with worlds(binary, extra) as (rift, _, _, _), ExitStack() as stack:
        def join(name):
            client = stack.enter_context(NetworkClient(rift.port, name=name))
            client.joined("lobby")
            return client

        alice, admin, viewer = join("Alice"), join("Admin"), join("List")
        join("Hidden")
        for client in (alice, admin):
            client.command("server")
            client.until("message", b"permission")
        assert not suggestions(alice, "/server ")
        assert not suggestions(viewer, "/server g")
        assert not suggestions(viewer, "/server games A")
        viewer.command("server")
        assert b"games" not in viewer.until("message", b"lobby")
        viewer.command("server games Alice")
        viewer.until("message", b"permission")
        assert suggestions(admin, "/server ") == {"lobby", "games"}
        assert suggestions(admin, "/server games ") == {"Admin", "Alice", "List"}
        for target in ("Hidden", str(identity("Hidden")), identity("Hidden").hex):
            admin.command("server games " + target)
            admin.until("message", b"not online")
        admin.command("server games aLiCe")
        admin.until("message", b"Sending Alice to games")
        alice.joined("games")
        alice.command("hub")
        alice.joined("lobby")
        admin.command("server games " + str(identity("List")))
        admin.until("message", b"Sending List to games")
        viewer.joined("games")
        admin.command("server games " + identity("Admin").hex)
        admin.until("message", b"Sending Admin to games")
        admin.joined("games")
        admin.probe("games")
        rift.sample("switches_total", 4)


def events(rift, event):
    return [record for line in rift.text().splitlines() if line.startswith("{") and line.endswith("}")
            and (record := json.loads(line))["event"] == event]


def diagnostics(binary):
    for key in ("RIFT_LOG_LEVEL", "RIFT_LOG_FORMAT"):
        result = subprocess.run([binary, "127.0.0.1:0", "127.0.0.1:1"],
                                capture_output=True, timeout=5, env=os.environ | {key: "bad"})
        assert result.returncode == 1 and key.encode() in result.stderr, result
    with patch.dict(os.environ, RIFT_LOG_LEVEL="DEBUG", RIFT_LOG_FORMAT="journal"), \
            worlds(binary) as (rift, _, games, _), NetworkClient(rift.port) as client:
        client.joined("lobby")
        assert "<4>rift: warning: offline" in rift.text()
        assert "<6>rift: listening on" in rift.text()
        assert "<7>rift: debug: connection" in rift.text()
        games.login_ban = "Entry denied"
        client.command("server games")
        client.until("message", b"Entry denied")
        client.probe("lobby")
        attempt = events(rift, "backend_attempt_failed")[-1]
        switch = events(rift, "backend_switch_failed")[-1]
        assert attempt["connection_id"] == switch["connection_id"] and switch["backend"] == "games"
        assert attempt["stage"] == "login" and "Entry denied" in switch["message"]
        assert switch["error_kind"] == "PermissionDenied"
        assert attempt["backend_address"] == f"127.0.0.1:{games.port}"
        assert attempt["peer"].startswith("127.0.0.1:") and attempt["listener"] == "public"
        assert attempt["timestamp_unix_ms"] > 0 and attempt["duration_ms"] >= 0
        with socket.create_connection(("127.0.0.1", rift.port), timeout=3) as invalid:
            invalid.sendall(b"\1\1")
            assert not invalid.recv(1)
        failure = events(rift, "connection_failed")[-1]
        assert failure["stage"] == "handshake" and failure["backend"] is None
        assert failure["backend_address"] is None and failure["connection_id"] != switch["connection_id"]
        assert failure["failure"] == "handshake_error" and failure["error_kind"] == "InvalidData"

    with worlds(binary, "on_chat=function(p) return nil end") as (rift, lobby, _, _), NetworkClient(rift.port) as client:
        client.joined("lobby")
        # A truncated signature must never be treated as an unsigned message.
        bad = (8, string("invalid") + bytes(16) + b"\1short")
        client.send(*bad)
        wait(lambda: events(rift, "connection_failed"), "missing invalid signature event")
        failure = events(rift, "connection_failed")[-1]
        assert failure["stage"] == "play" and failure["failure"] == "client_packet_error"
        assert failure["error_kind"] == "InvalidData" and bad not in lobby.connections[0]["packets"]

    with worlds(binary, "on_status=function(p) error('failed status') end, server_list={motd='fallback'}") as (rift, _, _, _):
        assert "fallback" in str(status(rift.port))
        failure = events(rift, "status_hook_failed")[-1]
        assert failure["stage"] == "on_status" and failure["failure"] == "script_error"

    with worlds(binary, "on_login=function(p) return {deny='id '..p.connection_id} end, server_list={motd='online'}") as (rift, _, _, _):
        # A status connection consumes a trace ID but no player slot.
        status(rift.port)
        with NetworkClient(rift.port) as client:
            client.until("disconnect", b"id 2")
        denied = events(rift, "connection_rejected")[-1]
        assert denied["connection_id"] == 2 and denied["message"] == "id 2"

    with worlds(binary, "limits = {max_connections = 1}") as (rift, _, _, _), NetworkClient(rift.port) as client:
        client.joined("lobby")

        def refused():
            with socket.create_connection(("127.0.0.1", rift.port), timeout=3) as conn:
                assert not conn.recv(1)

        for _ in range(25):
            refused()
        rift.sample("connections_rejected_total", 25)
        assert len(events(rift, "connection_rejected")) == 20
        time.sleep(1.05)
        refused()
        last = events(rift, "connection_rejected")[-1]
        assert last["suppressed"] == 5 and last["failure"] == "capacity_exhausted"

    # Explicit port allows testing the error-only threshold without looking
    # for the usual informational 'listening' line.
    with tempfile.TemporaryDirectory() as directory, bound_loopback() as lobby:
        path = Path(directory) / "rift.lua"
        port = unused_port()
        path.write_text(config({"lobby": lobby.getsockname()[1]}).replace("127.0.0.1:0", f"127.0.0.1:{port}", 1))
        proxy = subprocess.Popen([binary, "--config", path], cwd=directory, stderr=subprocess.PIPE,
                                 env=os.environ | {"RIFT_LOG_LEVEL": "error"})
        try:
            def joined():
                try:
                    with Client(port, 2) as client:
                        # The proxy has bound its listeners. Release the backend
                        # before Login Start so the dial gets a refusal.
                        lobby.close()
                        client.send(0, login_start("Alice", identity("Alice"), 774))
                        assert client.receive()[0] == 0  # Login Disconnect
                        return True
                except ConnectionRefusedError:
                    return False

            wait(joined, "proxy never started")
        finally:
            proxy.terminate()
            output = proxy.communicate(timeout=6)[1].decode().splitlines()
        assert all(line.startswith("{") for line in output), output
        failure, terminal = [json.loads(line) for line in output]
        assert failure["failure"] == "connect_error" and terminal["event"] == "connection_failed"
        assert failure["connection_id"] == terminal["connection_id"]


def validation(binary):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "rift.lua"
        for option, field in (("authentication={signed_chat='false'}", "signed_chat"),
                              ("network={server_permission='admin.*'}", "server_permission"),
                              ("network={server_permission=false}", "server_permission"),
                              ("network={commands={perms='true'}}", "perms"),
                              ("network={commands={lobbby=true}}", "network.commands"),
                              ("network={commands=false}", "network.commands")):
            path.write_text(config({"lobby": unused_port()}, option))
            result = subprocess.run([binary, "check", path], cwd=directory, capture_output=True, timeout=5)
            assert result.returncode == 1 and field.encode() in result.stderr, result


def acceptance_routes(binary):
    """Exercise both manual test routes without game downloads or a real account."""
    import manual_online as online
    import real_client
    from login import verifier
    from operations import servers
    from proxy import PROTOCOLS, Player, offline, online_login

    with tempfile.TemporaryDirectory() as raw, servers("lobby") as ((lobby,), _):
        directory = Path(raw)
        with real_client.test_route(binary, directory, lobby.port) as port:
            player = Player(port, "Headless", 774)
            try:
                assert player.where() == "lobby"
            finally:
                player.close()
        assert "joined backend lobby" in (directory / "rift.log").read_text()

    with servers("primary", "lobby", forwarding=True) as ((primary, lobby), _), verifier() as (url, seen, _):
        source = online.configuration(0, 0, primary.port, lobby.port)
        with patch.dict(os.environ, RIFT_TEST_SESSION_URL=url), running(binary, source) as rift:
            assert online.encryption_challenge(rift.port, 774)["should_authenticate"]
            (kind, body), client = online_login(rift.port, "Acceptance", 774, intent=3)
            with client:
                assert kind == 3 and seen == [("Acceptance", client.server_hash)]
                client.threshold = read_varint(io.BytesIO(body))
                assert client.receive() == (2, offline("Acceptance").bytes + string("Acceptance") + b"\0")
                player = Player.__new__(Player)
                player.protocol, player.ids, player.client = 774, PROTOCOLS[774], client
                client.send(3)
                player.configure()
                assert player.where() == "lobby"
                assert lobby.login_intents == [2]
                rift.sample("connections_active", 1)
                baseline = online.metrics(rift.metrics)
                online.assert_continuity(rift.metrics, baseline, "lobby")
                primary.refuse = "Test refusal"
                player.command("server primary")
                assert b"Test refusal" in player.message()
                wait(lambda: online.switch_failures(rift.log, "primary"), "missing switch failure")
                assert online.switch_failures(rift.log, "primary")[-1]["error_kind"] == "PermissionDenied"
                online.assert_continuity(rift.metrics, baseline, "lobby")
                primary.refuse = None
                player.command("server primary")
                player.moved()
                assert player.where() == "primary"
                online.assert_continuity(rift.metrics, baseline, "primary")
                assert primary.forwarded == lobby.forwarded and len(lobby.forwarded) == 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    exe = parser.parse_args().binary.resolve(strict=True)
    validation(exe)
    for is_command in (False, True):
        for enabled in (False, True):
            moderation(exe, is_command, enabled)
    moderation_reload(exe)
    moderation_matrix(exe)
    moderation_preflight(exe)
    moderation_recovery(exe)
    command_ownership(exe)
    check_choices(exe)
    incoming_transfer(exe)
    kick_notice(exe)
    switch_notices(exe)
    command_notices(exe)
    transfer(exe)
    diagnostics(exe)
    acceptance_routes(exe)
    print("ok: moderation, chain recovery, privileged transfer and structured diagnostics")
