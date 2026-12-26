#!/usr/bin/env python3
"""Exercise 1.20.x translation with independent peers and compressed TCP frames."""

import argparse
import io
import json
from pathlib import Path
import struct
import time

from minecraft import Client, PROTOCOLS, login_start, read_varint, string, varint
from network_gyr import world
from presentation_gyr import component, mutf, nbt, read_string
from proxy import Backend, offline
from translate_wire import network


PAIRS = ((765, 764), (764, 765), (766, 765), (765, 766), (764, 766), (766, 764))
GRASS = {764: 173, 765: 194, 766: 195}
PACK_ID = bytes(range(16))
PACK_URL = "https://example.test/pack.zip"
SPAWN = struct.pack(">qf", 0x123456780, 45.0)


def expect(peer, packet, data=None):
    got, body = peer.receive()
    assert got == packet, (packet, got, body[:160])
    if data is not None:
        assert body == data, (got, data[:160], body[:160], len(data), len(body))
    return body


def nbt_string(name):
    raw = name.encode()
    return struct.pack(">H", len(raw)) + raw


def text(v, name):
    return string(json.dumps(name)) if v == 764 else b"\x08" + nbt_string(name)


def pack(v):
    start = PACK_ID if v >= 765 else b""
    return start + string(PACK_URL) + string("") + b"\0\1" + text(v, "Test pack")


def tags(v):
    # A large payload forces the compressed path and a full packet rewrite.
    return (b"\1" + string("minecraft:item") + b"\1" + string("minecraft:test")
            + varint(2048) + varint(GRASS[v]) * 2048)


def stack(v):
    if v == 766:
        return b"\x03" + varint(GRASS[v]) + b"\0\0"
    return b"\x01" + varint(GRASS[v]) + b"\x03\0"


def chunk(state):
    # A section with a one-entry block palette and a single biome.
    content = b"\0\1\0" + varint(state) + b"\0\0\1\0"
    return bytes(8) + b"\x0a\0" + varint(len(content)) + content + bytes(7)


def framed_entity(v):
    kind = {764: 36, 765: 37, 766: 40}[v]
    return b"\x2a" + bytes(16) + varint(kind) + bytes(27) + b"\1" + bytes(6)


def body_chat(v):
    return text(v, "Hello") + b"\1"


def hover_card(v):
    contents = {"id": "minecraft:diamond_sword"}
    if v == 766:
        contents["components"] = {
            "minecraft:damage": 7,
            "minecraft:custom_name": '{"text":"Blade"}',
            "minecraft:lore": ['"first"'],
        }
        contents["count"] = 1
    else:
        contents["tag"] = """{Damage:7,display:{Name:'{"text":"Blade"}',Lore:['"first"']}}"""
    return {"text": "Inspect", "hoverEvent": {"action": "show_item", "contents": contents}}


def hover_wire(v):
    # This fixture uses only ASCII strings, ints, compounds and string lists.
    def encode(value):
        if isinstance(value, str):
            return 8, nbt_string(value)
        if isinstance(value, int):
            return 3, struct.pack(">i", value)
        if isinstance(value, list):
            return 9, struct.pack(">Bi", 8, len(value)) + b"".join(map(nbt_string, value))
        result = bytearray()
        for key, entry in value.items():
            kind, payload = encode(entry)
            result += bytes([kind]) + nbt_string(key) + payload
        return 10, result + b"\0"

    card = hover_card(v)
    payload = string(json.dumps(card)) if v == 764 else b"\x0a" + encode(card)[1]
    return payload + b"\0"


def pack_uuid(url):
    def fnv(seed):
        for byte in url.encode():
            seed = ((seed ^ byte) * 0x100000001B3) & ((1 << 64) - 1)
        return seed

    high = fnv(0xCBF29CE484222325) & ~0xF000 | 0x3000
    low = fnv(0x6C62272E07BB0142) & ~(3 << 62) | (2 << 62)
    return struct.pack(">QQ", high, low)


FEATURES = {764: 7, 765: 8, 766: 12}
PUSH = {764: 6, 765: 7, 766: 9}
TAGS = {764: 8, 765: 9, 766: 13}
CREATIVE = {764: 46, 765: 47, 766: 50}
EQUIPMENT = {764: 87, 765: 89, 766: 91}
SPAWN_ID = {764: 82, 765: 84, 766: 86}
ENTITY_DATA = {764: 84, 765: 86, 766: 88}
FINISH = {764: 2, 765: 2, 766: 3}
PACK_STATUS = {764: 5, 765: 5, 766: 6}
DIMENSIONS = "minecraft:dimension_type"
CUSTOM = "rift:void"
REGISTRIES = [
    "worldgen/biome", "chat_type", "trim_pattern", "trim_material",
    "wolf_variant", "dimension_type", "damage_type", "banner_pattern",
]


def codec():
    # Deliberately put the custom dimension first, despite its explicit ID of 1.
    body = (b"\x0a\x0a" + nbt_string(DIMENSIONS) + b"\x08" + nbt_string("type")
            + nbt_string(DIMENSIONS) + b"\x09" + nbt_string("value") + b"\x0a" + struct.pack(">i", 2))
    for name, pos in ((CUSTOM, 1), ("minecraft:overworld", 0)):
        body += (b"\x08" + nbt_string("name") + nbt_string(name)
                 + b"\x03" + nbt_string("id") + struct.pack(">i", pos)
                 + b"\x0a" + nbt_string("element") + b"\0\0")
    return body + b"\0\0"


def registry():
    return (string(DIMENSIONS) + b"\2" + string("minecraft:overworld") + b"\1\x0a\0"
            + string(CUSTOM) + b"\1\x0a\0")


def verify_split(peer):
    for registry_name in REGISTRIES:
        stream = io.BytesIO(expect(peer, 7))
        assert read_string(stream) == "minecraft:" + registry_name
        names = []
        for _ in range(read_varint(stream)):
            names.append(read_string(stream))
            assert stream.read(1) == b"\1"
            assert isinstance(nbt(stream), dict)
        assert not stream.read()
        if registry_name == "dimension_type":
            assert names[:2] == ["minecraft:overworld", CUSTOM]
        if registry_name == "wolf_variant":
            assert len(names) == 9 and "minecraft:pale" in names


def verify_combined(peer):
    stream = io.BytesIO(expect(peer, 5))
    result = nbt(stream)
    assert not stream.read()
    assert len(result) == 6 and "minecraft:worldgen/biome" in result
    assert result[DIMENSIONS]["value"][1] == {"name": CUSTOM, "id": 1, "element": {}}


def login_world(v):
    data = world(v, 42)[0]
    # Replace the dimension type but leave the advertised world name intact.
    prefix = struct.pack(">i", 42) + b"\0\1" + string("minecraft:overworld") + bytes([20, 2, 2, 0, 1, 0])
    assert data.startswith(prefix)
    offset = len(prefix)
    if v < 766:
        return prefix + string(CUSTOM) + data[offset + len(string("minecraft:overworld")):]
    return prefix + b"\1" + data[offset + 1:]


def chunk_state(c, v):
    if v == 764:
        return 21082, 22316
    if c == 764:
        return 24692, 7417
    return 26574, 26574


def named_stack(v):
    """A sword with a server-authored name, and durability."""
    if v == 766:
        return (b"\1" + varint(837) + b"\2\0\3\x2a\5" + text(v, "Blade"))
    return (b"\1" + varint(797 if v == 764 else 834) + b"\1\x0a\3" + nbt_string("Damage") + struct.pack(">i", 42)
            + b"\x0a" + nbt_string("display") + b"\x08" + nbt_string("Name")
            + nbt_string('"Blade"') + b"\0\0")


# Thirteen pairs of vanilla /give results from Rift's 1.20.4 and 1.20.6
# item captures. Keep the packets as recorded. Component and compound
# ordering is not significant, so compare decoded fields in both directions.
STACKS = [
    (
        "diamond_sword",
        bytes.fromhex(
            "01c206010a03000644616d6167650000000003000948696465466c61677300000001030009726966745f706169720000"
            "000409000c456e6368616e746d656e74730a000000020200036c766c0003080002696400136d696e6563726166743a73"
            "686172706e657373000200036c766c0002080002696400146d696e6563726166743a756e627265616b696e670000"
        ),
        bytes.fromhex(
            "01c5060200090216020d0300000a030009726966745f706169720000000400"
        ),
    ),
    (
        "stick",
        bytes.fromhex(
            "01cc06010a030009726966745f70616972000000070a0007646973706c61790900044c6f726508000000020003226122"
            "001b7b2274657874223a2262222c226974616c6963223a66616c73657d0800044e616d65001a7b2274657874223a224e"
            "222c22636f6c6f72223a22726564227d0000"
        ),
        bytes.fromhex(
            "01cf060300050a080005636f6c6f7200037265640800047465787400014e000702080001610a08000474657874000162"
            "0100066974616c69630000000a030009726966745f706169720000000700"
        ),
    ),
    (
        "stick",
        bytes.fromhex(
            "01cc06010a030009726966745f706169720000000d0900124174747269627574654d6f646966696572730a0000000106"
            "0006416d6f756e743ff0000000000000080004536c6f7400046865616408000d4174747269627574654e616d6500176d"
            "696e6563726166743a67656e657269632e61726d6f720300094f7065726174696f6e000000000b000455554944000000"
            "04000000010000000200000003000000040800044e616d650004726966740000"
        ),
        bytes.fromhex(
            "01cf0602000c01000000000100000002000000030000000404726966743ff0000000000000000701000a030009726966"
            "745f706169720000000d00"
        ),
    ),
    (
        "iron_chestplate",
        bytes.fromhex(
            "01de06010a03000644616d616765000000000a00045472696d0800086d6174657269616c000e6d696e6563726166743a"
            "676f6c640800077061747465726e000f6d696e6563726166743a636f6173740003000948696465466c61677300000080"
            "030009726966745f706169720000000f00"
        ),
        bytes.fromhex(
            "01e106020023050100000a030009726966745f706169720000000f00"
        ),
    ),
    (
        "crossbow",
        bytes.fromhex(
            "019e09010a0900124368617267656450726f6a656374696c65730a000000010800026964000f6d696e6563726166743a"
            "6172726f77010005436f756e74010003000644616d616765000000000100074368617267656401030009726966745f70"
            "6169720000001200"
        ),
        bytes.fromhex(
            "01a50902001d0101a1060000000a030009726966745f706169720000001200"
        ),
    ),
    (
        "written_book",
        bytes.fromhex(
            "01be08010a03000a67656e65726174696f6e0000000109000570616765730800000002000d7b2274657874223a227031"
            "227d000422703222030009726966745f7061697200000017080006617574686f720001410800057469746c6500015401"
            "00087265736f6c7665640100"
        ),
        bytes.fromhex(
            "01c4080200220154000141010208000270310008000270320001000a030009726966745f706169720000001700"
        ),
    ),
    (
        "firework_rocket",
        bytes.fromhex(
            "01d108010a030009726966745f706169720000001d0a000946697265776f726b73010006466c696768740209000a4578"
            "706c6f73696f6e730a0000000101000454797065040b0006436f6c6f7273000000020000000100000002010005547261"
            "696c010b000a46616465436f6c6f72730000000100000003010007466c69636b657201000000"
        ),
        bytes.fromhex(
            "01d80802002d02010402000000010000000201000000030101000a030009726966745f706169720000001d00"
        ),
    ),
    (
        "player_head",
        bytes.fromhex(
            "01ca08010a030009726966745f706169720000001f0a000a536b756c6c4f776e65720b00024964000000040000000100"
            "00000200000003000000040a000a50726f7065727469657309000874657874757265730a0000000108000556616c7565"
            "00046533303d00000800044e616d650004526966740000"
        ),
        bytes.fromhex(
            "01d10802002e010452696674010000000100000002000000030000000401087465787475726573046533303d00000a03"
            "0009726966745f706169720000001f00"
        ),
    ),
    (
        "potion",
        bytes.fromhex(
            "01e307010a090015637573746f6d5f706f74696f6e5f656666656374730a000000010300086475726174696f6e000000"
            "64010009616d706c69666965720101000973686f775f69636f6e000800026964000f6d696e6563726166743a73706565"
            "6400030011437573746f6d506f74696f6e436f6c6f72000000ff080006506f74696f6e00126d696e6563726166743a73"
            "7472656e677468030009726966745f706169720000002000"
        ),
        bytes.fromhex(
            "01e60702001f012201000000ff0100016400010000000a030009726966745f706169720000002000"
        ),
    ),
    (
        "chest",
        bytes.fromhex(
            "01aa02010a030009726966745f70616972000000270a000e426c6f636b456e746974795461670900054974656d730a00"
            "000002010004536c6f74010800026964000f6d696e6563726166743a73746f6e65010005436f756e740300010004536c"
            "6f7400080002696400176d696e6563726166743a6469616d6f6e645f73776f7264010005436f756e74010a0003746167"
            "03000644616d6167650000000300000000"
        ),
        bytes.fromhex(
            "01ab020200330201c5060100030303010000000a030009726966745f706169720000002700"
        ),
    ),
    (
        "shield",
        bytes.fromhex(
            "018309010a03000644616d61676500000000030009726966745f706169720000002a0a000e426c6f636b456e74697479"
            "5461670900085061747465726e730a000000010800075061747465726e00027473030005436f6c6f720000000b000300"
            "04426173650000000e0000"
        ),
        bytes.fromhex(
            "018a090300310e3001250b000a030009726966745f706169720000002a00"
        ),
    ),
    (
        "diamond_sword",
        bytes.fromhex(
            "01c206010a01000b556e627265616b61626c650103000644616d6167650000000003000948696465466c616773000000"
            "27030009726966745f706169720000003509000c456e6368616e746d656e74730a000000010200036c766c0001080002"
            "696400136d696e6563726166743a73686172706e6573730000"
        ),
        bytes.fromhex(
            "01c506050009010d010004000e0c0202cb3f55d3645c4f38a4979c13a33db5cf0f576561706f6e206d6f646966696572"
            "4018000000000000000104fa233e1c41804865b01bbcce9785aca30f576561706f6e206d6f646966696572c003333340"
            "000000000100000a030009726966745f706169720000003500"
        ),
    ),
    (
        "diamond_sword",
        bytes.fromhex(
            "01c206010a03000644616d6167650000000003000948696465466c61677300000002030009726966745f706169720000"
            "003d00"
        ),
        bytes.fromhex(
            "01c50602000c0202cb3f55d3645c4f38a4979c13a33db5cf0f576561706f6e206d6f6469666965724018000000000000"
            "000104fa233e1c41804865b01bbcce9785aca30f576561706f6e206d6f646966696572c003333340000000000100000a"
            "030009726966745f706169720000003d00"
        ),
    ),
]


def item_tag(stream, kind=None):
    if kind is None:
        kind = stream.read(1)[0]
    if kind == 0:
        return None
    if kind == 10:
        values = {}
        while child := stream.read(1)[0]:
            key = mutf(stream)
            assert key not in values, key
            values[key] = item_tag(stream, child)
        return values
    if kind == 9:
        item, count = struct.unpack(">BI", stream.read(5))
        return [item_tag(stream, item) for _ in range(count)]
    if kind == 11:
        length, = struct.unpack(">I", stream.read(4))
        return struct.unpack(f">{length}i", stream.read(length * 4))
    if kind == 7:
        length, = struct.unpack(">I", stream.read(4))
        return stream.read(length)
    return nbt(stream, kind)


def normalize_text(value):
    if isinstance(value, dict) and list(value) == ["text"]:
        return value["text"]
    return value


def old_item(stream):
    assert stream.read(1) == b"\1"
    item, amount = read_varint(stream), stream.read(1)[0]
    tag = item_tag(stream) or {}
    if tag.get("Damage") == 0:
        tag.pop("Damage")
    if "pages" in tag:
        tag["pages"] = [normalize_text(json.loads(p)) for p in tag["pages"]]
    if "display" in tag:
        display = tag["display"]
        if "Name" in display:
            display["Name"] = normalize_text(json.loads(display["Name"]))
        if "Lore" in display:
            display["Lore"] = [normalize_text(json.loads(p)) for p in display["Lore"]]
    if "Enchantments" in tag:
        tag["Enchantments"].sort(key=lambda obj: obj["id"])
    if "Items" in tag.get("BlockEntityTag", {}):
        tag["BlockEntityTag"]["Items"].sort(key=lambda obj: obj["Slot"])
    for effect in tag.get("custom_potion_effects", []):
        effect.setdefault("ambient", 0)
        effect.setdefault("show_particles", 1)
    return item, amount, tag


def new_item(stream):
    amount = read_varint(stream)
    if amount == 0:
        return None
    item = read_varint(stream)
    added, removed = read_varint(stream), read_varint(stream)
    data = {}
    for _ in range(added):
        key = read_varint(stream)
        assert key not in data, key
        if key in (0, 5):
            value = normalize_text(item_tag(stream))
        elif key in (3, 4, 49):
            value = read_varint(stream)
        elif key == 7:
            value = [normalize_text(item_tag(stream)) for _ in range(read_varint(stream))]
        elif key == 9:
            levels = [(read_varint(stream), read_varint(stream)) for _ in range(read_varint(stream))]
            value = sorted(levels), stream.read(1)
        elif key == 12:
            modifiers = []
            for _ in range(read_varint(stream)):
                modifiers.append((read_varint(stream), stream.read(16), read_string(stream),
                                  stream.read(8), read_varint(stream), read_varint(stream)))
            value = modifiers, stream.read(1)
        elif key == 14:
            value = True
        elif key in (29, 51):
            value = [new_item(stream) for _ in range(read_varint(stream))]
        elif key == 31:
            potion = read_varint(stream) if stream.read(1) == b"\1" else None
            color = stream.read(4) if stream.read(1) == b"\1" else None
            effects = []
            for _ in range(read_varint(stream)):
                effect = read_varint(stream), read_varint(stream), read_varint(stream), stream.read(3)
                assert stream.read(1) == b"\0"
                effects.append(effect)
            value = potion, color, effects
        elif key == 34:
            title = read_string(stream)
            assert stream.read(1) == b"\0"
            author, generation = read_string(stream), read_varint(stream)
            pages = []
            for _ in range(read_varint(stream)):
                pages.append(normalize_text(item_tag(stream)))
                assert stream.read(1) == b"\0"
            value = title, author, generation, pages, stream.read(1)
        elif key == 35:
            value = read_varint(stream), read_varint(stream), stream.read(1)
        elif key == 45:
            flight = read_varint(stream)
            stars = []
            for _ in range(read_varint(stream)):
                stars.append((read_varint(stream), stream.read(4 * read_varint(stream)),
                              stream.read(4 * read_varint(stream)), stream.read(2)))
            value = flight, stars
        elif key == 46:
            name = read_string(stream) if stream.read(1) == b"\1" else None
            uuid = stream.read(16) if stream.read(1) == b"\1" else None
            properties = []
            for _ in range(read_varint(stream)):
                field, text = read_string(stream), read_string(stream)
                signature = read_string(stream) if stream.read(1) == b"\1" else None
                properties.append((field, text, signature))
            value = name, uuid, properties
        elif key == 48:
            value = [(read_varint(stream), read_varint(stream)) for _ in range(read_varint(stream))]
        else:
            raise AssertionError(f"unexpected item component {key}")
        data[key] = value
    return item, amount, data, [read_varint(stream) for _ in range(removed)]


def verify_item(version, name, actual, expected):
    def decode(payload):
        stream = io.BytesIO(payload)
        value = new_item(stream) if version == 766 else old_item(stream)
        assert not stream.read(), (version, name, payload.hex())
        return value

    got, want = decode(actual), decode(expected)
    assert got == want, (version, name, got, want)


class ArmoredBackend(Backend):
    def __init__(self, version, client):
        self.version = version
        self.client_version = client
        super().__init__("armored", threshold=128)

    def session(self, sock):
        with Client.__new__(Client) as peer:
            peer.socket, peer.reader = sock, sock.makefile("rb")
            peer.threshold = None
            peer.compressed_packets = peer.sent_compressed_packets = 0
            peer.deadline = time.monotonic() + 15
            peer.read_timeout = 6
            v, c = self.version, self.client_version
            data = io.BytesIO(expect(peer, 0))
            assert read_varint(data) == v
            data.read(read_varint(data) + 2)
            assert read_varint(data) == 2 and not data.read()
            expect(peer, 0, login_start("Tester", offline("Tester"), v))
            peer.send(3, varint(self.threshold))
            peer.threshold = self.threshold
            peer.send(2, offline("Tester").bytes + string("Tester") + b"\0" + (b"\1" if v == 766 else b""))
            expect(peer, 3, b"")
            self.configure(peer, v, c)
            self.play(peer, v, c)

    def configure(self, peer, v, c):
        if v == 766:
            peer.send(14, b"\1" + string("minecraft") + string("core") + string("1.20.6"))
            expect(peer, 7, b"\0")
            peer.send(0, string("rift:empty"))
            expect(peer, 1, string("rift:empty") + b"\0")
            peer.send(7, registry())
            for value in (b"old", b"new"):
                peer.send(10, string("rift:key") + varint(len(value)) + value)
            peer.send(0, string("rift:key"))
            expect(peer, 1, string("rift:key") + b"\1\3new")
        else:
            peer.send(5, codec())
        peer.send(FEATURES[v], b"\1" + string("minecraft:vanilla"))
        if v >= 765:
            peer.send(PUSH[v] - 1, b"\0")
        peer.send(PUSH[v], pack(v))
        expect(peer, PACK_STATUS[v], (PACK_ID if v >= 765 else b"") + b"\3")
        peer.send(TAGS[v], tags(v))
        peer.send(FINISH[v])
        expect(peer, FINISH[v], b"")

    def play(self, peer, v, c):
        ids = PROTOCOLS[v]
        peer.send(ids["join"], login_world(v))
        if v == 766:
            peer.send(22, string("rift:key"))
            expect(peer, 17, string("rift:key") + b"\1\3new")
        peer.send(SPAWN_ID[v], SPAWN)
        if v >= 765:
            peer.send(34 if v == 766 else 32, b"\r" + bytes(4))
        peer.send(ids["system_chat"], body_chat(v))
        peer.send(ids["system_chat"], hover_wire(v))
        peer.send(1, framed_entity(v))
        peer.send(ENTITY_DATA[v], b"\x2a\2\6\1" + text(v, "Name") + b"\xff")
        peer.send(ids["chunk"], chunk(chunk_state(c, v)[0]))
        if v == 766:
            # Only the body slot. Older clients must see no packet here.
            peer.send(EQUIPMENT[v], b"\x2a\x06" + stack(v))
        body_slot = b"\x86" + stack(v) if v == 766 else b""
        peer.send(EQUIPMENT[v], b"\x2a\x80" + stack(v) + body_slot + b"\1\0")
        for factory in (stack, named_stack):
            peer.send(21, b"\0\7\0\1" + factory(v))
            expect(peer, CREATIVE[v], b"\0\1" + factory(v))
        if min(c, v) == 765:
            for name, old, new in STACKS:
                packet = new if v == 766 else old
                peer.send(21, b"\0\7\0\1" + packet)
                reply = expect(peer, CREATIVE[v])
                assert reply[:2] == b"\0\1"
                verify_item(v, name, reply[2:], packet)
        peer.send(ids["keepalive"], bytes(range(8)))
        expect(peer, ids["keepalive_reply"], bytes(range(8)))
        expect(peer, ids["server_payload"], string("example:test") + b"finish")
        peer.send(ids["payload"], string("example:test") + b"ok")
        peer.receive()


def configure(client, c, v):
    if c == 766:
        verify_split(client)
    elif v != 766:
        expect(client, 5, codec())
    expect(client, FEATURES[c], b"\1" + string("minecraft:vanilla"))
    if c >= 765:
        expect(client, PUSH[c] - 1, b"\0")
        key = pack_uuid(PACK_URL) if v == 764 else PACK_ID
        expect(client, PUSH[c], key + pack(c)[16:])
        if v == 764:
            client.send(PACK_STATUS[c], key + b"\x04")  # downloaded is not final
        client.send(PACK_STATUS[c], key + b"\x03")
    else:
        expect(client, PUSH[c], pack(c))
        client.send(PACK_STATUS[c], b"\3")
    if v == 766:
        verify_combined(client)
    expect(client, TAGS[c], tags(c))
    expect(client, FINISH[c], b"")
    client.send(FINISH[c])


def play(client, c, v):
    ids = PROTOCOLS[c]
    expect(client, ids["join"], login_world(c))
    if c == 766:
        reach = expect(client, 117)
        assert len(reach) == 72 and reach[:3] == b"\x2a\2\6"
    if v == 764:
        expect(client, 34 if c == 766 else 32, b"\r" + bytes(4))
    expect(client, SPAWN_ID[c], SPAWN)
    if c == 764:
        expect(client, 82, SPAWN)
    elif v != 764:
        expect(client, 34 if c == 766 else 32, b"\r" + bytes(4))
    expect(client, ids["system_chat"], body_chat(c))
    card = io.BytesIO(expect(client, ids["system_chat"]))
    assert component(card, c) == hover_card(c)
    assert card.read() == b"\0"
    expect(client, 1, framed_entity(c))
    expect(client, ENTITY_DATA[c], b"\x2a\2\6\1" + text(c, "Name") + b"\xff")
    expect(client, ids["chunk"], chunk(chunk_state(c, v)[1]))
    expect(client, EQUIPMENT[c], b"\x2a\x80" + stack(c) + b"\1\0")
    for factory in (stack, named_stack):
        expect(client, 21, b"\0\7\0\1" + factory(c))
        client.send(CREATIVE[c], b"\0\1" + factory(c))
    if min(c, v) == 765:
        for name, old, new in STACKS:
            item = expect(client, 21)
            assert item[:4] == b"\0\7\0\1"
            verify_item(c, name, item[4:], new if c == 766 else old)
            client.send(CREATIVE[c], b"\0\1" + item[4:])
    expect(client, ids["keepalive"], bytes(range(8)))
    client.send(ids["keepalive_reply"], bytes(range(8)))
    client.send(ids["server_payload"], string("example:test") + b"finish")
    expect(client, ids["payload"], string("example:test") + b"ok")


def exercise(binary, c, v):
    with network(binary, ArmoredBackend(v, c)) as port:
        with Client(port, 2, c) as client:
            client.read_timeout = 6
            client.send(0, login_start("Tester", offline("Tester"), c))
            packet, data = client.receive()
            if packet == 3:
                client.threshold = read_varint(io.BytesIO(data))
                packet, data = client.receive()
            assert packet == 2, (packet, data[:150])
            expected = offline("Tester").bytes + string("Tester") + b"\0"
            if c == 766:
                assert data[:-1] == expected and data[-1] in (0, 1)
            else:
                assert data == expected
            client.send(3)
            configure(client, c, v)
            play(client, c, v)
    print(f"ok: 1.20.x client {c}, backend {v}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    args = parser.parse_args()
    for client_version, backend_version in PAIRS:
        exercise(args.binary.resolve(), client_version, backend_version)
