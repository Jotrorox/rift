#!/usr/bin/env python3
"""Independent TCP wire fixtures for the 1.12–1.14 play protocol boundaries."""
import argparse
import io
from pathlib import Path
import struct
import time

from minecraft import Client, login_start, read_varint, string, varint
from proxy import Backend, offline
from translate_wire import join, network


def join_game(version):
    packet = struct.pack(">iBi", 47, 1, 0)
    if version < 477:
        packet += bytes([2])
    packet += bytes([10]) + string("flat")
    if version == 477:
        packet += varint(64)
    return 35 if version == 340 else 37, packet + bytes([0])


def creative(version, legacy=False):
    if version == 340:
        return 27, struct.pack(">hhBhb", 36, 1, 4, 1, 0)
    if version == 393:
        return 36, struct.pack(">hhBb", 36, 2, 4, 0)
    return (38 if version == 477 else 36), bytes([0, 36, 1, 2 if legacy else 111 if version == 477 else 108, 4, 0])


def update(version, legacy=False):
    # A packed position with two negative coordinates and a state that
    # changes VarInt width at the original 1.13 flattening.
    x, y, z = -16 & 0x3ffffff, 255, -97 & 0x3ffffff
    packed = (x << 38) | ((z << 12) | y if version == 477 else (y << 26) | z)
    block = (2 if legacy and version != 340 else {340: 17, 393: 2, 404: 748, 477: 1048}[version])
    return 11, struct.pack(">Q", packed) + varint(block)


def village_recipe(version):
    name = string("example:crafted")
    codec = "crafting_shaped"
    stack = creative(version)[1][2:]
    body = (string("minecraft:" + codec) + name if version == 477
            else name + string(codec))
    return (90 if version == 477 else 84), bytes([1]) + body + bytes([1, 1, 0, 1]) + 2 * stack


def unlock_recipes(version):
    if version == 340:
        return 49, bytes([0, 1, 0, 1, 11, 0])
    return (54 if version == 477 else 52), bytes([0, 1, 0, 0, 0, 1]) + string("minecraft:yellow_wool") + bytes([0])


def recipe_settings(version):
    count = {340: 2, 393: 4, 404: 4, 477: 8}[version]
    return (23 if version == 340 else 29 if version == 477 else 27), bytes([1, 1]) + bytes(count - 1)


def village_spawn(version):
    mob = 84 if version == 477 else 79
    fields = bytes([15, 16, 2, 1, 1]) if version == 477 else bytes([13, 1, 3])
    return 3, varint(42) + bytes(range(16)) + varint(mob) + bytes(33) + fields + b"\xff"


def column(version, legacy=False):
    data = struct.pack(">iiBB", 3, 7, 0, 1)
    if version == 477:
        # One occupied section, all 256 columns reaching y=16. Heights
        # are packed across word boundaries with nine bits per entry.
        bits = sum(16 << (9 * i) for i in range(256))
        words = b"".join(struct.pack(">Q", bits >> (64 * i) & ((1 << 64) - 1)) for i in range(36))
        data += b"\x0a\0\0"
        for key in (b"MOTION_BLOCKING", b"WORLD_SURFACE"):
            data += b"\x0c" + struct.pack(">H", len(key)) + key + struct.pack(">i", 36) + words
        data += b"\0"
    state = (2 if legacy and version != 340 else {340: 17, 393: 2, 404: 748, 477: 1048}[version])
    section = (struct.pack(">H", 4096) if version == 477 else b"")
    section += bytes([4, 2, 0]) + varint(state) + varint(256) + bytes([17]) * 2048
    if version < 477:
        section += bytes([119]) * 2048 + bytes([238]) * 2048
    return {340: 32, 393: 34, 404: 34, 477: 33}[version], data + varint(len(section)) + section + b"\0"


def light():
    return (36, bytes([3, 7, 2, 2, 0, 0]) + varint(2048) + bytes([238]) * 2048
            + varint(2048) + bytes([119]) * 2048)


def plugin(version, down):
    code = (24 if version in (340, 477) else 25) if down else {340: 9, 393: 10, 477: 11}[version]
    channel = "Garden|Test" if version == 340 else "rift:legacy/_47arden_7c_54est"
    return code, string(channel) + bytes(range(256))


def localized(version):
    key = "tile.stone.stone.name" if version == 340 else "block.minecraft.stone"
    return (15 if version == 340 else 14), string('{"translate":"' + key + '"}') + bytes([1])


def tab_entry(version):
    display = localized(version)[1][:-1]
    packet = {340: 46, 393: 48, 404: 48, 477: 51}[version]
    return packet, bytes([0, 1]) + offline("Alena").bytes + string("Alena") + bytes([0, 0, 0, 1]) + display


def bed(version, red=False):
    # A south-facing foot. The legacy block carries no color.
    state = 416 if version == 340 else (979 if red else 835) + (300 if version == 477 else 0)
    return 11, bytes(8) + varint(state)


def bed_tile(version):
    tag = b"\x0a\0\0\x08\0\x02id\0\x0dminecraft:bed"
    for axis in b"xyz":
        tag += bytes([3, 0, 1, axis]) + bytes(4)
    if version == 340:
        tag += b"\x03\0\x05color" + struct.pack(">i", 5)
    return 9, bytes(8) + bytes([11]) + tag + bytes(1)


def query(version, tx):
    if version == 340:
        return 1, string("/qz") + b"\0\0"
    return (6 if version == 477 else 5), varint(tx) + string("qz")


def suggestions(version, tx):
    if version == 340:
        return 14, b"\x01" + string("/qzebra")
    return 16, varint(tx) + b"\0\x02\x01" + string("qzebra") + b"\0"


def check_initial_state(peer, version):
    pid, body = peer.receive()
    assert pid == (90 if version == 477 else 84)
    recipes = io.BytesIO(body)
    assert read_varint(recipes) == 432
    assert b"minecraft:yellow_wool" in body
    assert b"crafting_shapeless" in body
    pid, body = peer.receive()
    assert pid == (91 if version == 477 else 85)
    assert b"minecraft:acacia_logs" in body
    pid, body = peer.receive()
    # The proxy appends its own literals after the translated fallback root.
    assert pid == 17 and read_varint(io.BytesIO(body)) >= 2
    assert b"minecraft:ask_server" in body
    assert b"brigadier:string" in body


def expect(peer, expected):
    got = peer.receive()
    if got != expected:
        first = next((i for i, (a, b) in enumerate(zip(got[1], expected[1])) if a != b), 0)
        raise AssertionError((got[0], expected[0], len(got[1]), len(expected[1]), first,
                              got[1][first:first+40], expected[1][first:first+40]))


class FlattenBackend(Backend):
    def __init__(self, version, legacy):
        self.version = version
        self.legacy = legacy
        super().__init__("lobby", 128)

    def session(self, sock):
        with Client.__new__(Client) as peer:
            peer.socket, peer.reader = sock, sock.makefile("rb")
            peer.threshold = None
            peer.compressed_packets = peer.sent_compressed_packets = 0
            peer.deadline = time.monotonic() + 15
            pid, payload = peer.receive()
            stream = io.BytesIO(payload)
            assert pid == 0 and read_varint(stream) == self.version
            stream.read(read_varint(stream) + 2)
            assert read_varint(stream) == 2 and stream.read() == b""
            player = "Boundary"
            identity = offline(player)
            expect(peer, (0, login_start(player, identity, self.version)))
            peer.send(3, varint(self.threshold))
            peer.threshold = self.threshold
            peer.send(2, string(str(identity)) + string(player))
            peer.send(*join_game(self.version))
            peer.send(*update(self.version, self.legacy))
            if self.version == 477:
                peer.send(*light())
            peer.send(*column(self.version, self.legacy))
            if self.legacy:
                peer.send(*bed(self.version))
                if self.version == 340:
                    peer.send(*bed_tile(self.version))
                peer.send(*tab_entry(self.version))
                peer.send(*plugin(self.version, True))
                tx = 9 if self.version == 340 else 0
                expect(peer, query(self.version, tx))
                peer.send(*suggestions(self.version, tx))
                expect(peer, plugin(self.version, False))
            else:
                peer.send(*village_recipe(self.version))
                peer.send(*village_spawn(self.version))
            peer.send(*localized(self.version))
            peer.send(*unlock_recipes(self.version))
            expect(peer, recipe_settings(self.version))
            expect(peer, creative(self.version, self.legacy))
            self.players.append(player)
            peer.send(32 if self.version == 477 else 33 if self.version >= 393 else 31, b"returned")
            peer.receive()


def exchange(binary, version, backend):
    legacy = 340 in (backend, version)
    server = FlattenBackend(backend, legacy)
    with network(binary, server) as port, Client(port, 2, version) as peer:
        join(peer, version, "Boundary")
        expect(peer, join_game(version))
        if version == 477:
            expect(peer, (13, bytes([2, 0])))
        if backend == 340:
            check_initial_state(peer, version)
        expect(peer, update(version, legacy))
        if version == 477:
            expect(peer, (64, bytes([3, 7])))
            expect(peer, light())
        expect(peer, column(version, legacy))
        if legacy:
            if backend == 340:
                expect(peer, bed(version, red=True))
            expect(peer, bed(version))
            expect(peer, bed_tile(version))
            expect(peer, tab_entry(version))
            expect(peer, plugin(version, True))
            if version == 340:
                # The newer backend only receives command completions.
                peer.send(1, string("Al") + bytes(2))
                expect(peer, (14, bytes([1]) + string("Alena")))
            peer.send(*query(version, 9))
            expect(peer, suggestions(version, 9))
            peer.send(*plugin(version, False))
        else:
            expect(peer, village_recipe(version))
            expect(peer, village_spawn(version))
        expect(peer, localized(version))
        expect(peer, unlock_recipes(version))
        peer.send(*recipe_settings(version))
        peer.send(*creative(version, legacy))
        expect(peer, (32 if version == 477 else 33 if version >= 393 else 31, b"returned"))
        assert server.players == ["Boundary"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("./rift"))
    binary = parser.parse_args().binary.resolve()
    for version, backend in [(477, 404), (404, 477), (393, 340), (340, 393), (477, 340), (340, 477)]:
        exchange(binary, version, backend)
        print(f"translation {version} client and {backend} backend passed")


if __name__ == "__main__":
    main()
