#!/usr/bin/env python3
"""Exercise the Nether and Caves & Cliffs boundaries over compressed TCP.

    python3 tests/translate_caves.py --binary ./rift
"""
import argparse
import io
from pathlib import Path
import struct
import time

from minecraft import Client, PROTOCOLS, client_settings, login_start, read_varint, string, varint
from proxy import Backend, offline
from translate_wire import network


def nbt_string(name):
    value = name.encode()
    return struct.pack(">H", len(value)) + value


def int_tag(name, value):
    return b"\3" + nbt_string(name) + struct.pack(">i", value)


def text_tag(name, value):
    return b"\x08" + nbt_string(name) + nbt_string(value)


def item(version):
    ident = {578: 541, 735: 595, 754: 921, 755: 1027, 756: 1027, 757: 1028}[version]
    return b"\1" + varint(ident) + b"\1\0"


def nether_world(version, join=True):
    names = ("minecraft:overworld", "minecraft:the_nether", "minecraft:the_end")
    dimension = -1 if join else 0
    seed = struct.pack(">qB", 11, 20 if join else 1)
    view = b"\x08\0\1" if join else b""
    prefix = struct.pack(">iB", 42, 1) if join else b""
    if version == 578:
        body = prefix + struct.pack(">i", dimension) + seed + string("flat") + view
    else:
        if join:
            data = Path(__file__).resolve().parents[1] / "data" / "translation"
            if not data.exists():
                data = Path("data/translation")
            prefix += b"\xff\3" + b"".join(map(string, names)) + (data / "nether_legacy.nbt").read_bytes()
        name = names[1 if join else 0]
        body = prefix + string(name) * 2 + seed + (view if join else b"\xff") + b"\0\1"
        if not join:
            body += b"\1"
    return PROTOCOLS[version]["join" if join else "respawn"], body


def words(version, width, values):
    # Independent reference encoder for both network bit layouts.
    if version == 578:
        length = (len(values) * width + 63) // 64
        bits = sum(value << (width * i) for i, value in enumerate(values))
        return b"".join(struct.pack(">Q", (bits >> (64 * j)) & ((1 << 64) - 1))
                        for j in range(length))
    size = 64 // width
    return b"".join(struct.pack(">Q", sum(value << (width * j)
                                          for j, value in enumerate(values[i:i + size])))
                    for i in range(0, len(values), size))


def nether_terrain(version):
    old = version == 578
    heights = words(version, 9, [(3 * i + 17) % 257 for i in range(256)])
    maps = (b"\x0a\0\0\x0c" + nbt_string("WORLD_SURFACE")
            + struct.pack(">i", len(heights) // 8) + heights + b"\0")
    # Seventeen unique states force five bits and straddle 64-bit words.
    palette = b"".join(varint(i + (72 if old else 73)) for i in range(17))
    payload = words(version, 5, [i % 17 for i in range(4096)])
    section = b"\x10\0\5\x11" + palette + varint(len(payload) // 8) + payload
    coords = struct.pack(">ii", -3, 5)
    masks = b"\1\1" if old else b"\1\1\1"
    biome = struct.pack(">i", 8) * 1024
    column = coords + masks + maps + biome + varint(len(section)) + section + b"\0"
    return [(37 if old else 36, varint(0xfffffffd) + b"\5" + light(version)),
            (34 if old else 33, column)]


def nether_packets(version):
    old = version == 578
    return [nether_world(version), *nether_terrain(version),
            (21 if old else 20, b"\1\0\2" + item(version) + b"\0"),
            (71, b"\x2a\1" + item(version)),
            (50 if old else 49, b"\7" + struct.pack(">ff", .075, .125)),
            (47 if old else 46, b"\1\x0c" + string('{"text":"Enchant"}')),
            (22 if old else 21, b"\1\0\5\0" + (b"\x0b" if old else b"\x0c")),
            (80 if old else 79, b"\1" + string('{"text":"started"}')),
            nether_world(version, False)]


def nether_input(version):
    old = version == 578
    return [(5, client_settings(version)),
            (38 if old else 39, b"\0\x24" + item(version)),
            (27 if old else 28, b"\x2a\0\0"),
            (14, b"\x08\1" if old else b"\x08\1\1"),
            (25 if old else 26, b"\2" + (struct.pack(">ff", .075, .125) if old else b"")),
            (15 if old else 16, struct.pack(">Q", 0x1234))]


def world(version, join=True):
    codec = (b"\x0a\0\0\x0a" + nbt_string("minecraft:worldgen/biome")
             + b"\x09" + nbt_string("value") + b"\x0a\0\0\0\1"
             + text_tag("name", "rift:garden") + int_tag("id", 1)
             + b"\x0a" + nbt_string("element") + text_tag("category", "forest"))
    if version < 757:
        codec += b"\5" + nbt_string("depth") + struct.pack(">f", .125)
        codec += b"\5" + nbt_string("scale") + struct.pack(">f", .05)
    codec += bytes(4)
    dimension = b"\x0a\0\0" + text_tag("effects", "minecraft:overworld")
    if version >= 755:
        dimension += int_tag("min_y", 0) + int_tag("height", 256)
    body = dimension + b"\0" + string("rift:sky") + struct.pack(">q", 11)
    if join:
        prefix = struct.pack(">iBBB", 42, 0, 1, 255) + b"\1" + string("rift:sky")
        return (PROTOCOLS[version]["join"], prefix + codec + body + b"\x14\x08"
                + (b"\x08" if version >= 757 else b"") + b"\0\1\0\0")
    return PROTOCOLS[version]["respawn"], body + b"\1\xff\0\0\1"


def light(version):
    sky = bytes(range(256)) * 8
    if version <= 754:
        return (b"" if version == 578 else b"\1") + b"\2\0\0\1" + varint(len(sky)) + sky
    return (b"\1\1" + struct.pack(">Q", 2) + b"\0\0\1" + struct.pack(">Q", 1)
            + b"\1" + varint(len(sky)) + sky + b"\0")


def terrain(version):
    # A full stone section with a sign and 15 air sections.
    coords = struct.pack(">ii", -3, 5)
    heights = b"\x0a\0\0\0"
    sign = text_tag("Text1", '"Hello"') + b"\0"
    if version >= 757:
        sections = b"\x10\0\0\1\0\0\1\0" + (b"\0" * 6 + b"\1\0") * 15
        compact = b"\1\xf3\0\5\7\x0a\0\0" + sign
        return [(34, coords + heights + varint(len(sections)) + sections + compact + light(version))]
    sections = b"\x10\0\4\1\1" + varint(256) + bytes(2048)
    tiles = (b"\1\x0a\0\0" + text_tag("id", "minecraft:sign") + int_tag("x", -33)
             + int_tag("y", 5) + int_tag("z", 83) + sign)
    biomes = varint(1024) + b"\1" * 1024
    if version == 754:
        return [(35, varint(0xfffffffd) + b"\5" + light(version)),
                (32, coords + b"\1\1" + heights + biomes + varint(len(sections)) + sections + tiles)]
    return [(37, varint(0xfffffffd) + b"\5" + light(version)),
            (34, coords + b"\1" + struct.pack(">Q", 1) + heights + biomes
             + varint(len(sections)) + sections + tiles)]


def registry_commands(resources):
    # The next parser starts immediately after a resource identifier and
    # optional suggestions. A mismatched length shifts every following node.
    graph = b"\5\0\3\1\3\4"
    for index, name in enumerate(("biome", "item")):
        if index:
            graph += b"\x1e\0\3"  # Executable argument, redirect and suggestions.
        else:
            graph += bytes([2 if resources else 18, 1, 2])
        graph += string(name)
        if resources:
            graph += string("minecraft:resource" if index else "minecraft:resource_or_tag")
            graph += string("minecraft:item" if index else "minecraft:worldgen/biome")
            if index:
                graph += string("rift:custom")
        else:
            graph += string("brigadier:string") + b"\2" + string("minecraft:ask_server")
    for name, parser in [("where", "resource_location"), ("player", "uuid")]:
        graph += b"\6\0" + string(name) + string("minecraft:" + parser)
    return graph + b"\0"


def expect_registry_commands(client):
    packet, body = client.receive()
    assert packet == PROTOCOLS[756]["commands"]
    # Rift appends its own command roots. The original four child nodes,
    # including the redirected argument and its properties, stay in order.
    graph = io.BytesIO(body)
    total = read_varint(graph)
    assert total >= 5 and graph.read(1) == b"\0"
    children = [read_varint(graph) for _ in range(read_varint(graph))]
    assert children[:3] == [1, 3, 4]
    assert all(5 <= child < total for child in children[3:])
    expected = registry_commands(False)[6:-1]
    assert graph.read(len(expected)) == expected
    assert graph.read().endswith(b"\0")


def server_packets(version):
    if version <= 735:
        return nether_packets(version)
    title = string('{"text":"ready"}')
    if version in (754, 755):
        old = version == 754
        return [world(version), *terrain(version),
                (19 if old else 20, b"\1\0\2" + item(version) + b"\0"),
                (68 if old else 77, b"\x2a" + (b"\7" if old else b"\x08")
                 + b"\6" + item(version) + b"\xff"),
                (79, b"\1" + title) if old else (87, title),
                (17, b"\0\x80\0\0") if old else (48, b"\x52\0\x80\0")]
    return [world(version), *terrain(version),
            (20, b"\1\7\1" + item(version) + b"\0"),
            (77, b"\x2a\x08\6" + item(version) + b"\xff"),
            (88 if version >= 757 else 87, title), world(version, False)]


def client_packets(version):
    if version <= 735:
        return nether_input(version)
    if version in (754, 755):
        old = version == 754
        click = b"\1\0\0\0" + (b"\0\1\0" if old else b"\0\0") + item(version)
        return [(5, client_settings(version)), (9 if old else 8, click),
                (7, b"\0\x80\0\1") if old else (29, b"\x52\0\x80\0")]
    return [(5, client_settings(version)), (40, b"\0\x24" + item(version))]


STAND_INS = {
    # source ID, corresponding old ID, name displayed by the old client
    735: (606, 541, "Netherite Sword"),
    755: (8, 221, "Deepslate"),
    757: (1027, 1027, "Music Disc Otherside"),
}


def stand_in_stack(version, backend):
    original, old, name = STAND_INS[backend]
    if version == backend:
        return b"\1" + varint(original) + b"\1\0"
    display = b"\x0a" + nbt_string("display") + text_tag("Name", '{"text":"' + name + '","italic":false}')
    return b"\1" + varint(old) + b"\1\x0a\0\0" + display + b"\0\0"


def stand_in_slot(version, backend):
    packet = {578: 23, 754: 21}.get(version, 22)
    state = b"\4" if version >= 756 else b""
    return packet, b"\3" + state + b"\0\7" + stand_in_stack(version, backend)


def stand_in_click(version, backend):
    state = b"\4" if version >= 756 else b""
    mode = b"\0\7\0" if version < 755 else b"\0\0"
    return (9 if version < 755 else 8), b"\3" + state + b"\0\7\0" + mode + stand_in_stack(version, backend)


def expect(peer, expected):
    packet, body = peer.receive()
    assert packet == expected[0], (packet, expected[0], body[:128])
    if body != expected[1]:
        difference = next((i for i, pair in enumerate(zip(body, expected[1]))
                           if pair[0] != pair[1]), min(len(body), len(expected[1])))
        raise AssertionError((packet, difference, len(body), len(expected[1]),
                              body[difference:difference + 24], expected[1][difference:difference + 24]))


def send_ping_burst(backend):
    # The pending table holds 256 full-width IDs. Its oldest entry receives
    # a direct reply as entry 257 is installed. Acknowledging the last
    # transaction returns every remaining ID in the original order.
    burst = [struct.pack(">I", 0xD000AB00 + i) for i in range(257)]
    for ping in burst:
        backend.send(48, ping)
    for ping in burst:
        expect(backend, (29, ping))


def acknowledge_ping_burst(client):
    # The first transaction (0x8000) was already consumed by client_packets.
    for i in range(257):
        expect(client, (17, struct.pack(">BHB", 0, 0x8001 + i, 0)))
    client.send(7, b"\0\x80\x01\1")  # Expired first token.
    client.send(7, b"\0\x81\x01\1")


def success(version, name):
    profile = offline(name)
    return (string(str(profile)) if version < 735 else profile.bytes) + string(name)


class CaveBackend(Backend):
    def __init__(self, version, client_version):
        self.client_version = client_version
        self.version = version
        super().__init__("caves", 64)

    def session(self, sock):
        with Client.__new__(Client) as peer:
            peer.socket = sock
            peer.reader = sock.makefile("rb")
            peer.threshold = None
            peer.compressed_packets = peer.sent_compressed_packets = 0
            peer.deadline = time.monotonic() + 15
            pid, payload = peer.receive()
            stream = io.BytesIO(payload)
            assert pid == 0 and read_varint(stream) == self.version
            stream.read(read_varint(stream) + 2)
            assert read_varint(stream) == 2 and not stream.read()
            name = "Caver"
            expect(peer, (0, login_start(name, offline(name), self.version)))
            peer.send(3, varint(self.threshold))
            peer.threshold = self.threshold
            peer.send(2, success(self.version, name))
            for packet in server_packets(self.version):
                peer.send(*packet)
            if self.version == 757:
                peer.send(PROTOCOLS[757]["commands"], registry_commands(True))
            for packet in client_packets(self.version):
                expect(peer, packet)
            if self.version > self.client_version:
                peer.send(*stand_in_slot(self.version, self.version))
                expect(peer, stand_in_click(self.version, self.version))
            if self.version == 755:
                send_ping_burst(peer)
            self.players.append(name)
            peer.send(PROTOCOLS[self.version]["payload"], string("rift:check") + b"complete")
            peer.receive()


def run(binary, client_version, server_version):
    backend = CaveBackend(server_version, client_version)
    with network(binary, backend) as port:
        with Client(port, 2, client_version) as client:
            client.send(0, login_start("Caver", offline("Caver"), client_version))
            pid, body = client.receive()
            if pid == 3:
                client.threshold = read_varint(io.BytesIO(body))
                expect(client, (2, success(client_version, "Caver")))
            else:
                assert (pid, body) == (2, success(client_version, "Caver"))
            for packet in server_packets(client_version):
                expect(client, packet)
            if server_version == 757:
                expect_registry_commands(client)
            for packet in client_packets(client_version):
                client.send(*packet)
            if server_version > client_version:
                expect(client, stand_in_slot(client_version, server_version))
                client.send(*stand_in_click(client_version, server_version))
            if server_version == 755:
                acknowledge_ping_burst(client)
            expect(client, (PROTOCOLS[client_version]["payload"], string("rift:check") + b"complete"))
            assert client.compressed_packets and backend.players == ["Caver"]
    print(f"ok  client {client_version}, backend {server_version}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    args = parser.parse_args()
    for older, newer in [(756, 757), (754, 755), (578, 735)]:
        run(args.binary.resolve(), older, newer)
        run(args.binary.resolve(), newer, older)


if __name__ == "__main__":
    main()
