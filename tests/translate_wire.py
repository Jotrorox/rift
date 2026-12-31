#!/usr/bin/env python3
"""Exercise the built proxy over TCP, with independent protocol peers.

    python3 tests/translate_wire.py --binary ./rift

No server downloads, Java runtime or credentials required.
"""
import argparse
import contextlib
import io
import json
from pathlib import Path
import struct
import threading
import time

from minecraft import Client, PROTOCOLS, connection_options, login_start, read_varint, status, string, varint
from network_gyr import world
from proxy import Backend, offline, proxy


def disc(version):
    # Music Disc Mall moves between each of these releases.
    return varint({769: 1227, 770: 1238, 771: 1256, 772: 1257, 773: 1305, 774: 1317, 775: 1318, 776: 1348, 777: 1469,
                   778: 1495, 779: 1495}[version])


def stack(version):
    return b"\1" + disc(version) + b"\0\0"


def tags(version):
    # Exercise packet conversion beyond the proxy's 1 KiB command peek.
    count = 2048
    item = disc(version)
    return (b"\1" + string("minecraft:item") + b"\1" + string("minecraft:test")
            + varint(count) + item * count)


def creative(version):
    payload = bytes(range(256)) * 20
    # custom_data as an NBT byte array, then two nested items. Components
    # on a creative inventory stack have independent length prefixes.
    blob = b"\7" + struct.pack(">i", len(payload)) + payload
    if version >= 775:
        nested = b"\2" + (b"\1" + disc(version) + b"\1\0\0") * 2
    else:
        nested = b"\2" + stack(version) * 2
    if version == 769:
        return b"\0\x24\1" + disc(version) + b"\2\0\0" + blob + varint(62) + nested
    return (b"\0\x24\1" + disc(version) + b"\2\0\0"
            + varint(len(blob)) + blob + varint(78 if version >= 778 else 77 if version == 777 else 75 if version >= 775 else 73 if version == 774 else 66)
            + varint(len(nested)) + nested)


def emerald(version):
    return {393: b"\2\xb1\1\0", 401: b"\2\xb6\1\0", 404: b"\1\xb6\5\1\0"}[version]


def merchant(version):
    return b"\0\0\1\0\1" + (b"\0" if version >= 490 else b"")


def villager_data(version):
    index = 15 if version == 477 else 16 if version < 573 else 17
    return bytes([index, 16, 1, 2, 3, 255])


def villager(version, combined):
    kind = 84 if version < 573 else 85
    data = villager_data(version) if combined else b"\xff" if version < 573 else b""
    return b"\x2a" + bytes(16) + varint(kind) + bytes(33) + data


def villager_item(version):
    return b"\x01" + varint(759 if version < 573 else 760) + b"\x01\0"


def nether_item(version):
    return b"\x01" + varint(826 if version < 751 else 827) + b"\x01\0"


def cursor_stack():
    # A named NBT item that spans two retained pages.
    data = bytes(range(256)) * 20
    return b"\1\1\1\x0a\0\0\7\0\1x" + struct.pack(">i", len(data)) + data + b"\0"


def recipe_book(version):
    settings = b"\1\0\0\1" + (bytes(4) if version >= 751 else b"")
    return (54 if version < 751 else 53, b"\0" + settings + b"\0\0")


def effect(version):
    return b"\1" + (b"\x80" if version == 757 else varint(128)) + b"\1\x0a\1"


def marker(version, name):
    return PROTOCOLS[version]["payload"], string("rift:fixture") + name.encode()


class VersionedBackend(Backend):
    def __init__(self, version, name="lobby", threshold=128):
        self.version = version
        self.probes = []
        self.unversioned = False
        self.logins = []
        self.conduct = None
        self.visitor = version
        super().__init__(name, threshold)

    def session(self, sock):
        with Client.__new__(Client) as peer:
            peer.socket = sock
            peer.reader = sock.makefile("rb")
            peer.threshold = None
            peer.compressed_packets = peer.sent_compressed_packets = 0
            peer.deadline = time.monotonic() + 15
            pid, payload = peer.receive()
            assert pid == 0
            stream = io.BytesIO(payload)
            protocol = read_varint(stream)
            stream.read(read_varint(stream) + 2)
            state = read_varint(stream)
            assert not stream.read()
            if state == 1:
                self.probes.append(protocol)
                assert peer.receive() == (0, b"")
                if self.unversioned:
                    peer.send(0, string('{"description":"No protocol supplied"}'))
                    return
                peer.send(0, string(json.dumps({
                    "version": {"name": self.name, "protocol": self.version},
                    "description": "Unmodified description",
                })))
                peer.send(*peer.receive())
                return

            self.logins.append(protocol)
            assert state == 2 and protocol == self.version, (state, protocol, self.version)
            pid, payload = peer.receive()
            stream = io.BytesIO(payload)
            name = stream.read(read_varint(stream)).decode()
            identity = offline(name)
            assert pid == 0 and payload == login_start(name, identity, protocol)
            if self.threshold >= 0:
                peer.send(3, varint(self.threshold))
                peer.threshold = self.threshold
            profile = string(str(identity)) if protocol < 735 else identity.bytes
            login = profile + string(name) + (b"\0" if protocol >= 759 else b"")
            if protocol >= 776:
                login += bytes(range(16))
            login += connection_options(protocol, peer.threshold)
            peer.send(2, login)
            if protocol >= 764:
                assert peer.receive() == (3, b"")
                if self.conduct is not None:
                    peer.send(20 if protocol >= 777 else 19, string("Server rules"))
                    try:
                        self.response = peer.receive()
                    except (EOFError, ConnectionResetError):
                        self.response = None
                    finally:
                        self.conduct.set()
                    return
                peer.send(7, biome(protocol))
                peer.send(14 if protocol >= 777 else 13, tags(protocol))
                peer.send(3)
                while (reply := peer.receive()) != (3, b""):
                    assert reply[0] == 0, reply
                # The mining animation below is specific to survival mode.
                peer.send(PROTOCOLS[protocol]["join"], world(protocol, 42, modern_mode=0)[0])
                peer.send(*warning(protocol))
                peer.send(*motion(protocol))
                peer.send(19 if protocol == 769 or protocol >= 778 else 18, b"\0\0\2" + stack(protocol) * 2 + b"\0")
                assert peer.receive() == creative_packet(protocol)
                if (self.visitor >= 775) != (protocol >= 775):
                    peer.send(*world_time(protocol))
                    for expected in interactions(protocol):
                        assert peer.receive() == expected
                if self.visitor >= 777 and 775 <= protocol < 777:
                    assert peer.receive() == (41, b"\0" + DIG_TARGET + b"\1\0")
                    for _ in range(4):
                        assert peer.receive() == (13, b"")
                    assert peer.receive() == (41, b"\2" + DIG_TARGET + b"\4\1")
                nonce = struct.pack(">q", 0x1122334455667788)
                peer.send(PROTOCOLS[protocol]["keepalive"], nonce)
                assert peer.receive() == (PROTOCOLS[protocol]["keepalive_reply"], nonce)
            elif protocol == 340:
                value = struct.pack(">q", 0x7FFFFEEE12345678)
                peer.send(31, value)
                assert peer.receive() == (11, value)
                peer.send(44, b"\0" * 9)
            elif protocol in (335, 338):
                value = varint(0xFFFFFFFE)
                peer.send(31, value)
                assert peer.receive() == (PROTOCOLS[protocol]["keepalive_reply"], value)
                peer.send(43 if protocol == 335 else 44, b"\0" * 9)
            elif protocol in (393, 401, 404):
                peer.send(21, b"\1\0\1" + emerald(protocol))
                assert peer.receive() == (36, b"\0\x24" + emerald(protocol))
            elif 477 <= protocol <= 578:
                peer.send(3, villager(protocol, protocol < 573))
                if protocol >= 573:
                    peer.send(68, b"\x2a" + villager_data(protocol))
                peer.send(39 if protocol < 573 else 40, merchant(protocol))
                peer.send(20 if protocol < 573 else 21, b"\1\0\1" + villager_item(protocol))
                assert peer.receive() == (38, b"\0\x24" + villager_item(protocol))
                if protocol >= 573 and self.visitor < 573:
                    peer.send(31, b"\x0b" + struct.pack(">f", 1.0))
                    peer.send(73, bytes(9))
                    assert peer.receive() == (4, b"\0")
            elif 735 <= protocol <= 754:
                peer.send(*recipe_book(protocol))
                peer.send(20 if protocol < 751 else 19, b"\1\0\1" + nether_item(protocol))
                assert peer.receive() == (39 if protocol < 751 else 40, b"\0\x24" + nether_item(protocol))
                peer.send(63, b"\5")
                assert peer.receive() == (12, b"\0\0" + (b"\5" if protocol == 754 else b"\0"))
            elif protocol == 755:
                peer.send(58, b"\x17")
                peer.send(20, b"\0\0\1\0")
                assert peer.receive() == (8, b"\0\0\1\0\0\0\0")
                peer.send(22, b"\xff\xff\xff" + cursor_stack())
                peer.send(20, b"\0\0\1\0")
                peer.send(22, b"\xff\xff\xff\0")
            elif protocol == 756:
                peer.send(58, b"\3\x17\x18\x19")
                peer.send(20, b"\0\7\1\0\0")
                assert peer.receive() == (8, b"\0\7\0\1\0\0\0\0")
            elif protocol in (757, 758):
                peer.send(101, effect(protocol))
            self.players.append(name)
            peer.send(*marker(protocol, self.name))
            peer.receive()


@contextlib.contextmanager
def network(binary, *servers, detect=False, enabled=True, clients=None, overrides=None,
            fallback=False, commands=False):
    entries = []
    for server in servers:
        declare = "" if detect else f", version = {server.version}"
        if server.version == 772 and not detect:
            declare = ', version = "1.21.8"'
        if overrides and server.name in overrides:
            declare += f", translation = {overrides[server.name]}"
        entries.append(f'{server.name} = {{ address = "127.0.0.1:{server.port}"{declare} }}')
    selectors = "" if clients is None else f", clients = {clients}"
    names = ", ".join(repr(server.name) for server in servers)
    settings = [f"initial = {{ {names} }}"] if fallback else []
    if commands:
        settings.append("commands = { server = true }")
    settings = f"network = {{ {', '.join(settings)} }}," if settings else ""
    config = f"""
    return {{
        server_list = false,
        listeners = {{ public = "127.0.0.1:0" }},
        backends = {{ {", ".join(entries)} }},
        routes = {{ public = "{servers[0].name}" }},
        translation = {{ enabled = {str(enabled).lower()}, detect = {str(detect).lower()}{selectors} }},
        {settings}
    }}
    """
    try:
        with proxy(binary, config) as (port, log):
            try:
                yield port
            except Exception:
                print(log())
                raise
    finally:
        for server in servers:
            server.close()
            if server.errors:
                raise server.errors[0]


def join(client, protocol, name):
    client.send(0, login_start(name, offline(name), protocol))
    pid, body = client.receive()
    if pid == 3:
        client.threshold = read_varint(io.BytesIO(body))
        pid, body = client.receive()
    assert pid == 2, (pid, body)
    if protocol >= 775:
        expected = offline(name).bytes + string(name) + b"\0"
        if protocol == 775:
            assert body == expected
        else:
            options = connection_options(protocol, client.threshold)
            body, rest = body[:len(expected) + 16], body[len(expected) + 16:]
            assert len(body) == len(expected) + 16 and body[:-16] == expected and rest == options
            session_id = body[-16:]
            assert session_id == bytes(range(16)) or (
                session_id[6] >> 4 == 4 and session_id[8] >> 6 == 2
            )
    if protocol >= 764:
        client.send(3)


def biome(protocol):
    def nbt_string(name):
        return struct.pack(">H", len(name)) + name.encode()

    fields = b"\x0a" + nbt_string("effects")
    if protocol < 774:
        fields += b"\x03" + nbt_string("water_color") + b"\0\x12\x34\x56"
        fields += b"\x03" + nbt_string("sky_color") + b"\0\xab\xcd\xef"
    else:
        fields += b"\x08" + nbt_string("water_color") + nbt_string("#123456")
        fields += b"\0\x0a" + nbt_string("attributes")
        fields += b"\x08" + nbt_string("minecraft:visual/sky_color") + nbt_string("#abcdef")
    return (string("minecraft:worldgen/biome") + b"\x01" + string("minecraft:warm_ocean")
            + b"\x01\x0a" + fields + b"\0\0")


def warning(protocol):
    packet = 94 if protocol >= 778 else 93 if protocol == 777 else 91 if protocol >= 775 else 89 if protocol >= 773 else 85 if protocol == 769 else 84
    return packet, varint(300 if protocol >= 774 else 15)


def creative_packet(protocol):
    return (57 if protocol >= 777 else 56 if protocol >= 775 else 54 if protocol <= 770 else 55), creative(protocol)


def motion(protocol):
    # Shared-scale packed movement replaced signed shorts in 1.21.9.
    if protocol < 773:
        return (95 if protocol == 769 else 94), b"\x2a" + struct.pack(">hhh", 8000, -8000, 4000)
    return (104 if protocol >= 778 else 103 if protocol == 777 else 101 if protocol >= 775 else 99), b"\x2a" + bytes.fromhex("f1ffbffe0003")


def world_time(protocol):
    game, day = 0x1030050902, 5000
    if protocol < 775:
        packet = 107 if protocol == 769 else 106 if protocol <= 772 else 111
        return packet, struct.pack(">qq?", game, day, True)
    clocks = b"".join(varint(clock) + varint(day) + struct.pack(">ff", 0, 1)
                      for clock in (0, 1))
    return (116 if protocol >= 778 else 115 if protocol == 777 else 113), struct.pack(">q", game) + b"\2" + clocks


def interactions(protocol):
    # Right click with the off-hand at (1, 0, -1) and then attack.
    # A missing or duplicate interaction changes the following packet.
    if protocol >= 775:
        return [(26, bytes.fromhex("2a 01 f1ff0000ffff 00")), (1, b"\x2a")]
    packet = 24 if protocol <= 770 else 25
    return [(packet, b"\x2a\2" + struct.pack(">fff", 1, 0, -1) + b"\1\0"),
            (packet, b"\x2a\0\1\0"), (packet, b"\x2a\1\0")]


DIG_TARGET = struct.pack(">q", 0x1112223334445556)


def play_modern(client, version, backend, switched=False):
    if switched:
        assert client.receive() == (8, b"\0")
    pid, registry = client.receive()
    assert pid == 7 and registry.startswith(string("minecraft:worldgen/biome"))
    if version < 774:
        assert b"\0\xab\xcd\xef" in registry and b"\0\x12\x34\x56" in registry
        assert b"attributes" not in registry
    else:
        assert b"minecraft:visual/sky_color" in registry and b"#abcdef" in registry and b"#123456" in registry
    if backend.version <= 775 < version:
        assert b"minecraft:sulfur_caves" in registry
    if backend.version < 777 <= version:
        assert b"minecraft:dappled_forest" in registry
    if backend.version == 769 and version > 769:
        for name in ("cat_variant", "chicken_variant", "cow_variant", "frog_variant",
                     "pig_variant", "wolf_sound_variant", "test_environment", "test_instance"):
            pid, registry = client.receive()
            assert pid == 7 and registry.startswith(string("minecraft:" + name)), (name, pid, registry[:80])
    if backend.version <= 770 and version > 770:
        pid, registry = client.receive()
        assert pid == 7 and registry.startswith(string("minecraft:dialog"))
        assert b"minecraft:custom_options" in registry
    if backend.version < 774 <= version:
        pid, registry = client.receive()
        assert pid == 7 and registry.startswith(string("minecraft:timeline"))
        assert b"minecraft:visual/sun_angle" in registry
        pid, registry = client.receive()
        assert pid == 7 and registry.startswith(string("minecraft:zombie_nautilus_variant"))
    if backend.version < 775 <= version:
        for name in ("cat_sound_variant", "chicken_sound_variant", "cow_sound_variant", "pig_sound_variant", "world_clock"):
            pid, registry = client.receive()
            assert pid == 7 and registry.startswith(string("minecraft:" + name)), (name, pid, registry[:80])
    if backend.version < 777 <= version:
        for name in ("worldgen/block_state_provider", "block_transformer", "decorated_pot_pattern"):
            pid, registry = client.receive()
            assert pid == 7 and registry.startswith(string("minecraft:" + name))
    if backend.version < 778 <= version:
        for name in ("block_sound_set", "dispense_behavior"):
            pid, registry = client.receive()
            assert pid == 7 and registry.startswith(string("minecraft:" + name)), (name, pid, registry[:80])
    pid, data = client.receive()
    assert pid == (14 if version >= 777 else 13)
    stream = io.BytesIO(data)
    categories = {}
    for _ in range(read_varint(stream)):
        key = stream.read(read_varint(stream))
        entries = {}
        for _ in range(read_varint(stream)):
            tag = stream.read(read_varint(stream))
            entries[tag] = [read_varint(stream) for _ in range(read_varint(stream))]
        categories[key] = entries
    assert not stream.read()
    items = categories[b"minecraft:item"]
    assert items[b"minecraft:test"] == [read_varint(io.BytesIO(disc(version)))] * 2048
    if backend.version <= 770 and version > 770:
        assert categories[b"minecraft:dialog"][b"minecraft:quick_actions"] == []
    if backend.version < 775 <= version:
        assert len(items[b"minecraft:dyes"]) == 16
        assert categories[b"minecraft:potion"][b"minecraft:tradeable"]
    if version < 775 <= backend.version:
        assert items[b"minecraft:dyeable"]
    if backend.version <= 775 and version == 776:
        assert items[b"minecraft:sulfur_cube_food"] == [1059]
        assert len(items[b"minecraft:sulfur_cube_swallowable"]) == 334
    if backend.version < 773 and version >= 773:
        assert len(items[b"minecraft:wooden_shelves"]) == 12
    if backend.version < 774 <= version:
        assert categories[b"minecraft:timeline"][b"minecraft:in_overworld"] == [3, 0, 2, 1]
        assert items[b"minecraft:spears"]
    if version < 774 <= backend.version:
        assert items[b"minecraft:enchantable/sword"]
        assert b"minecraft:timeline" not in categories
    assert client.receive() == (3, b"")
    client.send(3)
    packet, data = client.receive()
    assert packet == PROTOCOLS[version]["join"] and data[:4] == struct.pack(">i", 42), (version, packet, data[:16])
    assert client.receive() == warning(version)
    assert client.receive() == motion(version)
    if version == 774 and backend.version < 774:
        client.send(40, b"\x07" + bytes(10))  # Spear stab has no older server action.
    assert client.receive() == (19 if version == 769 or version >= 778 else 18, b"\0\0\2" + stack(version) * 2 + b"\0")
    client.send(*creative_packet(version))
    if (version >= 775) != (backend.version >= 775):
        assert client.receive() == world_time(version)
        for action in interactions(version):
            client.send(*action)
    if version >= 777 and 775 <= backend.version < 777:
        client.send(41, b"\0" + DIG_TARGET + b"\1\0")
        client.send(41, b"\1" + DIG_TARGET + b"\4\0")
        for tick in range(4):
            client.send(13)
            event = 2020 if tick == 3 else 2019
            assert client.receive() == (48 if version >= 778 else 47, struct.pack(">i", event) + DIG_TARGET + struct.pack(">i?", 4, False))
        client.send(41, b"\3" + DIG_TARGET + b"\4\1")
    pid, nonce = client.receive()
    assert pid == PROTOCOLS[version]["keepalive"]
    assert nonce == struct.pack(">q", 0x1122334455667788)
    client.send(PROTOCOLS[version]["keepalive_reply"], nonce)
    assert client.receive() == marker(version, backend.name)


def modern(binary):
    for version, server in ((v, t) for family in MODERN for v in family for t in family if v != t):
        lobby = VersionedBackend(server)
        lobby.visitor = version
        games = VersionedBackend(version, "games", -1)
        with network(binary, lobby, games) as port:
            with Client(port, 2, version) as client:
                join(client, version, "Traveller")
                play_modern(client, version, lobby)
                for target in (games, lobby):
                    client.send(PROTOCOLS[version]["command"], string("server " + target.name))
                    assert client.receive() == (PROTOCOLS[version]["start_configuration"], b"")
                    client.send(PROTOCOLS[version]["configuration_ack"])
                    play_modern(client, version, target, switched=True)
                assert client.compressed_packets >= 3
                assert client.sent_compressed_packets >= 3
        assert lobby.logins == [server, server] and games.logins == [version]
        assert not lobby.probes and not games.probes


def advertised(binary):
    server = VersionedBackend(771)
    with network(binary, server) as port:
        for version in (771, 772, 47):
            result = status(port, version)
            assert result["version"] == {"name": "lobby", "protocol": 771 if version == 47 else version}
            assert result["description"] == "Unmodified description"


def detection(binary):
    server = VersionedBackend(771)
    with network(binary, server, detect=True) as port:
        for i in range(2):
            with Client(port, 2, 772) as client:
                join(client, 772, f"Detected{i}")
                play_modern(client, 772, server)
        assert server.probes == [772], server.probes
        assert server.logins == [771, 771]
        with Client(port, 2, 771) as client:
            join(client, 771, "Native")
            play_modern(client, 771, server)
        assert server.probes == [772, 771], server.probes

    # A missing version falls back to native login. Cache that probe failure
    # separately so repeated logins do not each issue another status request.
    server = VersionedBackend(771)
    server.unversioned = True
    with network(binary, server, detect=True) as port:
        for i in range(2):
            with Client(port, 2, 771) as client:
                join(client, 771, f"Native{i}")
                play_modern(client, 771, server)
        assert server.probes == [771] and server.logins == [771, 771]


MODERN = ((769, 770, 771, 772, 773, 774, 775, 776, 777, 778, 779),)

CLASSIC = (
    (335, 338, 340), (393, 401, 404), (477, 480, 485, 490, 498, 573, 575, 578),
    (735, 736, 751, 753, 754), (755, 756), (757, 758),
)


def classic(binary):
    for version, target in ((v, t) for family in CLASSIC for v in family for t in family if v != t):
        server = VersionedBackend(target)
        server.visitor = version
        with network(binary, server) as port:
            with Client(port, 2, version) as client:
                join(client, version, "Classic")
                if version == 755:
                    for entity in (23, 24, 25):
                        assert client.receive() == (58, varint(entity))
                    assert client.receive() == (20, b"\0\0\1\0")
                    assert client.receive() == (22, b"\xff\xff\xff\0")
                    client.send(8, b"\0\0\1\0\0\0\0")
                elif version == 756:
                    assert client.receive() == (58, b"\1\x17")
                    assert client.receive() == (20, b"\0\0\1\0\0")
                    client.send(8, b"\0\0\0\1\0\0\0\0")
                    assert client.receive() == (22, b"\xff\0\xff\xff" + cursor_stack())
                    assert client.receive() == (20, b"\0\0\1\0" + cursor_stack())
                    assert client.receive() == (22, b"\xff\0\xff\xff\0")
                elif version in (757, 758):
                    assert client.receive() == (101, effect(version))
                elif 735 <= version <= 754:
                    assert client.receive() == recipe_book(version)
                    assert client.receive() == (20 if version < 751 else 19, b"\1\0\1" + nether_item(version))
                    client.send(39 if version < 751 else 40, b"\0\x24" + nether_item(version))
                    assert client.receive() == (63, b"\5")
                    client.send(12, b"\0\0" + (b"\5" if version == 754 else b"\0"))
                elif version in (393, 401, 404):
                    assert client.receive() == (21, b"\1\0\1" + emerald(version))
                    client.send(36, b"\0\x24" + emerald(version))
                elif 477 <= version <= 578:
                    combined = version < 573 and target < 573
                    assert client.receive() == (3, villager(version, combined))
                    if not combined:
                        assert client.receive() == (67 if version < 573 else 68, b"\x2a" + villager_data(version))
                    assert client.receive() == (39 if version < 573 else 40, merchant(version))
                    assert client.receive() == (20 if version < 573 else 21, b"\1\0\1" + villager_item(version))
                    client.send(38, b"\0\x24" + villager_item(version))
                    if target >= 573 and version < 573:
                        assert client.receive() == (72, bytes(9))
                elif version in (335, 338, 340):
                    pid, body = client.receive()
                    assert pid == 31
                    if version == 340:
                        assert body == struct.pack(">q", -2)
                    else:
                        assert len(body) == 5
                    client.send(PROTOCOLS[version]["keepalive_reply"], body)
                    assert client.receive() == (43 if version == 335 else 44, b"\0" * 9)
                assert client.receive() == marker(version, "lobby")


def conduct(binary):
    # Older clients cannot consent. Only forward an explicit acceptance
    # from a protocol version that can present the server's own text.
    for version, protocol in ((769, 774), (770, 774), (772, 774), (773, 774),
                              (769, 777), (772, 777), (773, 777), (777, 774),
                              (772, 779), (774, 778), (779, 774)):
        server = VersionedBackend(protocol)
        server.conduct = threading.Event()
        with network(binary, server) as port:
            with Client(port, 2, version) as client:
                join(client, version, "Reader")
                if version >= 773:
                    assert client.receive() == (20 if version >= 777 else 19, string("Server rules"))
                    client.send(9)
                else:
                    try:
                        assert client.receive()[0] == 2  # configuration disconnect
                    except (EOFError, ConnectionResetError):
                        pass
                assert server.conduct.wait(3)
                assert server.response == ((9, b"") if version >= 773 else None)


def unsupported(binary):
    server = VersionedBackend(772)
    with network(binary, server) as port:
        with Client(port, 2, 47) as client:
            client.send(0, login_start("Unsupported", offline("Unsupported"), 47))
            pid, reason = client.receive()
            assert pid == 0 and b"version" in reason.lower(), (pid, reason)
        assert not server.logins


def disabled(binary):
    server = VersionedBackend(771)
    with network(binary, server, enabled=False) as port:
        assert status(port, 772)["version"]["protocol"] == 771
        with Client(port, 2, 772) as client:
            client.send(0, login_start("Disabled", offline("Disabled"), 772))
            pid, reason = client.receive()
            assert pid == 0 and b"version" in reason.lower(), (pid, reason)
        assert not server.logins


def attempt(port, server, version, approved):
    name = f"Guest{version}"
    server.visitor = version
    with Client(port, 2, version) as client:
        if approved:
            join(client, version, name)
            play_modern(client, version, server)
        else:
            client.send(0, login_start(name, offline(name), version))
            pid, reason = client.receive()
            assert pid == 0 and b"version" in reason.lower(), (pid, reason)


def selectors(binary):
    # Compare the advertised protocol with the actual login decision. Denied
    # attempts must never open a backend login, even with an explicit override.
    cases = [
        ('"newer"', {}, True, {770: False, 771: True, 772: True}),
        ('"older"', {}, True, {770: True, 772: False}),
        ('{"769", "1.21.7-1.21.10"}', {}, True,
         {769: True, 770: False, 772: True, 773: True, 774: False}),
        ('"none"', {"lobby": '{"1.21.x"}'}, True, {774: True, 775: False}),
        ('"all"', {"lobby": '{}'}, True, {770: False, 771: True, 772: False}),
        ('"none"', {"lobby": 'true'}, True, {770: True, 772: True}),
        ('"all"', {"lobby": 'true'}, False, {770: False, 771: True}),
    ]
    for default, overrides, enabled, decisions in cases:
        server = VersionedBackend(771)
        with network(binary, server, clients=default, overrides=overrides, enabled=enabled) as port:
            for version, approved in decisions.items():
                advertised_version = version if approved else server.version
                assert status(port, version)["version"]["protocol"] == advertised_version, (
                    default, overrides, version, advertised_version)
                attempt(port, server, version, approved)
        assert server.logins == [server.version] * sum(decisions.values())

    # A relative selector can only be evaluated after status discovery.
    server = VersionedBackend(771)
    with network(binary, server, detect=True, clients='"newer"') as port:
        attempt(port, server, 770, False)
        attempt(port, server, 772, True)
    assert server.probes == [770, 772] and server.logins == [771]

    # Each backend replaces the global list independently. A version mismatch
    # on the initial server should leave the next choice available.
    lobby = VersionedBackend(771)
    games = VersionedBackend(772, "games")
    overrides = {"lobby": '"1.21.7+"', "games": '"<=1.21.5"'}
    with network(binary, lobby, games, clients='false', overrides=overrides, fallback=True) as port:
        attempt(port, games, 770, True)
        attempt(port, lobby, 772, True)
    assert lobby.logins == [771] and games.logins == [772]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("./rift"))
    binary = parser.parse_args().binary.resolve()
    for test in (modern, advertised, detection, classic, conduct, unsupported, disabled, selectors):
        test(binary)
        print(f"translation {test.__name__} passed")


if __name__ == "__main__":
    main()
