#!/usr/bin/env python3
"""Exercise the 1.18.2–1.20.1 Gyr translators and routes over compressed TCP.

Run with python3 tests/translate_wild.py --binary ./rift. Both Minecraft
peers use local fixtures so no external server, credentials or JRE are needed.
"""
import argparse
import base64
import io
from pathlib import Path
import struct
import time

from minecraft import Client, ROOT, login_start, read_varint, string, varint
from proxy import Backend, offline
from translate_wire import network


# The fixture uses independent version-specific IDs for the same objects.
JOIN = (38, 35, 37, 36, 40, 40)
RESPAWN = (61, 59, 62, 61, 65, 65)
SLOT = (22, 19, 19, 18, 20, 20)
RECIPES = (102, 103, 106, 105, 109, 109)
SIGN = (47, 44, 46, 45, 49, 49)
CHUNK = (34, 31, 33, 32, 36, 36)
PAYLOAD = (24, 21, 22, 21, 23, 23)
METADATA = (77, 77, 80, 78, 82, 82)
TAGS = (103, 104, 107, 106, 110, 110)
SOUND = (93, 93, 96, 94, 98, 98)
PARTICLES = (36, 33, 35, 34, 38, 38)
CREATIVE = (40, 42, 43, 43, 43, 43)
EDIT = (43, 45, 46, 46, 46, 46)
DIAMOND = (686, 722, 722, 739, 760, 764)
DIAMOND_BLOCK = (3412, 3610, 3610, 4224, 4272, 4276)
ITEM_PARTICLE = (35, 39, 39, 39, 42, 40)
PIG_AMBIENT = (775, 845, 845, 916, 966, 982)
COMMANDS = (18, 15, 15, 14, 16, 16)
SERVER_DATA = (None, 63, 66, 65, 69, 69)
POSITION = struct.pack(">q", -12345678901234567)
LINES = b"".join(string(line) for line in ("Hello", "", "東京", "§"))
MARKER = string("rift:fixture") + b"finished"
NAME = "WildVisitor"


def take(stream, n):
    raw = stream.read(n)
    assert len(raw) == n
    return raw


def nbt_text(stream):
    return take(stream, int.from_bytes(take(stream, 2), "big")).decode()


def nbt_value(stream, kind):
    if 1 <= kind <= 6:
        return struct.unpack(">" + "bhiqfd"[kind - 1],
                             take(stream, (1, 2, 4, 8, 4, 8)[kind - 1]))[0]
    if kind == 8:
        return nbt_text(stream)
    if kind == 10:
        values = {}
        while child := take(stream, 1)[0]:
            key = nbt_text(stream)
            assert key not in values, key
            values[key] = nbt_value(stream, child)
        return values
    if kind == 9:
        item = take(stream, 1)[0]
        size = int.from_bytes(take(stream, 4), "big")
        return [nbt_value(stream, item) for _ in range(size)]
    if kind in (7, 11, 12):
        return take(stream, int.from_bytes(take(stream, 4), "big") * {7: 1, 11: 4, 12: 8}[kind])
    raise AssertionError(f"Unknown NBT type {kind}")


def definitions():
    """Read the named vanilla records, each stored from its introducing version."""
    stream = io.BytesIO((ROOT / "data/translation/wild.nbt").read_bytes())
    assert take(stream, 3) == b"\x0a\0\0"
    templates = {}
    while take(stream, 1) == b"\x0a":
        protocol, key = nbt_text(stream).split("/", 1)
        start = stream.tell()
        decoded = nbt_value(stream, 10)
        assert decoded["type"] == f"minecraft:{key}"
        templates.setdefault(key, []).append((int(protocol), stream.getvalue()[start:stream.tell()]))
    assert stream.read() == b""
    return templates


REGISTRIES = definitions()


def codec(protocol):
    buf = bytearray(b"\x0a\0\0")
    for key, records in REGISTRIES.items():
        applicable = [raw for first, raw in records if first <= protocol]
        if applicable:
            name = f"minecraft:{key}".encode()
            buf.extend(struct.pack(">BH", 10, len(name)) + name + applicable[-1])
    return bytes(buf) + b"\0"


def spawn(protocol, source, join):
    world = string("minecraft:overworld")
    if protocol == 758:
        raw = REGISTRIES["dimension_type"][0][1]
        element = raw.index(b"\x0a\0\x07element") + 10
        reader = io.BytesIO(raw)
        reader.seek(element)
        nbt_value(reader, 10)
        dimension = b"\x0a\0\0" + raw[element:reader.tell()]
    else:
        dimension = world
    common = dimension + world + POSITION
    if join:
        common += b"\x14\x08\x04\0\1\0\0"
    else:
        mask = 3 if protocol >= 761 else 1
        common += bytes([1, 255, 0, 0, mask])
    if protocol >= 759:
        common += b"\1" + string("minecraft:the_nether") + POSITION if source >= 759 else b"\0"
    if protocol >= 763:
        common += b"\x09" if source >= 763 else b"\0"
    return common


PREFIX = struct.pack(">i", 314) + b"\0\1\xff\1" + string("minecraft:overworld")


def check_world(client, protocol, source):
    pid, body = client.receive()
    assert pid == JOIN[protocol - 758], (protocol, source, pid, body[:72])
    stream = io.BytesIO(body)
    assert take(stream, len(PREFIX)) == PREFIX
    assert take(stream, 3) == b"\x0a\0\0"
    registry = nbt_value(stream, 10)
    assert stream.read() == spawn(protocol, source, True)
    actual = {name.split(":")[1]: {row["name"]: row for row in group["value"]}
              for name, group in registry.items()}
    for key, records in REGISTRIES.items():
        assert (key in actual) == (records[0][0] <= protocol), key
    assert "minecraft:overworld" in actual["dimension_type"]
    biomes = actual["worldgen/biome"]
    if protocol >= 763:
        assert "minecraft:outside_border" in actual["damage_type"]
        assert "minecraft:generic_kill" in actual["damage_type"]
        assert "minecraft:cherry_grove" in biomes
        assert "minecraft:wayfinder" in actual["trim_pattern"]
    if protocol == 762 and source >= 763:
        assert len(actual["trim_pattern"]) == 11
        assert "minecraft:wayfinder" not in actual["trim_pattern"]
    if protocol >= 762:
        assert "has_precipitation" in biomes["minecraft:forest"]["element"]
    else:
        assert "precipitation" in biomes["minecraft:forest"]["element"]
    if protocol >= 759:
        assert "monster_spawn_light_level" in actual["dimension_type"]["minecraft:overworld"]["element"]
    if protocol >= 761 and source < 761:
        expect(client, 103 if protocol == 761 else 107, b"\1" + string("minecraft:vanilla"))
    expect(client, RESPAWN[protocol - 758], spawn(protocol, source, False))


def stack(protocol):
    # A fully named NBT item tag survives the item registry conversion.
    data = bytes(range(256)) * 20
    tag = b"\x0a\0\0\7\0\x04data" + struct.pack(">i", len(data)) + data + b"\0"
    return b"\1" + varint(DIAMOND[protocol - 758]) + b"\x05" + tag


def recipe(protocol):
    shaped = string("minecraft:crafting_shaped") + string("test:diamond")
    category = b"\x03" if protocol >= 761 else b""
    notification = b"\1" if protocol >= 762 else b""
    return b"\1" + shaped + b"\1\1\0" + category + b"\1" + stack(protocol) * 2 + notification


def particle(protocol, entity=False):
    key = ITEM_PARTICLE[protocol - 758]
    index = struct.pack(">i", key) if protocol <= 758 and not entity else varint(key)
    return index + (b"" if entity else b"\0" + bytes(44)) + stack(protocol)


def chunk(protocol):
    block = varint(DIAMOND_BLOCK[protocol - 758])
    # One single-value section then a four-bit local palette section.
    biomes = b"\0\1\0"
    sections = b"\x10\0\0" + block + b"\0" + biomes
    sections += b"\0\1\4\2\0" + block + varint(256) + bytes(2047) + b"\1" + biomes
    light = b"\1" if protocol < 763 else b""
    light += b"\1" + struct.pack(">q", 2) + b"\0\0\0\1" + varint(2048) + bytes([255]) * 2048 + b"\0"
    return struct.pack(">ii", -35, 777) + b"\x0a\0\0\0" + varint(len(sections)) + sections + b"\0" + light


def metadata(protocol):
    serializer = 17 if protocol >= 762 else 16 if protocol == 761 else 15
    return bytes((76, 11, serializer)) + particle(protocol, True) + b"\xff"


def cloud(protocol):
    # Area effect clouds carry a particle in metadata entry 11.
    body = varint(76) + bytes(range(16)) + varint(int(protocol >= 759))
    return int(protocol >= 762), body + bytes(34 if protocol >= 759 else 36)


def server_data(protocol):
    motd = string('{"text":"Wild server"}')
    png = bytes(range(256)) * 36
    if protocol >= 762:
        return motd + b"\1" + varint(len(png)) + png + b"\1"
    icon = string("data:image/png;base64," + base64.b64encode(png).decode())
    return b"\1" + motd + b"\1" + icon + b"\1"


def hurt_packets(peer, protocol):
    # Teleport while riding a vehicle with two other passengers.
    riders = b"\x08\x03\x07" + varint(314) + b"\x0b"
    peer.send(SERVER_DATA[protocol - 758], server_data(protocol))
    if protocol == 761:
        peer.send(25, struct.pack(">iB", 76, 37))
        peer.send(3, b"\x4c\1")
        peer.send(85, riders)
        peer.send(56, bytes(33) + b"\x7b\1")
    else:
        peer.send(0)
        peer.send(24, b"\x4c\x1b\0\0\0")
        peer.send(33, b"\x4c" + struct.pack(">f", -35.0))
        peer.send(0)
        peer.send(89, riders)
        peer.send(60, bytes(33) + b"\x7b")
    argument = string("fixture_delay") + varint(40)
    if protocol >= 762:
        argument += struct.pack(">i", 27)
    peer.send(COMMANDS[protocol - 758], b"\2\0\1\1\2\0" + argument + b"\0")


def check_hurt(client, protocol):
    expect(client, SERVER_DATA[protocol - 758], server_data(protocol))
    riders = b"\x08\x03\x07" + varint(314) + b"\x0b"
    if protocol == 762:
        expect(client, 24, b"\x4c\x1b\0\0\0")
        expect(client, 33, b"\x4c" + bytes(4))
        expect(client, 89, riders)
        expect(client, 89, b"\x08\2\7\x0b")
        expect(client, 60, bytes(33) + b"\x7b")
    else:
        expect(client, 25, struct.pack(">iB", 76, 37))
        expect(client, 3, b"\x4c\1")
        expect(client, 85, riders)
        expect(client, 56, bytes(33) + b"\x7b\0")
    pid, tree = client.receive()
    assert pid == COMMANDS[protocol - 758]
    suffix = tree.split(string("fixture_delay") + varint(40), 1)[1]
    if protocol == 762:
        assert suffix.startswith(bytes(4))
    else:
        assert not suffix.startswith(struct.pack(">i", 27))
    assert string("server") in tree


UUID = bytes(range(16))
STAMP = struct.pack(">qq", 1700000000000, 7156)
PROFILE = UUID + string("River") + b"\1" + string("textures") + string("skin") + b"\1" + string("property")
LABEL = string('{"text":"River"}')
CHAT = string('{"text":"quoted"}')
DECORATED = string('{"translate":"chat.type.text","with":[{"text":"River"},{"text":"quoted"}]}')
FILTERED = string('{"text":"a##b"}')


def sent(protocol, command=False, offset=0):
    text = "dance now" if command else "hello"
    packet = string(text) + STAMP + b"\0"
    if protocol >= 761:
        packet += varint(offset) + bytes(3)
    else:
        packet += b"\0" + (b"\0\0" if protocol >= 760 else b"")
    return (5 if protocol >= 760 else 4) - int(command), packet


def profile(protocol):
    if protocol >= 761:
        return 54, b"\x3d\1" + PROFILE + b"\2\1\x0f\1" + LABEL
    return (55 if protocol == 760 else 52), b"\0\1" + PROFILE + b"\2\x0f\1" + LABEL + b"\0"


def chat_packets(peer, protocol):
    peer.send(*profile(protocol))
    if protocol == 761:
        peer.send(54, b"\x34\1" + UUID + b"\3\x11\0")
        peer.send(24, CHAT + b"\0" + LABEL + b"\0")
        # A filtered packet consumes its delivery offset without exposing
        # any of its contents. Signature bytes here are inert test data.
        for index in range(66):
            hidden = UUID + varint(index) + b"\1" + bytes(256) + string("hidden") + STAMP
            peer.send(49, hidden + b"\0\0\1\0" + LABEL + b"\0")
        expect(peer, 3, varint(65))
    else:
        for i, body in enumerate((b"\3", b"\x11", b"\0"), 1):
            peer.send(55, varint(i) + b"\1" + UUID + body)
        chat = b"\0" + UUID + b"\0" + string("a😀b") + b"\0" + STAMP + b"\0\1" + CHAT
        peer.send(51, chat + b"\2\1" + struct.pack(">q", 4) + b"\0" + LABEL + b"\0")
        peer.send(51, chat + b"\0\0" + LABEL + b"\0")
    peer.send(53 if protocol == 761 else 55, (b"" if protocol == 761 else b"\4") + b"\1" + UUID)
    expect(peer, *sent(protocol, offset=int(protocol == 761)))
    expect(peer, *sent(protocol, command=True))


def check_chat(client, protocol):
    expect(client, *profile(protocol))
    if protocol == 760:
        for i, body in enumerate((b"\3", b"\x11", b"\0"), 1):
            expect(client, 55, varint(i) + b"\1" + UUID + body)
        expect(client, 98, DECORATED + b"\0")
        expect(client, 55, b"\4\1" + UUID)
    else:
        for mask, body in ((4, b"\3"), (16, b"\x11"), (32, b"\0")):
            expect(client, 54, varint(mask) + b"\1" + UUID + body)
        expect(client, 24, FILTERED + b"\0" + LABEL + b"\0")
        expect(client, 24, CHAT + b"\0" + LABEL + b"\0")
        expect(client, 53, b"\1" + UUID)
    client.send(*sent(protocol))
    client.send(*sent(protocol, command=True))


def early_chat_packets(peer, protocol):
    peer.send(*profile(protocol))
    if protocol == 759:
        peer.send(63, b"\0\0\1")
        peer.send(95, CHAT + b"\2")
        peer.send(95, CHAT + b"\7")
        message = string('{"text":"signed content"}') + b"\1" + CHAT + b"\0" + UUID + LABEL
        peer.send(48, message + b"\0" + STAMP + b"\0")
    else:
        peer.send(66, b"\0\0\1\1")
        peer.send(98, CHAT + b"\1")
        peer.send(98, CHAT + b"\0")
        peer.send(51, b"\0" + UUID + b"\0" + string("plain") + b"\1" + CHAT + STAMP + b"\0\0\0\0" + LABEL + b"\0")
    expect(peer, *sent(protocol))
    expect(peer, *sent(protocol, command=True))


def check_early_chat(client, protocol):
    expect(client, *profile(protocol))
    if protocol == 759:
        # The older "system" and "game_info" entries are appended after
        # the seven entries already allocated by the newer backend.
        expect(client, 63, b"\0\0\0")
        expect(client, 95, CHAT + b"\x08")
        expect(client, 95, CHAT + b"\7")
        expect(client, 95, DECORATED + b"\7")
    else:
        expect(client, 66, b"\0\0\0\0")
        expect(client, 98, CHAT + b"\1")
        expect(client, 98, CHAT + b"\0")
        expect(client, 98, DECORATED + b"\0")
    client.send(*sent(protocol))
    client.send(*sent(protocol, command=True))


def classic_packets(peer, protocol, visitor):
    """Cover both the first edge alone and the full five-stage route."""
    if protocol == 758:
        peer.send(15, CHAT + b"\2" + UUID)
        peer.send(15, DECORATED + b"\0" + UUID)
        if visitor == 759:
            peer.send(3, b"\x31" + UUID + b"\x19" + POSITION + b"\0")
        expect(peer, 3, string("hello"))
        expect(peer, 3, string("/dance now"))
        expect(peer, 26, b"\2" + POSITION + b"\1")
        peer.send(8, POSITION + b"\1\2\1")
        expect(peer, 47, b"\0")
        return
    if protocol == 759:
        peer.send(95, CHAT + b"\2")
        peer.send(48, CHAT + b"\0\0" + UUID + LABEL + b"\0" + STAMP + b"\0")
        peer.send(0, painting())
        peer.send(77, b"\x31\x08\x16\x1d\xff")
    else:
        peer.send(100, CHAT + b"\1")
        peer.send(53, UUID + b"\0\0" + string("plain") + STAMP + b"\0\1" + CHAT + b"\0\0" + LABEL + b"\0")
    previous = 0
    chat_id, tail = (4, 2) if protocol == 759 else (5, 5)
    for expected, line in ((chat_id, "hello"), (chat_id - 1, "dance now")):
        pid, body = peer.receive()
        assert pid == expected and body.startswith(string(line))
        stamp, salt = struct.unpack(">qq", body[len(string(line)):-tail])
        assert stamp >= previous and stamp > 0 and salt == 0 and body.endswith(bytes(tail))
        previous = stamp
    action = 28 if protocol == 759 else 29
    expect(peer, action, b"\0" + POSITION + b"\1\0")
    expect(peer, action, b"\2" + POSITION + b"\1\0")
    peer.send(9 if protocol == 759 else 10, POSITION + b"\1")


def painting():
    position = int.from_bytes(POSITION, "big")
    x, y, z = position >> 38, position & 4095, (position >> 12) & 67108863
    if x >= 33554432:
        x -= 67108864
    if z >= 33554432:
        z -= 67108864
    if y >= 2048:
        y -= 4096
    return b"\x31" + UUID + b"\x3f" + struct.pack(">ddd", x, y, z) + b"\0\0\0\3" + bytes(6)


def check_classic(client, protocol, target):
    if protocol == 758:
        expect(client, 15, CHAT + b"\2" + bytes(16))
        legacy = b"\0" + UUID if target == 759 else b"\1" + bytes(16)
        expect(client, 15, DECORATED + legacy)
        if target == 759:
            expect(client, 3, b"\x31" + UUID + b"\x19" + POSITION + b"\0")
        client.send(3, string("hello"))
        client.send(3, string("/dance now"))
        client.send(26, b"\0" + POSITION + b"\1")
        expect(client, 8, POSITION + b"\0\0\1")
        client.send(26, b"\2" + POSITION + b"\1")
        expect(client, 12, POSITION + b"\1")
        expect(client, 8, POSITION + b"\1\2\1")
        return
    if protocol == 759:
        expect(client, 95, CHAT + b"\2")
        expect(client, 95, DECORATED + b"\1")
        expect(client, 0, painting())
        expect(client, 77, b"\x31\x08\x16\x1d\xff")
    else:
        expect(client, 100, CHAT + b"\1")
        expect(client, 100, DECORATED + b"\0")
    client.send(*sent(protocol))
    client.send(*sent(protocol, command=True))
    ack = 5 if protocol == 759 else 6
    client.send(28 if protocol == 759 else 29, b"\2" + POSITION + b"\1\7")
    expect(client, 9 if protocol == 759 else 10, POSITION + b"\1")
    expect(client, ack, b"\7")
    client.send(49 if protocol == 759 else 50, b"\0\x08")
    expect(client, ack, b"\x08")


def expect(peer, packet, data):
    pid, body = peer.receive()
    assert (pid, body) == (packet, data), (pid, packet, len(body), len(data), body[:72], data[:72])


class WildBackend(Backend):
    def __init__(self, protocol, visitor):
        self.version = protocol
        self.visitor = visitor
        self.done = False
        super().__init__("wild", threshold=128)

    def session(self, sock):
        with Client.__new__(Client) as peer:
            peer.socket, peer.reader = sock, sock.makefile("rb")
            peer.threshold = None
            peer.compressed_packets = peer.sent_compressed_packets = 0
            peer.deadline = time.monotonic() + 20
            pid, payload = peer.receive()
            fields = io.BytesIO(payload)
            v = self.version
            i = v - 758
            assert pid == 0 and read_varint(fields) == v
            take(fields, read_varint(fields) + 2)
            assert read_varint(fields) == 2 and fields.read() == b""
            expect(peer, 0, login_start(NAME, offline(NAME), v))
            peer.send(3, varint(self.threshold))
            peer.threshold = self.threshold
            peer.send(2, offline(NAME).bytes + string(NAME) + (b"\0" if v >= 759 else b""))
            peer.send(JOIN[i], PREFIX + codec(v) + spawn(v, v, True))
            peer.send(RESPAWN[i], spawn(v, v, False))
            peer.send(SLOT[i], b"\0\1\0\2" + stack(v))
            peer.send(RECIPES[i], recipe(v))
            peer.send(CHUNK[i], chunk(v))
            peer.send(PARTICLES[i], particle(v))
            peer.send(*cloud(v))
            peer.send(METADATA[i], metadata(v))
            if {self.visitor, v} == {761, 762}:
                hurt_packets(peer, v)
            if {self.visitor, v} == {760, 761}:
                chat_packets(peer, v)
            if {self.visitor, v} == {759, 760}:
                early_chat_packets(peer, v)
            if {self.visitor, v} in ({758, 759}, {758, 763}):
                classic_packets(peer, v, self.visitor)
            peer.send(SIGN[i], POSITION + (b"\0" if v >= 763 else b""))
            expect(peer, EDIT[i], POSITION + (b"\0" if v >= 763 else b"") + LINES)
            expect(peer, CREATIVE[i], b"\0\x24" + stack(v))
            assert peer.compressed_packets > 0
            self.done = True
            peer.send(PAYLOAD[i], MARKER)
            peer.receive()


def exercise(binary, visitor, target):
    server = WildBackend(target, visitor)
    with network(binary, server, commands=True) as port:
        with Client(port, 2, visitor) as client:
            client.send(0, login_start(NAME, offline(NAME), visitor))
            pid, login = client.receive()
            if pid == 3:
                client.threshold = read_varint(io.BytesIO(login))
                pid, login = client.receive()
            assert pid == 2 and login == offline(NAME).bytes + string(NAME) + (b"\0" if visitor >= 759 else b""), (pid, login)
            i = visitor - 758
            check_world(client, visitor, target)
            expect(client, SLOT[i], b"\0\1\0\2" + stack(visitor))
            expect(client, RECIPES[i], recipe(visitor))
            expect(client, CHUNK[i], chunk(visitor))
            expect(client, PARTICLES[i], particle(visitor))
            expect(client, *cloud(visitor))
            expect(client, METADATA[i], metadata(visitor))
            if {visitor, target} == {761, 762}:
                check_hurt(client, visitor)
            if {visitor, target} == {760, 761}:
                check_chat(client, visitor)
            if {visitor, target} == {759, 760}:
                check_early_chat(client, visitor)
            if {visitor, target} in ({758, 759}, {758, 763}):
                check_classic(client, visitor, target)
            expect(client, SIGN[i], POSITION + (b"\1" if visitor >= 763 else b""))
            if visitor >= 763:
                # A write to the synthetic back must never reach 1.19.
                client.send(EDIT[i], POSITION + b"\0" + LINES)
            client.send(EDIT[i], POSITION + (b"\1" if visitor >= 763 else b"") + LINES)
            client.send(CREATIVE[i], b"\0\x24" + stack(visitor))
            expect(client, PAYLOAD[i], MARKER)
            assert server.done and client.compressed_packets > 0
    print(f"wild {visitor} -> {target} ok", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    for distance in range(1, 6):
        for old in range(758, 764 - distance):
            for visitor, target in ((old, old + distance), (old + distance, old)):
                exercise(args.binary.resolve(), visitor, target)


if __name__ == "__main__":
    main()
