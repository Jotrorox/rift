#!/usr/bin/env python3
"""Exercise replacement worlds, command trees and plugin channels on every wire version.

Uses independent scripted peers. No game downloads, account or Java runtime.
"""
import argparse
from contextlib import ExitStack
import io
from pathlib import Path
import random
import socket
import struct
import tempfile
import time
import uuid

from minecraft import (Client, PROTOCOLS, ROOT, client_settings, connection_options,
                       process, read_varint, string, unused_port, varint, wait_ready)
from network_wire import Backend, NetworkClient, identity, read_string

OVERWORLD = string("minecraft:overworld")
EMPTY_CODEC = b"\x0a\0\0\0"
DIMENSION = b"\x0a\0\0\1\0\1x\1\0"
SEED = struct.pack(">q", 12345)
FORGED = random.Random(42).randbytes(32000)
COMMANDS = """
local rift = require("rift")
local function echo(p) return p.args end
rift.command("choose", {run=echo, suggest={"red", "green", "blue"}})
rift.command("who", {run=echo, suggest="players"})
rift.command("visit", {run=echo, suggest="servers"})
local called = false
rift.command("secret", {run=echo, permission="example.secret", suggest=function(p)
  called = true
  return {p.name}
end})
rift.command("word", {run=echo, suggest=function(p)
  if called then return {} end
  if p.command == "word" and p.position == 2 and p.args == "to su" and p.word == "su" then
    return {"lobby", "survival"}
  end
  if p.position == 1 and (p.word == "e" or p.word == "") then return {"east", "west"} end
  return {}
end})
"""


def boss_id(protocol):
    if protocol == 47 or protocol >= 764:
        return None
    if 573 <= protocol <= 578 or 755 <= protocol <= 758:
        return 0x0d
    if 759 <= protocol <= 761:
        return 0x0a
    return 0x0b if protocol >= 762 else 0x0c


def title_id(protocol):
    if protocol <= 316:
        return 0x45
    if protocol <= 340:
        return 0x47 if protocol == 335 else 0x48
    if protocol <= 404:
        return 0x4b
    if protocol <= 754:
        return 0x50 if 573 <= protocol <= 578 else 0x4f
    if protocol <= 758:
        return 0x10
    return 0x0d if protocol <= 760 else 0x0c if protocol == 761 else 0x0e


def nether_codec(protocol):
    """Expected 1.16 dimension registry when crossing the 1.16.2 boundary."""
    assets = ROOT / "data" / "translation"
    if protocol < 751:
        return (assets / "nether_legacy.nbt").read_bytes(), OVERWORLD
    registry = (assets / "nether.nbt").read_bytes()
    # The first dimension is the overworld. Its "element" compound becomes
    # a named root in the spawn info, separate from the registry itself.
    field = b"\x0a\0\x07element"
    start = registry.index(field) + len(field)
    stop = registry.index(b"\0\x08\0\x04name", start)
    assert b"minecraft:overworld" in registry[:start] and registry[stop - 1] == 0
    return registry, b"\x0a\0\0" + registry[start:stop]


def world(protocol, entity, source=None, *, modern_mode=1):
    """Return a destination Join Game and its exact expected Respawn."""
    source = source or protocol
    # Neither 1.14 nor 26.4 sends the hashed seed that clients in between need.
    seed = bytes(8) if source < 573 <= protocol or source >= 778 else SEED
    join = struct.pack(">i", entity)
    if protocol < 735:
        # Hardcore + creative, difficulty where applicable, player limit.
        prefix = (b"\2" if protocol < 477 else b"") + (seed if protocol >= 573 else b"")
        join += b"\x09" + bytes(1 if protocol < 108 else 4) + prefix + b"\x14" + string("flat")
        join += (b"\2" if protocol >= 477 else b"") + b"\0" + (b"\1" if protocol >= 573 else b"")
        return join, bytes(4) + prefix + b"\1" + string("flat")
    if protocol < 764:
        modes = b"\x01\xff"
        initial = b"\0" + modes if protocol >= 751 else b"\x09\xff"
        registry = EMPTY_CODEC
        dimension = DIMENSION if 751 <= protocol <= 758 else OVERWORLD
        if 735 <= source <= 754 and (source < 751) != (protocol < 751):
            # The 1.16 fixture is hardcore, while 1.16.2 and later send a
            # separate false bit. Preserve the source server's setting.
            initial = b"\1" + modes if protocol >= 751 else modes
            registry, dimension = nether_codec(protocol)
        spawn = dimension + OVERWORLD + seed
        suffix = b""
        if protocol >= 759:
            suffix = b"\1" + string("minecraft:the_nether") + struct.pack(">q", 456)
        if protocol >= 763:
            suffix += b"\x0a"
        join += initial + b"\1" + OVERWORLD + registry
        join += spawn + b"\x14\2" + (b"\2" if protocol >= 757 else b"") + b"\0\1\0\1" + suffix
        return join, spawn + modes + b"\0\1\0" + suffix
    join += b"\0\1" + OVERWORLD + bytes([20, 2, 2, 0, 1, 0])
    join += (OVERWORLD if protocol < 766 else b"\0") + OVERWORLD
    if protocol >= 778:  # neither a seed nor a debug world
        join += bytes([modern_mode, 0, 1, 0, 0])
    else:
        join += seed + bytes([modern_mode, 0 if protocol == 777 else 255, 0, 1, 0, 0])
    join += b"\x3f" if protocol >= 768 else b""
    join += bytes((protocol >= 776) + (protocol >= 766))
    return join, None


def bungee_ids(protocol):
    if protocol < 767:
        serverbound = PROTOCOLS[protocol]["server_payload"]
    else:
        serverbound = (0x12 if protocol == 767 else 0x14 if protocol <= 770
                       else 0x15 if protocol <= 774 else 0x16)
    return (serverbound, "BungeeCord" if protocol < 393 else "bungeecord:main",
            "REGISTER" if protocol < 393 else "minecraft:register")


def settings_id(protocol):
    if protocol < 767:
        return PROTOCOLS[protocol]["settings"]
    return 10 if protocol == 767 else 12 if protocol <= 770 else 13 if protocol <= 774 else 14


def preferences(protocol, changed):
    settings = client_settings(protocol)
    if changed:
        settings = settings.replace(b"en_us", b"fr_fr")
    channel = string("minecraft:brand" if protocol >= 393 else "MC|Brand")
    return settings, channel + string("rift-updated" if changed else "rift-network-test")


def compression_probe(threshold):
    return string("rift:codec") + struct.pack(">i", threshold) + bytes(256 if threshold > 0 else 8)


def command_tree(protocol):
    # A nonzero root, an existing conflicting "server" literal, and a
    # redirect to the original literal must survive index-preserving edits.
    # Greedy text is a type of its own since 26.4, without a mode.
    parser = string("brigadier:string") + b"\2" if protocol < 759 else b"\5\2" if protocol < 778 else b"\x14"
    return (b"\5\5\0" + string("server") + b"\x01\1\2" + string("backend")
            + b"\x06\0" + string("value") + parser
            + b"\0\3\0\1\4\x09\0\0" + string("alias") + b"\3")


def check_tree(data, protocol):
    stream = io.BytesIO(data)
    count = read_varint(stream)
    nodes = []
    for _ in range(count):
        flags = stream.read(1)[0]
        children = [read_varint(stream) for _ in range(read_varint(stream))]
        redirect = read_varint(stream) if flags & 8 else None
        name = read_string(stream) if flags & 3 else None
        suggest = None
        if flags & 3 == 2:
            if protocol < 759:
                assert read_string(stream) == "brigadier:string"
            else:
                assert read_varint(stream) == (5 if protocol < 778 else 20)
            if protocol < 778:
                assert read_varint(stream) == 2
            if flags & 16:
                # A registry of suggestions: the server's come first.
                suggest = (read_string(stream) if protocol < 778
                           else ("minecraft:ask_server",)[read_varint(stream)])
        nodes.append((flags, name, children, redirect, suggest))
    root = read_varint(stream)
    assert root == 3 and not stream.read(), (root, stream.tell(), len(data))
    assert nodes[0][1] == "server" and nodes[4][3] == 0
    children = nodes[root][2]
    assert 0 not in children and 1 in children and 4 in children
    names = [nodes[i][1] for i in children]
    assert len(set(names)) == len(names)
    assert not set(names).intersection({"perms", "rp"}), names
    assert {"server", "hub", "lobby", "queue", "backend", "alias",
            "choose", "who", "visit", "secret", "word"} <= set(names), names
    for name in ("server", "queue", "choose", "who", "visit", "secret", "word"):
        argument = nodes[nodes[children[names.index(name)]][2][0]]
        assert argument[4] == ("minecraft:ask_server" if protocol >= 761 else None)


class WorldBackend(Backend):
    expected_protocol = None

    def run(self, record):
        peer = Client.__new__(Client)
        peer.socket = record["socket"]
        peer.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        peer.reader = peer.socket.makefile("rb")
        peer.threshold = None
        peer.compressed_packets = peer.sent_compressed_packets = 0
        peer.deadline = time.monotonic() + 30
        try:
            self.world_session(peer, record)
        except (EOFError, OSError):
            pass
        except Exception as error:
            self.errors.append(error)
        finally:
            peer.reader.close()
            peer.socket.close()

    def world_session(self, peer, record):
        packet, body = peer.receive()
        assert packet == 0
        protocol = read_varint(io.BytesIO(body))
        if self.expected_protocol is not None:
            assert protocol == self.expected_protocol, (protocol, self.expected_protocol)
        ids = PROTOCOLS[protocol]
        packet, body = peer.receive()
        assert packet == 0
        name = record["name"] = read_string(io.BytesIO(body))
        if self.threshold >= 0:
            peer.send(3, varint(self.threshold))
            peer.threshold = self.threshold
        value = identity(name)
        login = string(str(value)) if protocol < 735 else value.bytes
        login += string(name) + (b"\0" if protocol >= 759 else b"")
        if protocol >= 776:
            login += uuid.UUID(int=42).bytes
        login += connection_options(protocol, peer.threshold)
        if protocol in (766, 767):
            login += b"\0"
        peer.send(2, login)
        payload, channel, registration = bungee_ids(protocol)
        previous = sum(r["name"] == name for r in self.connections) > 1
        changed = self.name != "lobby" or previous
        settings, brand = preferences(protocol, changed)
        if protocol >= 764:
            assert peer.receive() == (3, b"")
            finish, plugin = (3, 2) if protocol >= 766 else (2, 1)
            for alias in ("BungeeCord", "bungeecord:main"):
                peer.send(plugin - 1, string(alias) + b"\0\x09GetServer")
            peer.send(plugin - 1, string("rift:configuration"))
            peer.send(finish)
            while (packet := peer.receive()) != (finish, b""):
                if packet[0] == 0:
                    record["settings"].append(packet[1])
                elif packet[0] == plugin:
                    assert not any(packet[1].startswith(string(alias))
                                   for alias in ("BungeeCord", "bungeecord:main"))
                    if packet[1] == brand:
                        record["brands"].append(packet[1])
        join, _ = world(protocol, self.entity_id)
        if self.name == "broken":
            peer.send(ids["join"], join[:-1])
            return
        if protocol < 764 and self.name == "survival":
            if protocol == 47:
                # The destination may negotiate compression between Login
                # Success and Join Game, while the old world is still live.
                peer.send(0x46, varint(0))
                peer.threshold = 0
            # A staging connection must neither process this request nor
            # expose it to the player before the destination is committed.
            peer.send(ids["payload"], string(channel) + b"\0\x09GetServer")
        peer.send(ids["join"], join)
        if (boss := boss_id(protocol)) is not None:
            for number in (self.entity_id, 42):
                peer.send(boss, uuid.UUID(int=number).bytes + b"\0" + string('{"text":"Boss"}')
                          + struct.pack(">f", 1.0) + b"\1\0\0")
            peer.send(boss, uuid.UUID(int=42).bytes + b"\1")
        if ids["commands"] >= 0:
            peer.send(ids["commands"], command_tree(protocol))
        # Ask the proxy over the backend connection. This also establishes
        # wire ordering for registration, settings and brand replay.
        query = b"\0\x09GetServer"
        peer.send(ids["payload"], string(channel) + query)
        registered = replied = False
        while not (registered and replied and record["settings"] and record["brands"]):
            packet, data = peer.receive()
            if packet == payload:
                assert data != string("rift:old-world")
                if data == string(registration) + channel.encode():
                    registered = True
                elif data == string(channel) + query + struct.pack(">H", len(self.name)) + self.name.encode():
                    replied = True
                elif data == brand:
                    record["brands"].append(data)
            elif packet == ids.get("settings"):
                record["settings"].append(data)
        assert record["settings"] == [settings] and record["brands"] == [brand]
        peer.send(ids["payload"], string("rift:joined") + string(self.name))
        while True:
            packet, data = peer.receive()
            if packet != payload:
                continue
            assert data != string("rift:old-world")
            assert not any(data.startswith(string(alias)) for alias in ("BungeeCord", "bungeecord:main")), "client spoke as proxy"
            if data == string("rift:probe"):
                peer.send(ids["payload"], data + string(self.name))
            if protocol == 47 and data == string("rift:compression"):
                # Set Compression is also a play packet on 1.8. The next
                # frame in each direction uses the new backend threshold.
                for threshold in (0, -1, 128):
                    peer.send(0x46, varint(threshold & 0xFFFFFFFF))
                    peer.threshold = threshold if threshold >= 0 else None
                    token = compression_probe(threshold)
                    peer.send(ids["payload"], token)
                    count = peer.compressed_packets
                    assert peer.receive() == (payload, token)
                    assert peer.compressed_packets - count == (threshold != -1)
            if data == string("rift:bundle"):
                peer.send(0)
                peer.send(ids["payload"], data)
            if data == string("rift:crash"):
                return


class WorldClient(NetworkClient):
    def __init__(self, port, protocol, destination=None):
        super().__init__(port, name=f"Player{protocol}X", chat=False, protocol=protocol)
        self.destination = destination or protocol
        self.trees = 0
        self.respawns = 0
        self.bars = set()
        self.titles = self.barriers = 0
        self.bundled = False
        self.configured = 0
        self.read_timeout = 4

    def expected_world(self):
        entity = self.joins[-1]
        source = self.destination if entity == 22 else self.protocol
        return world(self.protocol, entity, source)

    def send(self, packet_id, body=b""):
        if (getattr(self, "phase", None) == "play" and self.protocol >= 764
                and packet_id == self.packets["configuration_ack"] and self.transitions == 1):
            settings, brand = preferences(self.protocol, True)
            super().send(settings_id(self.protocol), settings)
            super().send(bungee_ids(self.protocol)[0], brand)
        if (getattr(self, "phase", None) == "play" and self.protocol < 764
                and packet_id == self.packets["keepalive_reply"] and self.joins):
            # A stale frame and incorrect echo must be drained before this
            # reply opens the replacement connection to fresh play traffic.
            super().send(self.packets["server_payload"], string("rift:old-world"))
            super().send(packet_id, bytes([body[0] ^ 1]) + body[1:])
            if not self.barriers:
                # The last update before the echo replaces the cached value
                # on this switch and every later switch, exactly once.
                settings, brand = preferences(self.protocol, True)
                super().send(settings_id(self.protocol), settings)
                super().send(self.packets["server_payload"], brand)
            self.barriers += 1
        super().send(packet_id, body)

    def next_packet(self):
        before = self.phase
        event, value = super().next_packet()
        if event == "packet" and before == "configuration":
            packet, body = value
            plugin = 2 if self.protocol >= 766 else 1
            if packet == plugin - 1:
                assert body == string("rift:configuration")
                for alias in ("BungeeCord", "bungeecord:main"):
                    self.send(plugin, string(alias) + FORGED)
                self.configured += 1
        if event == "packet" and before == "play":
            packet, body = value
            if self.protocol >= 762 and packet == 0:
                self.bundled = not self.bundled
            if packet == self.packets["start_configuration"]:
                assert not self.bundled
            if packet == boss_id(self.protocol):
                if body[16] == 0:
                    self.bars.add(body[:16])
                else:
                    assert body[16:] == b"\1"
                    self.bars.remove(body[:16])
            if self.protocol < 764 and packet == title_id(self.protocol):
                assert body == bytes([1 if self.protocol >= 755 else 5 if self.protocol >= 315 else 4])
                self.titles += 1
            if packet == self.packets["commands"]:
                check_tree(body, self.protocol)
                self.trees += 1
            if packet == self.packets["join"]:
                assert not self.bundled and not self.bars
                join, _ = self.expected_world()
                if self.protocol < 735 and len(self.joins) > 1:
                    width = 1 if self.protocol < 108 else 4
                    join = join[:5] + b"\xff" * width + join[5 + width:]
                assert body == join, (self.protocol, body[:100], join[:100])
            if self.protocol < 764 and packet == self.packets["respawn"]:
                assert body == self.expected_world()[1]
                self.respawns += 1
        return event, value

    def joined(self, name):
        super().joined(name)
        assert self.trees == (len(self.joins) if self.protocol >= 393 else 0)
        assert self.respawns == (len(self.joins) - 1 if self.protocol < 764 else 0)
        assert self.titles == self.barriers == self.respawns
        if boss_id(self.protocol) is not None:
            assert self.bars == {uuid.UUID(int=self.joins[-1]).bytes}
        assert self.pack_pops == (len(self.joins) - 1 if self.protocol >= 765 else 0)
        assert self.configured == (len(self.joins) if self.protocol >= 764 else 0)
        packet = bungee_ids(self.protocol)[0]
        for alias in ("BungeeCord", "bungeecord:main"):
            self.send(packet, string(alias) + FORGED)
        if self.protocol == 47:
            self.send(packet, string("rift:compression"))
            for threshold in (0, -1, 128):
                token = compression_probe(threshold)
                event = self.next_packet()
                assert event == ("payload", token), ("frontend compression changed", event)
                self.send(packet, token)
        self.send(packet, string("rift:probe"))
        assert self.until("payload") == string("rift:probe") + string(name)

    def open_bundle(self):
        if self.protocol >= 762:
            self.send(bungee_ids(self.protocol)[0], string("rift:bundle"))
            self.until("payload", string("rift:bundle"))
            assert self.bundled

    def suggestions(self):
        protocol = self.protocol
        if protocol < 761:
            return
        request = settings_id(protocol) + 1
        response = 13 if protocol == 761 else 16 if 764 <= protocol <= 769 or protocol >= 778 else 15
        # Another client can still be leaving the previous session when
        # we arrive. Request a unique, case-insensitive partial match.
        for text, value in (("/server su", "survival"), ("/queue l", "leave"),
                            (f"/who player{protocol}", self.name), ("/visit su", "survival"),
                            ("/choose 🚀 Gr", "green"), ("/secret p", None),
                            ("/word to su", "survival"), ("word e", "east"), ("/word x", None),
                            ("/word ", ("east", "west"))):
            self.send(request, varint(654) + string(text))
            packet, data = self.receive()
            before, _, prefix = text.rpartition(" ")
            start = len((before + " ").encode("utf-16-le")) // 2
            words = value if isinstance(value, tuple) else (() if value is None else (value,))
            expected = varint(654) + bytes([start, len(prefix), len(words)])
            for word in words:
                expected += string(word) + b"\0"
            assert packet == response and data == expected, (text, packet, data, expected)


def check(binary, protocols, backend_protocol=None):
    with ExitStack() as stack:
        backends = {}
        for name, entity, threshold in (("lobby", 11, 256), ("survival", 22, -1), ("broken", 33, 0)):
            backends[name] = WorldBackend(name, entity, threshold=threshold)
            stack.callback(backends[name].close)
        directory = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="rift-world-")))
        port = unused_port()
        backends["survival"].expected_protocol = backend_protocol
        addresses = []
        for key, backend in backends.items():
            spec = f"'127.0.0.1:{backend.port}'"
            if backend.expected_protocol:
                spec = f"{{address={spec},version={backend.expected_protocol}}}"
            addresses.append(f"{key}={spec}")
        config = directory / "rift.lua"
        config.write_text(COMMANDS + "return {authentication={allow_offline_hooks=true},listeners={public='127.0.0.1:" + str(port)
                          + "'},backends={" + ",".join(addresses) + "},routes={public='lobby'},"
                          + "translation={enabled=true,detect=false},"
                          + "network={hubs={'lobby'},bungeecord=true,commands={lobby=true,queue=true}}}")
        log = directory / "rift.log"
        proxy = stack.enter_context(process([str(binary), "--config", str(config)], directory, "rift.log"))
        wait_ready(proxy, lambda: "rift: listening on" in log.read_text(), log)
        for protocol in protocols:
            try:
                with WorldClient(port, protocol, backend_protocol) as client:
                    client.joined("lobby")
                    client.suggestions()
                    if protocol < 764:
                        client.command("server broken")
                        client.until("message")
                        assert client.joins == [11], "malformed world changed the client"
                    client.open_bundle()
                    client.command("server survival")
                    client.joined("survival")
                    client.command("hub")
                    client.joined("lobby")
                    client.command("server survival")
                    client.joined("survival")
                    client.send(bungee_ids(protocol)[0], string("rift:crash"))
                    client.joined("lobby")
                    assert client.joins == [11, 22, 11, 22, 11]
            except BaseException:
                print(f"Protocol {protocol} to {backend_protocol or protocol} failed\n{log.read_text()[-2000:]}")
                raise
            assert proxy.poll() is None


def translated(binary):
    from translate_wire import CLASSIC, MODERN

    count = 0
    for family in CLASSIC + MODERN:
        for server in family:
            clients = tuple(version for version in family if version != server)
            check(binary, clients, server)
            count += len(clients)
    print(f"PASS: {count} directed translated pairs, same-version lobby and translated survival")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "rift")
    parser.add_argument("--protocol", type=int, action="append", choices=PROTOCOLS)
    parser.add_argument("--backend-protocol", type=int, choices=PROTOCOLS,
                        help="force a translated survival backend for the chosen client protocol(s)")
    parser.add_argument("--translated", action="store_true",
                        help="exercise transfers in both directions within each tested version family")
    args = parser.parse_args()
    if args.backend_protocol and not args.protocol:
        parser.error("--backend-protocol needs at least one --protocol")
    if args.translated:
        if args.protocol:
            parser.error("--translated selects the version families automatically")
        translated(args.binary.resolve())
    else:
        selected = args.protocol or tuple(PROTOCOLS)
        check(args.binary.resolve(), selected, args.backend_protocol)
        print(f"PASS: {len(selected)} protocols, command trees, completions, Bungee, "
              "large client messages, switch rollback, stale traffic, boss bars, bundles, "
              "resource packs, /hub and crash recovery")
