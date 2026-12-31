#!/usr/bin/env python3
"""Exercise the 1.20.6–1.21.4 bridges with independent Minecraft TCP peers.

    python3 tests/translate_trials.py --binary ./rift
"""
import argparse
import io
from pathlib import Path
import struct
import time

from minecraft import Client, PROTOCOLS, client_settings, login_start, read_varint, string, varint
from proxy import Backend, offline
from translate_wire import join, marker, network

ITEM = {766: 804, 767: 805, 768: 827, 769: 836}  # diamond
DISC = {766: 1173, 767: 1175, 768: 1217, 769: 1227}  # music_disc_mall
STATE = {766: 15531, 767: 15531, 768: 16000, 769: 16544}
OVERWORLD = string("minecraft:overworld")
NONCE = struct.pack(">q", 0x1122334455667788)


def read_string(src):
    return src.read(read_varint(src)).decode()


def stack(version):
    return b"\1" + varint(ITEM[version]) + b"\0\0"


def creative(version):
    # Before 1.21.5, creative stacks contain raw component patches, with
    # no individual length prefixes. Include an NBT payload over 1 KiB.
    blob = bytes(range(256)) * 20
    data = b"\7" + struct.pack(">i", len(blob)) + blob
    container = {766: 51, 767: 52, 768: 62, 769: 62}[version]
    return (50 if version < 768 else 52 if version == 768 else 54,
            b"\0\x24\1" + varint(DISC[version]) + b"\2\0\0" + data
            + varint(container) + b"\2" + stack(version) * 2)


def features(version):
    flags = ["minecraft:vanilla", "example:local"]
    if version == 766:
        flags += ["minecraft:update_1_21"]
    if version <= 767:
        flags += ["minecraft:bundle"]
    if version == 768:
        flags += ["minecraft:winter_drop"]
    return varint(len(flags)) + b"".join(map(string, flags))


def read_features(body):
    src = io.BytesIO(body)
    names = [read_string(src) for _ in range(read_varint(src))]
    assert len(set(names)) == len(names) and not src.read()
    return set(names)


def tags(version):
    return (b"\1" + string("minecraft:item") + b"\1" + string("example:loot")
            + varint(2048) + varint(ITEM[version]) * 2048)


def read_tags(data):
    src = io.BytesIO(data)
    result = {}
    for _ in range(read_varint(src)):
        reg = read_string(src)
        assert reg not in result, reg
        result[reg] = {}
        for _ in range(read_varint(src)):
            name = read_string(src)
            assert name not in result[reg], (reg, name)
            result[reg][name] = [read_varint(src) for _ in range(read_varint(src))]
    assert not src.read()
    return result


def world(version, respawn=False):
    spawn = (b"\0" + OVERWORLD + bytes(8) + b"\1\xff\0\0\0\0"
             + (b"\x3f" if version >= 768 else b""))
    if respawn:
        return (76 if version >= 768 else 71, spawn + b"\3")
    return (PROTOCOLS[version]["join"], struct.pack(">i", 42) + b"\0\1" + OVERWORLD
            + b"\x14\x08\x08\0\1\0" + spawn + b"\0")


def chunk(version):
    # The state moves above 16383 in 1.21.4. The nested length must grow.
    section = b"\0\1\0" + varint(STATE[version]) + b"\0\0\3\0"
    return (PROTOCOLS[version]["chunk"], bytes(8) + b"\x0a\0"
            + varint(len(section)) + section + bytes(7))


def config(client, version, backend):
    client.send(0, client_settings(version))
    pid, body = client.receive()
    expected = read_features(features(version))
    if backend < 768:
        expected.discard("minecraft:winter_drop")
    assert pid == 12 and read_features(body) == expected, (pid, body)
    registries = {}
    while True:
        pid, data = client.receive()
        if pid != 7:
            break
        stream = io.BytesIO(data)
        key = read_string(stream)
        assert key not in registries
        registries[key] = (read_varint(stream), stream.read())
    assert pid == 13, (pid, data[:80])
    size, trim = registries["minecraft:trim_material"]
    assert size >= (11 if version == 769 else 10)
    assert (b"item_model_index" in trim) == (version < 769)
    assert (b"minecraft:resin_brick" in trim) == (version == 769)
    if backend == 766 and version >= 767:
        assert registries["minecraft:enchantment"][0] == 42
        assert registries["minecraft:painting_variant"][0] == 50
        assert registries["minecraft:jukebox_song"][0] == 19
    if backend < 768 <= version:
        assert registries["minecraft:instrument"][0] == 8
    groups = read_tags(data)
    assert groups["minecraft:item"]["example:loot"] == [ITEM[version]] * 2048
    if backend == 768 and version == 769:
        assert "minecraft:pale_oak_logs" in groups["minecraft:item"]
    if backend == 769 and version == 768:
        assert "minecraft:tall_flowers" in groups["minecraft:block"]
    assert client.receive() == (3, b"")
    client.send(3)


TELEPORT = varint(513)
POSE = struct.pack(">dddff", 12.5, 65.0, -31.125, -112.0, 7.5)
SETTINGS = b"\1\0\1\0\0\1\0\0"


def position(version):
    if version < 768:
        return 64, POSE + b"\0" + TELEPORT
    return 66, TELEPORT + POSE[:24] + bytes(24) + POSE[24:] + bytes(4)


def move(version, peer_version):
    flags = 3 if min(version, peer_version) >= 768 else 1
    return (27 if version < 768 else 29, POSE + bytes([flags]))


def respond_to_teleport(client, version, backend):
    # Only the physical 1.21.2/3 client answers in the wrong order.
    early = version == 768 and backend < 768
    if early:
        assert client.receive() == (0, b"")
        pid, ping = client.receive()
        assert pid == 55 and len(ping) == 4
    assert client.receive() == position(version)
    if early:
        assert client.receive() == (0, b"")
        client.send(41, ping)
        client.send(*move(version, version))
    client.send(0, TELEPORT)
    if not early:
        client.send(*move(version, version))
    if version >= 768:
        client.send(11)


def legacy_recipe(version, key):
    # A shapeless recipe with one ingredient and a complete stack result.
    return b"\1" + key + b"\1\0\3\1\1" + stack(version) * 2


def display(version):
    station = 312 if version == 768 else 314
    return (b"\0\1\2" + varint(ITEM[version]) + b"\3" + stack(version)
            + b"\2" + varint(station))


def recipes(version, backend):
    """Expected packets on one side of the connection."""
    if version < 768:
        key = string("fixture:hammer" if backend < 768 else "rift:recipe/311")
        if backend >= 768:
            yield 119, b"\0"
        yield 119, legacy_recipe(version, key)
        yield 65, b"\0" + SETTINGS + b"\1" + key + b"\1" + key
        yield 55, b"\6" + key
    else:
        properties = ["blast_furnace_input", "campfire_input", "furnace_input",
                      "smithing_addition", "smithing_base", "smithing_template",
                      "smoker_input"]
        groups = [string(f"minecraft:{key}") + b"\0" for key in properties] if backend < 768 else []
        yield 126, varint(len(groups)) + b"".join(groups) + b"\0"
        yield 70, SETTINGS
        key = varint(0 if backend < 768 else 311)
        yield 68, (b"\1" + key + display(version) + b"\0\3\1\1\2"
                   + varint(ITEM[version]) + b"\2\1")
        yield 57, b"\6" + display(version)


def recipe_action(version, backend):
    if version < 768:
        key = string("fixture:hammer" if backend < 768 else "rift:recipe/311")
        yield 41, key
        yield 34, b"\6" + key + b"\1"
    else:
        key = varint(0 if backend < 768 else 311)
        yield 43 if version == 768 else 45, key
        yield 36 if version == 768 else 37, b"\6" + key + b"\1"


BURST = 257


def many_recipes(version, backend):
    # Exercise multi-byte IDs and counts. An old server publishes the
    # whole dictionary, while a new one may grant one display per packet.
    if version < 768:
        prefix = "example:recipe/" if backend < 768 else "rift:recipe/"
        names = [string(f"{prefix}{i}") for i in range(BURST)]
        recipe = b"\1\0\3\1\1" + stack(version) * 2
        yield 119, varint(BURST) + b"".join(name + recipe for name in names)
        yield 65, (b"\0" + SETTINGS + varint(BURST) + b"".join(names)
                   + b"\2" + names[0] + names[-1])
    else:
        entries = [varint(i) + display(version) + b"\0\3\1\1\2" + varint(ITEM[version])
                   + bytes([2 if i in (0, BURST - 1) else 0]) for i in range(BURST)]
        if backend < 768:
            yield next(recipes(version, backend))
            yield 70, SETTINGS
            yield 68, varint(BURST) + b"".join(entries) + b"\1"
        else:
            for i, entry in enumerate(entries):
                yield 68, b"\1" + entry + bytes([i == 0])
    yield marker(version, "after-unlocks")


def bulk_clear(version):
    for i in range(46):
        yield (50 if version < 768 else 52 if version == 768 else 54, bytes([0, i, 0]))


class TrialsBackend(Backend):
    def __init__(self, version, visitor):
        self.version = version
        self.visitor = visitor
        super().__init__("lobby", threshold=128)

    def session(self, sock):
        version = self.version
        with Client.__new__(Client) as peer:
            peer.socket, peer.reader, peer.threshold = sock, sock.makefile("rb"), None
            peer.compressed_packets = peer.sent_compressed_packets = 0
            peer.deadline = time.monotonic() + 20
            pid, payload = peer.receive()
            assert pid == 0
            src = io.BytesIO(payload)
            assert read_varint(src) == version
            read_string(src)
            src.read(2)
            assert read_varint(src) == 2 and not src.read()
            pid, payload = peer.receive()
            name = read_string(io.BytesIO(payload))
            identity = offline(name)
            assert pid == 0 and payload == login_start(name, identity, version)
            peer.send(3, varint(self.threshold))
            peer.threshold = self.threshold
            peer.send(2, identity.bytes + string(name) + b"\0" + (b"\1" if version < 768 else b""))
            assert peer.receive() == (3, b"")
            peer.send(12, features(version))
            # A partial registry, as sent by a server with custom packs.
            peer.send(7, string("minecraft:trim_material") + b"\1" + string("minecraft:copper") + b"\0")
            peer.send(13, tags(version))
            peer.send(3)
            settings = client_settings(version)
            if self.visitor < 768 <= version:
                settings = settings[:-1] + b"\0"
            assert peer.receive() == (0, settings)
            assert peer.receive() == (3, b"")
            for respawn in (False, True):
                peer.send(*world(version, respawn))
                if version == 769:
                    assert peer.receive() == (42, b"")
            peer.send(*position(version))
            assert peer.receive() == (0, TELEPORT)
            assert peer.receive() == move(version, self.visitor)
            if version >= 768:
                assert peer.receive() == (11, b"")
            for packet in recipes(version, version):
                peer.send(*packet)
            for packet in recipe_action(version, version):
                actual = peer.receive()
                assert actual == packet, (actual, packet)
            if {version, self.visitor} == {767, 768}:
                for packet in many_recipes(version, version):
                    peer.send(*packet)
            peer.send(*chunk(version))
            peer.send(19, b"\0\7\2" + stack(version) * 2 + b"\0")
            peer.send(99 if version >= 768 else 83, b"\5")
            if version == 769:
                assert peer.receive() == (16, b"\0\7\0\x14\5\2\0\0")
            pid, data = peer.receive()
            assert (pid, data) == creative(version), (pid, data[:32])
            if self.visitor < 768 <= version:
                for packet in bulk_clear(version):
                    assert peer.receive() == packet
            vehicle = bytes(32) + (b"\1" if version == 769 else b"")
            assert peer.receive() == (32 if version >= 768 else 30, vehicle)
            peer.send(PROTOCOLS[version]["keepalive"], NONCE)
            assert peer.receive() == (PROTOCOLS[version]["keepalive_reply"], NONCE)
            self.players.append(name)
            peer.send(*marker(version, self.name))
            peer.receive()


def play(binary, version, backend):
    server = TrialsBackend(backend, version)
    with network(binary, server) as port, Client(port, 2, version) as client:
        join(client, version, "Sugar")
        config(client, version, backend)
        for respawn in (False, True):
            pid, data = client.receive()
            assert (pid, data) == world(version, respawn), (pid, data)
            if version == 769:
                client.send(42)
        respond_to_teleport(client, version, backend)
        for packet in recipes(version, backend):
            actual = client.receive()
            assert actual == packet, (actual, packet)
        for packet in recipe_action(version, backend):
            client.send(*packet)
        if {version, backend} == {767, 768}:
            for packet in many_recipes(version, backend):
                actual = client.receive()
                assert actual == packet, (actual[0], len(actual[1]), packet[0], len(packet[1]))
        assert client.receive() == chunk(version)
        assert client.receive() == (19, b"\0\7\2" + stack(version) * 2 + b"\0")
        assert client.receive() == (99 if version >= 768 else 83, b"\5")
        if backend == 769:
            client.send(34 if version >= 768 else 32, b"\x14")
        if version == 769:
            client.send(34, bytes(9))
            client.send(35, b"\1\0")
        client.send(*creative(version))
        if version < 768 <= backend:
            for packet in bulk_clear(version):
                client.send(*packet)
            for i in range(1, 46):
                assert client.receive() == (21, bytes([0, 7, 0, i, 0]))
        vehicle = bytes(32) + (b"\1" if version == 769 else b"")
        client.send(32 if version >= 768 else 30, vehicle)
        assert client.receive() == (PROTOCOLS[version]["keepalive"], NONCE)
        client.send(PROTOCOLS[version]["keepalive_reply"], NONCE)
        assert client.receive() == marker(version, "lobby")
        assert server.players == ["Sugar"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    parser.add_argument("--pair", type=int, choices=[766, 767, 768], help="older protocol")
    args = parser.parse_args()
    binary = args.binary.resolve()
    pairs = [(768, 769), (766, 767), (767, 768), (766, 768), (767, 769), (766, 769)]
    for older, newer in ([(args.pair, args.pair + 1)] if args.pair else pairs):
        for version, backend in ((older, newer), (newer, older)):
            play(binary, version, backend)
            print(f"translation {version} client on {backend} backend passed")


if __name__ == "__main__":
    main()
