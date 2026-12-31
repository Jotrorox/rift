#!/usr/bin/env python3
"""Run real, compressed Rift sessions between every two distinct wire versions.

    python3 tests/translate_matrix.py --binary ./rift
    python3 tests/translate_matrix.py --binary ./rift --smoke
    python3 tests/translate_matrix.py --binary ./rift --pair 335 779
    python3 tests/translate_matrix.py --binary ./rift --versions 735-763,765
    python3 tests/translate_matrix.py --binary ./rift --deep
    python3 tests/translate_matrix.py --binary ./rift --deep --concurrent

The two peers are local scripted sockets. One proxy serves the entire matrix
and each backend has its own listening socket and virtual host. No game,
downloads, external accounts or keys are used.
"""
import argparse
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import lru_cache
import io
import json
import lzma
from pathlib import Path
import re
import selectors
import socket
import struct
import time
import traceback
import uuid

import protodef
from bench import idle_metrics, metrics
from minecraft import (Client, PROTOCOLS, ROOT, SERVERS, client_settings, login_start,
                       read_varint, string, teleport_acknowledgement, varint)
from network_gyr import bungee_ids, settings_id
from proxy import offline, proxy
from translate_wild import nbt_value, take

# Keep the coverage explicit. A deleted packet report must fail the full test.
VERSIONS = (335, 338, 340, 393, 401, 404, 477, 480, 485, 490, 498, 573, 575,
            578, 735, 736, 751, 753, 754, 755, 756, 757, 758, 759, 760, 761,
            762, 763, 764, 765, 766, 767, 768, 769, 770, 771, 772, 773, 774,
            775, 776, 777, 778, 779)
NETHER = "minecraft:the_nether"
OVERWORLD = "minecraft:overworld"
WORLDS = (OVERWORLD, NETHER, "minecraft:the_end")
WORLD_LIST = varint(len(WORLDS)) + b"".join(map(string, WORLDS))
SEED = struct.pack(">q", -12345678901234567)
DEATH = string(NETHER) + struct.pack(">q", (21 << 38) | (37 << 12) | 65)
FEATURES = b"\1" + string("minecraft:vanilla")
TAGS = b"\1" + string("minecraft:item") + b"\1" + string("rift:stones") + b"\1\1"
RELEASE = {s["protocol"]: s["version"] for key, s in SERVERS.items() if key.startswith("vanilla")}
THRESHOLD = 12
TIMEOUT = 10


def read_string(src):
    return take(src, read_varint(src)).decode()


def load_registries():
    """Unpack the original vanilla network captures from Rift's registry reports.

    Each big-endian record stores u16 protocol, u16 packet count, then u32
    length + bytes per payload. Up to 763 this is the named Join Game codec,
    then the anonymous configuration codec, then one Registry Data payload
    per registry in reported order. All elements are present, including
    sparse IDs. The expected values are independent of Rift's live mappings.
    """
    raw = lzma.decompress((ROOT / "tests/fixtures/translate_registries.xz").read_bytes())
    src = io.BytesIO(raw)
    records = {}
    while src.tell() < len(raw):
        version, count = struct.unpack(">HH", take(src, 4))
        assert version not in records and (version >= 766 or count == 1)
        records[version] = [take(src, int.from_bytes(take(src, 4), "big")) for _ in range(count)]
    assert set(records) == {p for p in VERSIONS if p >= 735}
    return records


REGISTRIES = load_registries()


@lru_cache(None)
def sparse_trims():
    """Recreate a 1.19.4 hop that filtered out newer smithing templates."""
    header = b"\x09\0\x05value"
    def offset(data):
        return data.index(header, data.index(b"minecraft:trim_pattern")) + len(header)

    original, older = REGISTRIES[763][0], REGISTRIES[762][0]
    stream = io.BytesIO(original)
    stream.seek(offset(original))
    assert take(stream, 1) == b"\x0a"
    count = int.from_bytes(take(stream, 4), "big")
    retained, removed, rows = {}, set(), []
    for _ in range(count):
        start = stream.tell()
        row = nbt_value(stream, 10)
        name = row["name"]
        if name.split(":")[1] in {"host", "raiser", "shaper", "silence", "wayfinder"}:
            removed.add(name)
            continue
        retained[row["id"]] = name
        rows.append(original[start:stream.tell()])
    at = offset(older)
    assert len(removed) == 5 and older[at:at + 5] == bytes(5)
    replacement = b"\x0a" + struct.pack(">I", len(rows)) + b"".join(rows)
    return older[:at] + replacement + older[at + 5:], retained, removed


@lru_cache(None)
def dimension(v):
    # The 1.16.2–1.18.2 Join repeats the selected dimension as a named NBT
    # compound, including its type-specific values and original numeric widths.
    codec = REGISTRIES[v][0]
    start = codec.index(b"\x0a\0\x07element", codec.index(b"minecraft:dimension_type"))
    src = io.BytesIO(codec)
    src.seek(start + 10)
    element = nbt_value(src, 10)
    assert element["effects"] == OVERWORLD
    return b"\x0a\0\0" + codec[start + 10:src.tell()]


def join_body(v, entity, *, filtered_trims=False):
    """A hardcore creative player joining a flat overworld."""
    head = struct.pack(">i", entity)
    if v < 735:
        head += b"\x09" + struct.pack(">i", 0)
        if v < 477:
            head += b"\2"  # Normal difficulty.
        if v >= 573:
            head += SEED
        head += b"\x14" + string("flat")
        return head + (b"\x08" if v >= 477 else b"") + b"\0" + (b"\1" if v >= 573 else b"")
    if v < 764:
        codec = sparse_trims()[0] if filtered_trims else REGISTRIES[v][0]
        head += (b"\x09\xff" if v < 751 else b"\1\1\xff") + WORLD_LIST + codec
        head += dimension(v) if 751 <= v <= 758 else string(OVERWORLD)
        head += string(OVERWORLD) + SEED + b"\x14\x08"
        if v >= 757:
            head += b"\4"
        head += b"\0\1\0\1"  # Reduced debug, death screen, debug, flat.
    else:
        head += b"\1" + WORLD_LIST + b"\x14\x08\4\0\1\0"
        head += string(OVERWORLD) if v < 766 else varint(0)
        head += string(OVERWORLD) + (SEED if v < 778 else b"")
        head += b"\1\0" if v >= 777 else b"\1\xff"
        head += b"\0\1" if v < 778 else b"\1"
    if v >= 759:
        head += b"\1" + DEATH
    if v >= 763:
        head += varint(200)
    if v >= 768:
        head += varint(63)
    if v >= 776:
        head += b"\0"  # Offline mode.
    if v >= 766:
        head += b"\0"  # Secure chat not enforced.
    return head


def compound(src, named):
    prefix = b"\x0a\0\0" if named else b"\x0a"
    assert take(src, len(prefix)) == prefix
    return nbt_value(src, 10)


@dataclass(frozen=True)
class World:
    bottom: int = 0
    height: int = 256
    biome: int = 1
    system_type: int = 1

    @property
    def ground_section(self):
        return (64 - self.bottom) // 16


def read_codec(src, v):
    # A full matrix repeatedly receives the same large registry codec from
    # adjacent releases. Only reuse a parse when every input byte matches.
    pos = src.tell()
    length, world = decode_codec(src.getvalue()[pos:], v)
    src.seek(pos + length)
    return world


@lru_cache(48)
def decode_codec(data, v):
    src = io.BytesIO(data)
    root = compound(src, v < 764)
    if v < 751:
        assert set(WORLDS) <= {d["name"] for d in root["dimension"]}
        return src.tell(), World()
    for name in ("minecraft:dimension_type", "minecraft:worldgen/biome"):
        group = root[name]
        assert group["type"] == name
        entries = group["value"]
        names = {row["name"] for row in entries}
        assert len(entries) == len(names) == len({row["id"] for row in entries})
        assert all(row["element"] for row in entries)
        if name == "minecraft:dimension_type":
            assert set(WORLDS) <= names
        else:
            assert "minecraft:plains" in names
    def by_key(registry, key):
        record, = [r for r in root["minecraft:" + registry]["value"] if r["name"] == key]
        return record

    dim = by_key("dimension_type", OVERWORLD)["element"]
    plains = by_key("worldgen/biome", "minecraft:plains")["id"]
    system = by_key("chat_type", "minecraft:system")["id"] if v == 759 else 1
    return src.tell(), World(dim.get("min_y", 0), dim.get("height", 256), plains, system)


@lru_cache(256)
def read_registry(data):
    src = io.BytesIO(data)
    kind = read_string(src)
    names = []
    overworld = None
    for _ in range(read_varint(src)):
        names.append(read_string(src))
        # This client advertised no known packs. Every entry needs data.
        assert take(src, 1) == b"\1", (kind, names[-1])
        value = nbt_value(src, take(src, 1)[0])
        if kind == "minecraft:dimension_type" and names[-1] == OVERWORLD:
            overworld = value
    assert not src.read() and len(set(names)) == len(names), kind
    return kind, names, overworld


def check_join(data, client, backend, entity, dimensions, world):
    """Decode fields at the receiving version, including every optional tail."""
    src = io.BytesIO(data)
    assert struct.unpack(">i", take(src, 4))[0] == entity, "player entity"
    view = 8 if backend >= 477 else 64
    simulation = 4 if backend >= 757 else view
    seed = SEED if 573 <= backend < 778 else bytes(8)
    if client < 735:
        assert take(src, 1) == b"\x09" and take(src, 4) == bytes(4)
        if client < 477:
            assert take(src, 1) == b"\2"
        if client >= 573:
            assert take(src, 8) == seed
        assert take(src, 1) == b"\x14" and read_string(src) == "flat"
        if client >= 477:
            assert read_varint(src) == view
        assert take(src, 1) == b"\0"
        if client >= 573:
            assert take(src, 1) == b"\1"
        assert not src.read()
        return World()
    if client < 751:
        assert take(src, 1) == b"\x09"
    else:
        assert take(src, 1) == b"\1", "hardcore"
        if client < 764:
            assert take(src, 1) == b"\1", "game mode"
    if client < 764:
        assert take(src, 1) == b"\xff", "previous mode"
    worlds = [read_string(src) for _ in range(read_varint(src))]
    assert set(worlds) == set(WORLDS) and len(worlds) == len(WORLDS), worlds
    if client < 764:
        world = read_codec(src, client)
    else:
        assert read_varint(src) == 20
        assert read_varint(src) == view and read_varint(src) == simulation
        assert take(src, 3) == b"\0\1\0", "world flags"
    if 751 <= client <= 758:
        active = compound(src, True)
        assert active["effects"] == OVERWORLD
        assert active.get("min_y", 0) == world.bottom and active.get("height", 256) == world.height
    elif client < 766:
        assert read_string(src) == OVERWORLD
    else:
        assert dimensions[read_varint(src)] == OVERWORLD
    assert read_string(src) == OVERWORLD
    if client < 778:
        assert take(src, 8) == seed
    if client < 764:
        assert (take(src, 1)[0] if client < 751 else read_varint(src)) == 20
        assert read_varint(src) == view
        if client >= 757:
            assert read_varint(src) == simulation
        assert take(src, 2) == b"\0\1"
    elif client >= 777:
        assert read_varint(src) == 1 and read_varint(src) == 0
    else:
        assert take(src, 2) == b"\1\xff"
    if client < 778:
        assert take(src, 1) == b"\0", "debug"
    assert take(src, 1) == b"\1", "flat"
    if client >= 759:
        assert take(src, 1) == bytes([backend >= 759])
        if backend >= 759:
            assert take(src, len(DEATH)) == DEATH
    if client >= 763:
        assert read_varint(src) == (200 if backend >= 763 else 0)
    if client >= 768:
        assert read_varint(src) == 63
    if client >= 776:
        assert take(src, 1) == b"\0"
    if client >= 766:
        assert take(src, 1) == b"\0"
    assert not src.read(), "trailing Join Game bytes"
    return world


# Many worlds repeat the same registry or terrain byte for byte. Cache only
# those large packets and include protocol, direction and state in the key.
check_large = lru_cache(256)(protodef.validate)


def receive(peer):
    before, threshold = peer.compressed_packets, peer.reading
    pid, received = peer.receive()
    if threshold is not None:
        size = len(varint(pid)) + len(received)
        assert peer.compressed_packets - before == (size >= threshold), ("compression", pid, size)
    check = check_large if len(received) >= 1024 else protodef.validate
    check(peer.protocol, peer.phase, peer.direction, pid, received)
    return pid, received


def expect(peer, expected, body=None):
    pid, received = receive(peer)
    assert pid == expected, f"expected packet {expected}, got {pid} {received[:128]!r}"
    if body is not None:
        assert received == body, f"packet {pid} expected {body[:128]!r}, got {received[:128]!r}"
    return received


def login(front, peer, c, b, name, hostname, port):
    player_id = offline(name)
    expect(peer, 0, varint(b) + string(hostname) + struct.pack(">H", port) + b"\2")
    peer.phase = "login"
    expect(peer, 0, login_start(name, player_id, b))
    peer.send(3, varint(THRESHOLD))
    peer.threshold = THRESHOLD
    properties = b"\1" + string("rift") + string("matrix") + b"\0"
    session = uuid.UUID("88fa7230-9401-4f20-a61b-82a45ba26de1")
    success = (string(str(player_id)) if b < 735 else player_id.bytes) + string(name)
    if b >= 759:
        success += properties
    if b in (766, 767):
        success += bytes([b == 767])
    if b >= 776:
        success += session.bytes
    if b >= 778:
        success += b"\2"  # Compress once this is acknowledged.
    peer.send(2, success)
    expect(front, 3, varint(THRESHOLD))
    front.threshold = THRESHOLD
    src = io.BytesIO(expect(front, 2))
    assert (peer.sent_compressed_packets, front.compressed_packets) == (b < 778, c < 778)
    if c < 735:
        assert read_string(src) == str(player_id)
    else:
        assert take(src, 16) == player_id.bytes
    assert read_string(src) == name
    if c >= 759:
        assert (take(src, len(properties)) == properties if b >= 759 else take(src, 1) == b"\0")
    if c in (766, 767):
        assert take(src, 1) == bytes([b >= 767])
    if c >= 776:
        actual = uuid.UUID(bytes=take(src, 16))
        assert actual == session if b >= 776 else actual.version == 4
    if c >= 778:
        assert take(src, 1) == b"\2"
    assert not src.read()
    if c >= 764:
        front.send(3)
        front.send(0, client_settings(c))
    front.phase = "configuration" if c >= 764 else "play"
    if b >= 764:
        expect(peer, 3, b"")
        peer.phase = "configuration"
        if c >= 764:
            expect(peer, 0, preferences(c, b, initial=True))
    else:
        peer.phase = "play"


def preferences(source, dest, initial=False):
    if initial:
        data = client_settings(dest)
        return data[:-1] + b"\0" if source < 768 <= dest else data
    # Change every shared preference after entering play. Missing preferences
    # default to filtering off, listing on and all particles visible.
    data = string("fr_fr") + bytes([7, 1, 0, 0x35, 0])
    if dest >= 755:
        data += bytes([source >= 755])
    if dest >= 757:
        data += bytes([source < 757])
    if dest >= 768:
        data += bytes([1 if source >= 768 else 0])
    return data


def config_ids(v):
    # Clientbound features, registry, tags and Finish Configuration.
    if v < 766:
        return (7, 5, 8, 2) if v == 764 else (8, 5, 9, 2)
    return (12, 7, 13, 3) if v < 777 else (13, 7, 14, 3)


def check_features(body):
    src = io.BytesIO(body)
    flags = [read_string(src) for _ in range(read_varint(src))]
    assert "minecraft:vanilla" in flags and len(set(flags)) == len(flags) and not src.read()


def check_tags(body, client, backend):
    found = decode_tags(body, client)
    if backend >= 764:
        assert found, "the server's item tag disappeared"


@lru_cache(48)
def decode_tags(body, client):
    src = io.BytesIO(body)
    size = read_varint(src) if client >= 755 else (4 if client >= 477 else 3)
    found = False
    groups = set()
    for i in range(size):
        registry = read_string(src) if client >= 755 else ("block", "item", "fluid", "entity_type")[i]
        assert registry not in groups, registry
        groups.add(registry)
        tags = set()
        for _ in range(read_varint(src)):
            name = read_string(src)
            assert name not in tags, (registry, name)
            tags.add(name)
            ids = [read_varint(src) for _ in range(read_varint(src))]
            if name == "rift:stones":
                assert not found and registry in ("item", "minecraft:item") and ids == [1]
                found = True
    assert not src.read()
    return found


def configure(front, peer, c, b):
    seen = set()
    if b >= 764:
        features, registry, tags, finish = config_ids(b)
        peer.send(features, FEATURES)
        if c >= 764:
            offered = config_ids(c)[0]
            check_features(expect(front, offered))
            seen.add(offered)
        # A legacy client cannot answer configuration keepalives or claim
        # known packs. Its server must still receive both responses.
        challenge = struct.pack(">q", -9123456789)
        peer.send(finish + 1, challenge)
        if c >= 764:
            ping = config_ids(c)[3] + 1
            front.send(ping, expect(front, ping, challenge))
        expect(peer, finish + 1, challenge)
        if b >= 766:
            offer = b"\1" + string("minecraft") + string("core") + string(RELEASE[b])
            peer.send(PROTOCOLS[b]["known_packs"], offer)
            if c >= 766:
                expect(front, PROTOCOLS[c]["known_packs"], offer)
                front.send(7, b"\0")
            expect(peer, 7, b"\0")
        for payload in REGISTRIES[b]:
            peer.send(registry, payload)
        peer.send(tags, TAGS)
        peer.send(finish)
    dimensions = []
    world = World()
    if c >= 764:
        features, registry, tags, finish = config_ids(c)
        groups = {}
        while True:
            pid, body = receive(front)
            if pid == finish:
                assert not body
                break
            assert pid == registry and c >= 766 or pid not in seen, (pid, body[:100])
            seen.add(pid)
            if pid == registry:
                if c >= 766:
                    key, names, overworld = read_registry(body)
                    assert key not in groups, key
                    groups[key] = names
                    if key == "minecraft:dimension_type":
                        assert overworld
                        bottom, height = overworld["min_y"], overworld["height"]
                else:
                    src = io.BytesIO(body)
                    world = read_codec(src, c)
                    assert not src.read()
            elif pid == features:
                check_features(body)
            elif pid == tags:
                check_tags(body, c, b)
            else:
                raise AssertionError(f"unexpected configuration packet {pid} {body[:100]!r}")
        assert seen == {registry, features, tags}, seen
        if c >= 766:
            dimensions = groups["minecraft:dimension_type"]
            assert set(WORLDS) <= set(dimensions)
            if b == 762:
                # The newer registry carries IDs as list positions. Every
                # surviving pattern keeps its ID across the sparse hop.
                patterns = groups["minecraft:trim_pattern"]
                _, retained, removed = sparse_trims()
                assert removed <= set(patterns)
                assert all(patterns[index] == name for index, name in retained.items())
            biomes = groups["minecraft:worldgen/biome"]
            biome = biomes.index("minecraft:plains")
            if b < 757:
                # Splitting a sparse codec into dense packets must preserve
                # the source indices, including those above the first gap.
                assert biomes[173] == "minecraft:basalt_deltas"
                if b >= 751:
                    biome, name = at_version(SPARSE, b)
                    assert biomes[biome] == name
            world = World(bottom, height, biome)
        front.send(finish)
    if b >= 764:
        expect(peer, config_ids(b)[3], b"")
    elif c >= 764:
        expect(peer, settings_id(b), preferences(c, b, initial=True))
    peer.phase = front.phase = "play"
    return dimensions, world


# Additional play packets emitted when the backend's difficulty moved out
# of Join Game or when its configuration must be delivered to an old client.
DIFFICULTY = {477: 13, 573: 14, 735: 13, 755: 14, 759: 11, 762: 12, 764: 11, 770: 10, 778: 11}
PLAY_TAGS = {393: 85, 477: 91, 573: 92, 735: 91, 755: 102,
             757: 103, 759: 104, 760: 107, 761: 106, 762: 110}
RECIPES = {393: 84, 477: 90, 573: 91, 735: 90, 755: 101, 757: 102, 759: 103,
           760: 106, 761: 105, 762: 109, 764: 111, 765: 115, 766: 119,
           768: 126, 773: 131, 775: 133, 777: 136, 778: 137}
GAME_EVENT = {765: 32, 766: 34, 768: 35, 770: 34, 773: 38, 777: 39, 778: 40}
ATTRIBUTES = {766: 117, 768: 124, 773: 129, 775: 131, 777: 134, 778: 135}
REACH = {766: (6, 7), 767: (6, 9), 771: (6, 10), 776: (8, 13)}
WAIT_FOR_CHUNKS = b"\x0d" + bytes(4)

# Changes in the play packet reports. Block states count the Cartesian
# product of each block's properties up to diamond_block. Before 1.13 the
# state is the numeric block ID shifted left by the four metadata bits.
SLOT = {335: 22, 393: 23, 477: 22, 573: 23, 735: 22, 751: 21, 755: 22,
        759: 19, 761: 18, 762: 20, 764: 21, 770: 20, 778: 21}
CREATIVE = {335: 27, 393: 36, 477: 38, 735: 39, 751: 40, 759: 42, 760: 43,
            764: 46, 765: 47, 766: 50, 768: 52, 769: 54, 771: 55, 775: 56, 777: 57}
BLOCK = {335: 11, 573: 12, 735: 11, 755: 12, 759: 9, 762: 10, 764: 9, 770: 8, 778: 9}
SOUND = {335: 72, 338: 73, 393: 77, 477: 81, 573: 82, 735: 81, 755: 92, 757: 93,
         760: 96, 761: 94, 762: 98, 764: 100, 765: 102, 766: 104, 768: 111,
         770: 110, 773: 115, 775: 117, 777: 119, 778: 120}
PARTICLES = {335: 34, 393: 36, 477: 35, 573: 36, 735: 35, 751: 34, 755: 36, 759: 33,
             760: 35, 761: 34, 762: 38, 764: 39, 766: 41, 768: 42, 770: 41, 773: 46,
             775: 47, 777: 48, 778: 49}
PORTAL = {335: 24, 393: 35, 477: 40, 735: 42, 755: 45, 757: 44, 759: 48, 762: 51,
          763: 49, 765: 51, 766: 54, 768: 55, 769: 56, 770: 57, 773: 58, 775: 60,
          776: 67, 777: 70}
MOVE = {335: 15, 338: 14, 393: 17, 477: 18, 735: 19, 755: 18, 759: 20, 760: 21,
        761: 20, 762: 21, 764: 23, 765: 24, 766: 27, 768: 29, 771: 30, 775: 31}
TICK = {768: 11, 771: 12, 775: 13}
CENTER = {477: 64, 573: 65, 735: 64, 755: 73, 759: 72, 760: 75, 761: 74,
          762: 78, 764: 80, 765: 82, 766: 84, 768: 88, 770: 87, 773: 92, 775: 94, 777: 96, 778: 97}
DIAMOND = {335: 264, 393: 476, 401: 481, 477: 529, 735: 581, 751: 578, 755: 686,
           759: 722, 761: 739, 762: 760, 763: 764, 765: 801, 766: 804, 767: 805, 768: 827,
           769: 836, 770: 845, 771: 862, 773: 898, 775: 899, 776: 926, 777: 1012, 778: 1035}
DIAMOND_BLOCK = {335: 912, 393: 3049, 401: 3050, 477: 3353, 735: 3355, 755: 3412, 759: 3610,
                 761: 4224, 762: 4272, 763: 4276, 768: 4328, 769: 4331, 770: 4340,
                 773: 5108, 775: 5309, 777: 6865}
PIG = {335: 352, 393: 416, 477: 481, 573: 496, 735: 610, 751: 611, 755: 762, 757: 775,
       759: 845, 761: 916, 762: 966, 763: 982, 765: 1023, 766: 1069, 767: 1072,
       768: 1092, 769: 1098, 770: 1112, 771: 1137, 772: 1138, 773: 1169, 774: 1214,
       775: 1264, 776: 1268, 777: 1272, 778: 893}
POSE = struct.pack(">dddff", -16.375, 68.25, -96.5, 121.5, -17.25)
TELEPORT = varint(0x4305)


def at_version(changes, v):
    return changes[max(first for first in changes if first <= v)]


def block(v):
    x, y, z = -17 & 0x3FFFFFF, 67, -97 & 0x3FFFFFF
    position = (x << 38) | ((y << 26) | z if v < 477 else (z << 12) | y)
    return struct.pack(">Q", position) + varint(at_version(DIAMOND_BLOCK, v))


def sound(v):
    # Entity sound IDs gained an inline alternative at index 0 in 1.19.3.
    key = varint(at_version(PIG, v) + (v >= 761))
    return key + struct.pack(">Biiiff", 6, -131, 546, -772, 0.875, 1.25)


def portal(v):
    # A real teleport can broadcast 128 particles to every nearby player.
    # Exercise both the two-byte count and the three positions of the ID.
    kind = at_version(PORTAL, v)
    flags = b"\1\0" if v >= 769 else b"\1"
    position = struct.pack(">fff" if v < 573 else ">ddd", 71.5, 41.25, -2.0)
    header = flags + position + struct.pack(">fff", 0.125, 0.25, 0.5)
    if v >= 777:
        return varint(kind) + header + struct.pack(">fff", 0.75, 0.75, 0.75) + varint(128) + b"\0"
    body = header + struct.pack(">fi", 0.75, 128)
    if v >= 766:
        return body + varint(kind)
    return (varint(kind) if v >= 759 else struct.pack(">i", kind)) + body


def stack(v, creative=False):
    # Seven diamonds carry a small custom data tag. This survives the move
    # from the item's raw tag to component 0 and to length-prefixed patches.
    item = at_version(DIAMOND, v)
    tag = b"\x0a" + (b"\0\0" if v < 764 else b"") + b"\3\0\x06matrix\x12\x34\x56\x78\0"
    if v < 404:
        return struct.pack(">hB", item, 7) + (b"\0\0" if v < 393 else b"") + tag
    if v < 766:
        return b"\1" + varint(item) + b"\7" + tag
    size = varint(len(tag)) if creative and v >= 770 else b""
    return b"\7" + varint(item) + b"\1\0\0" + size + tag


def hotbar(v, source):
    # Player inventory, state ID, first hotbar slot.
    state = varint(273 if source >= 756 else 0) if v >= 756 else b""
    return b"\0" + state + b"\0\x24" + stack(v)


def position(v):
    if v < 768:
        return POSE + b"\0" + TELEPORT + (b"\0" if 755 <= v <= 761 else b"")
    return TELEPORT + POSE[:24] + bytes(24) + POSE[24:] + bytes(4)


def teleport(front, peer, c, b):
    if b < 477 <= c:
        center = varint(-2 & 0xFFFFFFFF) + varint(-7 & 0xFFFFFFFF)
        expect(front, at_version(CENTER, c), center)
    # 1.21.2/3 returns movement before acceptance. The proxy uses a ping
    # inside a bundle to put the two responses back into the older order.
    early_move = c == 768 and b < 768
    if early_move:
        expect(front, 0, b"")
        ping = expect(front, 55)
        assert len(ping) == 4
    data = expect(front, PROTOCOLS[c]["position"], position(c))
    if early_move:
        expect(front, 0, b"")
        front.send(41, ping)
        front.send(at_version(MOVE, c), POSE + b"\0")
    # 26.3 includes the accepted coordinates in the acknowledgement itself.
    front.send(0, teleport_acknowledgement(data, c))
    if c < 777 and not early_move:
        front.send(at_version(MOVE, c), POSE + b"\0")
    if c >= 768:
        front.send(at_version(TICK, c))
    expect(peer, 0, TELEPORT + (POSE if b >= 777 else b""))
    if min(c, b) < 777:
        expect(peer, at_version(MOVE, b), POSE + b"\0")
    if b >= 768:
        expect(peer, at_version(TICK, b), b"")


MESSAGE = {"text": "Rift • 東京", "color": "green", "bold": True}


def message_suffix(v, system_type=1):
    # Legacy chat position, optional sender UUID, system type or overlay flag.
    if v == 759:
        return varint(system_type)
    return (b"\1" if v < 760 else b"\0") + (bytes(16) if 735 <= v <= 758 else b"")


def message(v):
    if v < 765:
        body = string(json.dumps(MESSAGE, ensure_ascii=False))
    else:
        text = MESSAGE["text"].encode()
        body = (b"\x0a\x08\0\4text" + struct.pack(">H", len(text)) + text
                + b"\x08\0\5color\0\5green\1\0\4bold\1\0")
    return body + message_suffix(v)


def messages(c, b):
    yield message(b), MESSAGE
    # Check the display keys on both sides of their introduction. An old
    # client would show the key itself if just the packet ID were converted.
    for since, key, pieces in (
        (735, "chat.square_brackets", ["[", "Alex", "]"]),
        (775, "build.spawn_protection", ["Alex", " is under spawn protection"]),
    ):
        if b < since:
            continue
        original = {"translate": key, "with": ["Alex"], "color": "green"}
        if b < 765:
            body = string(json.dumps(original))
        else:
            body = (b"\x0a\x08\0\x09translate" + struct.pack(">H", len(key)) + key.encode("ascii")
                    + b"\x09\0\x04with\x08\0\0\0\1\0\x04Alex\x08\0\x05color\0\x05green\0")
        rendered = {"text": "", "extra": pieces, "color": "green"}
        yield body + message_suffix(b), rendered if c < since else original


def check_message(v, data, system_type, expected):
    src = io.BytesIO(data)
    value = json.loads(read_string(src)) if v < 765 else compound(src, False)
    assert value == expected and src.read() == message_suffix(v, system_type), (value, expected, data[:128])


def creative_reach(v, entity):
    # 1.20.5 moved creative reach to the player's attributes. Both total
    # ranges are five blocks after applying the two vanilla modifiers.
    block_id, entity_id = at_version(REACH, v)
    data = varint(entity) + b"\2"
    for key, base, extra, modifier in (
            (block_id, 4.5, 0.5, "736565d2-e1a7-403d-a3f8-1aeb3e302542"),
            (entity_id, 3.0, 2.0, "98491ef6-97b1-4584-ae82-71a8cc85cf73")):
        data += varint(key) + struct.pack(">dB", base, 1)
        data += uuid.UUID(modifier).bytes if v == 766 else string("minecraft:" + modifier)
        data += struct.pack(">dB", extra, 0)
    return data


def play_preamble(front, c, b, entity):
    if b < 766 <= c:
        expect(front, at_version(ATTRIBUTES, c), creative_reach(c, entity))
    if c >= 765:
        expect(front, at_version(GAME_EVENT, c), WAIT_FOR_CHUNKS)
    if b < 761 <= c < 764:
        check_features(expect(front, 103 if c == 761 else 107))
    if b < 477 <= c:
        expect(front, at_version(DIFFICULTY, c), b"\2\0")
    if b < 393 <= c:
        # 1.12 supplies neither a command tree nor recipe and tag reports.
        recipes = expect(front, at_version(RECIPES, c))
        if c < 768:
            assert read_varint(io.BytesIO(recipes)) == 432 and b"yellow_wool" in recipes
        else:
            assert read_varint(io.BytesIO(recipes)) == 7 and b"furnace_input" in recipes
        if c < 764:
            check_tags(expect(front, at_version(PLAY_TAGS, c)), c, b)
        commands = expect(front, PROTOCOLS[c]["commands"])
        nodes = protodef.decoder(c, "play", "clientbound").packet(PROTOCOLS[c]["commands"], commands)[1]["nodes"]
        asks = {"type": "ask_server", "words": None} if c >= 778 else "minecraft:ask_server"
        assert len(nodes) >= 2 and asks in [node["extraNodeData"].get("suggestionType") for node in nodes[1:]], nodes
    if c < 764 <= b:
        if c >= 761:
            check_features(expect(front, 103 if c == 761 else 107))
        if c >= 393:
            check_tags(expect(front, at_version(PLAY_TAGS, c)), c, b)


# Deep run. A complete column around the teleport contains a four-block
# floor in the section at Y=64. Its other sections are air, making the
# total section count, the dimension's bottom and palette order observable.
LIGHT = {477: 36, 573: 37, 735: 36, 751: 35, 755: 37}
PLAINS = {335: 1, 761: 38, 763: 39, 769: 40, 777: 41, 778: 42}
SPARSE = {751: (168, "minecraft:bamboo_jungle"), 755: (175, "minecraft:lush_caves")}
CHUNK_XZ = struct.pack(">ii", -2, -7)
LIGHT_XZ = varint(-2 & 0xFFFFFFFF) + varint(-7 & 0xFFFFFFFF)
SKY = bytes(512) + b"\xff" * 1536
HEIGHTS = {1: "WORLD_SURFACE", 4: "MOTION_BLOCKING"}


@lru_cache(None)
def height_words(v, bottom):
    # One 9-bit relative height per horizontal position. From 1.16 the
    # seventh entry is the last in a word. Earlier entries straddle words.
    bits = 0
    for i in range(256):
        offset = i * 9 if v < 735 else i // 7 * 64 + i % 7 * 9
        bits |= (68 - bottom) << offset
    return b"".join(struct.pack(">Q", (bits >> shift) & ((1 << 64) - 1))
                    for shift in range(0, 256 * 9 + (0 if v < 735 else 64), 64))


def heights(v, bottom):
    raw = height_words(v, bottom)
    if v >= 770:
        return b"\2" + b"".join(varint(kind) + varint(len(raw) // 8) + raw for kind in HEIGHTS)
    data = b"\x0a" + (b"\0\0" if v < 764 else b"")
    for name in HEIGHTS.values():
        data += struct.pack(">BH", 12, len(name)) + name.encode() + struct.pack(">I", len(raw) // 8) + raw
    return data + b"\0"


def check_heights(src, v, bottom):
    if v < 770:
        received = compound(src, v < 764)
    else:
        received = {}
        for _ in range(read_varint(src)):
            name = HEIGHTS[read_varint(src)]
            assert name not in received
            received[name] = take(src, 8 * read_varint(src))
    assert set(received) == set(HEIGHTS.values()), list(received)
    for name, raw in received.items():
        assert raw == height_words(v, bottom), (name, bottom, raw[:16])


def mask(v, bits):
    if v < 755:
        return varint(bits)
    if v < 777:
        return b"\1" + struct.pack(">Q", bits) if bits else b"\0"
    array = bits.to_bytes((bits.bit_length() + 7) // 8, "little")
    return varint(len(array)) + array


def read_mask(src, v):
    n = read_varint(src)
    if v < 755:
        return n
    if v < 777:
        assert n <= 1
        return int.from_bytes(take(src, n * 8), "big")
    assert n <= 4
    return int.from_bytes(take(src, n), "little")


def light(v, world):
    bit = 1 << (world.ground_section + 1)
    data = b"\1" if 735 <= v < 763 else b""
    data += b"".join(mask(v, bits) for bits in (bit, 0, 0, bit))
    return data + (b"\1" if v >= 755 else b"") + varint(2048) + SKY + (b"\0" if v >= 755 else b"")


def check_light(src, v, world):
    if 735 <= v < 763:
        assert take(src, 1) in (b"\0", b"\1")
    sky, block, dark_sky, dark_block = [read_mask(src, v) for _ in range(4)]
    assert not (sky & dark_sky or block & dark_block)
    assert (sky | block | dark_sky | dark_block) >> (world.height // 16 + 2) == 0
    bit = 1 << (world.ground_section + 1)
    assert sky & bit
    for bits, expected in ((sky, SKY), (block, bytes(2048))):
        if v >= 755:
            assert read_varint(src) == bin(bits).count("1")
        for index in range(bits.bit_length()):
            if bits & (1 << index):
                array = take(src, read_varint(src))
                assert len(array) == 2048
                if 1 << index == bit:
                    assert array == expected, "ground light"
    assert not src.read()


def padding(v, count):
    # Older vanilla overestimated singleton block containers by one byte.
    # 1.21.5 removed lengths but reserved their space at the buffer's end.
    if 757 <= v < 764:
        return count - 1
    return 2 * count + 1 if v == 770 else 0


@lru_cache(None)
def column(v, sparse=False):
    world = World(-64, 384, at_version(PLAINS, v)) if v >= 757 else World()
    if sparse:
        world = World(biome=at_version(SPARSE, v)[0])
    head = CHUNK_XZ
    if v < 755:
        head += b"\1" + (b"\1" if 735 <= v < 751 else b"")
    if v < 757:
        head += mask(v, 1 << world.ground_section)
    if v >= 477:
        head += heights(v, world.bottom)
    if 573 <= v < 751:
        head += struct.pack(">i", world.biome) * 1024
    elif 751 <= v < 757:
        head += varint(1024) + varint(world.biome) * 1024
    sections = bytearray()
    count = world.height // 16
    for index in range(count):
        ground = index == world.ground_section
        if not ground and v < 757:
            continue
        if v >= 477:
            sections.extend(struct.pack(">H", 1024 if ground else 0))
        if v >= 775:
            sections.extend(b"\0\0")
        if ground:
            sections.extend(b"\4\2\0" + varint(at_version(DIAMOND_BLOCK, v)))
            if v < 770:
                sections.extend(varint(256))
            sections.extend(b"\x11" * 512 + bytes(1536))
        else:
            sections.extend(b"\0\0" + (b"\0" if v < 770 else b""))
        if v >= 757:
            sections.extend(b"\0" + varint(world.biome) + (b"\0" if v < 770 else b""))
        if v < 477:
            sections.extend(bytes(2048) + SKY)
    if v < 573:
        sections.extend((b"\1" if v < 393 else struct.pack(">i", world.biome)) * 256)
    sections.extend(bytes(padding(v, count)))
    packet = head + varint(len(sections)) + sections + b"\0"  # No block entities.
    if v >= 757:
        packet += light(v, world)
    return packet, world


def check_blocks(src, v, ground):
    if v >= 477:
        assert int.from_bytes(take(src, 2), "big") == (1024 if ground else 0)
    if v >= 775:
        assert take(src, 2) == b"\0\0", "fluid count"
    width = take(src, 1)[0]
    if not width:
        assert not ground and read_varint(src) == 0
        if v < 770:
            assert read_varint(src) == 0
        return
    assert width == 4
    palette = [read_varint(src) for _ in range(read_varint(src))]
    assert len(palette) <= 16
    if v < 770:
        assert read_varint(src) == 256
    # Accept a reordered palette only if every cell still has its block.
    air = bytes([palette.index(0) * 17])
    floor = bytes([palette.index(at_version(DIAMOND_BLOCK, v)) * 17]) if ground else air
    assert take(src, 2048) == floor * 512 + air * 1536, "packed block states"


def check_column(data, v, world):
    src = io.BytesIO(data)
    assert take(src, 8) == CHUNK_XZ
    if v < 755:
        assert take(src, 1) == b"\1", "partial chunk"
        if 735 <= v < 751:
            assert take(src, 1) in (b"\0", b"\1")
    count = world.height // 16
    included = read_mask(src, v) if v < 757 else (1 << count) - 1
    assert included & (1 << world.ground_section) and included >> count == 0, (included, world)
    if v >= 477:
        check_heights(src, v, world.bottom)
    if 573 <= v < 751:
        assert take(src, 4096) == struct.pack(">i", world.biome) * 1024
    elif 751 <= v < 757:
        assert read_varint(src) == count * 64
        assert all(read_varint(src) == world.biome for _ in range(count * 64)), world
    sections = io.BytesIO(take(src, read_varint(src)))
    for index in range(count):
        if included & (1 << index):
            check_blocks(sections, v, index == world.ground_section)
            if v < 477:
                assert take(sections, 2048) == bytes(2048)
                assert take(sections, 2048) == SKY
            if v >= 757:
                assert take(sections, 1) == b"\0"
                assert read_varint(sections) == world.biome, (world, index)
                if v < 770:
                    assert read_varint(sections) == 0
    if v < 573:
        size = 1 if v < 393 else 4
        assert take(sections, size * 256) == world.biome.to_bytes(size, "big") * 256
    assert sections.read() in (b"", bytes(padding(v, count))), "unexpected section padding"
    assert read_varint(src) == 0
    if v >= 757:
        check_light(src, v, world)
    assert not src.read()


def terrain(front, peer, c, b, world):
    data, original = column(b, sparse=751 <= b < 757 and c >= 766)
    if b >= 764:
        peer.send(PROTOCOLS[b]["batch_finished"] + 1)
    if 477 <= b < 757:
        peer.send(at_version(LIGHT, b), LIGHT_XZ + light(b, original))
    peer.send(PROTOCOLS[b]["chunk"], data)
    if b >= 764:
        peer.send(PROTOCOLS[b]["batch_finished"], b"\1")
    if c >= 764:
        expect(front, PROTOCOLS[c]["batch_finished"] + 1, b"")
    if 477 <= c < 757:
        src = io.BytesIO(expect(front, at_version(LIGHT, c)))
        assert take(src, len(LIGHT_XZ)) == LIGHT_XZ
        check_light(src, c, world)
    check_column(expect(front, PROTOCOLS[c]["chunk"]), c, world)
    rate = struct.pack(">f", 12.5 if c >= 764 else 64.0)
    if c >= 764:
        expect(front, PROTOCOLS[c]["batch_finished"], b"\1")
        front.send(PROTOCOLS[c]["batch_reply"], rate)
    if b >= 764:
        expect(peer, PROTOCOLS[b]["batch_reply"], rate)


def play(front, peer, c, b, deep):
    # A legacy world has to be available before the proxy can construct the
    # new client's configuration. Pipeline a keepalive immediately after Join
    # to mark the end of the world's startup packets.
    entity = 0x12340000 + c * 1000 + b
    token = -123456 if b < 340 else 0x1122334455667788
    nonce = varint(token & 0xFFFFFFFF) if b < 340 else struct.pack(">q", token)
    marker = string("rift:matrix") + struct.pack(">HH", c, b) + bytes(range(256)) * 8

    def send_world():
        peer.send(PROTOCOLS[b]["join"], join_body(b, entity, filtered_trims=b == 762 and c >= 766))
        if b >= 765:
            peer.send(at_version(GAME_EVENT, b), WAIT_FOR_CHUNKS)
        peer.send(PROTOCOLS[b]["keepalive"], nonce)
        peer.send(PROTOCOLS[b]["position"], position(b))
        peer.send(at_version(BLOCK, b), block(b))
        peer.send(at_version(SOUND, b), sound(b) + (SEED if b >= 759 else b""))
        peer.send(at_version(PARTICLES, b), portal(b))
        peer.send(at_version(SLOT, b), hotbar(b, b))
        for body, _ in messages(c, b):
            peer.send(PROTOCOLS[b]["system_chat"], body)
        peer.send(PROTOCOLS[b]["payload"], marker + b"server")

    if b < 764:
        send_world()
    dimensions, world = configure(front, peer, c, b)
    if b >= 764:
        send_world()
    world = check_join(expect(front, PROTOCOLS[c]["join"]), c, b, entity, dimensions, world)
    expected_size = (-64, 384) if c >= 755 and b >= 757 else (0, 256)
    assert (world.bottom, world.height) == expected_size, world
    play_preamble(front, c, b, entity)
    if c >= 769:
        front.send(PROTOCOLS[c]["loaded"])
    if b >= 769:
        expect(peer, PROTOCOLS[b]["loaded"], b"")
    front.send(settings_id(c), preferences(c, c))
    request = expect(front, PROTOCOLS[c]["keepalive"])
    if c >= 340:
        assert request == struct.pack(">q", token)
    elif b >= 340:
        # A long outside the signed VarInt range must round-trip via a
        # temporary negative token. Require a canonical signed encoding.
        value = read_varint(io.BytesIO(request))
        assert value >= (1 << 31) and request == varint(value)
    else:
        assert request == nonce
    front.send(PROTOCOLS[c]["keepalive_reply"], request)
    expect(peer, settings_id(b), preferences(c, b))
    expect(peer, PROTOCOLS[b]["keepalive_reply"], nonce)
    teleport(front, peer, c, b)
    expect(front, at_version(BLOCK, c), block(c))
    effect = expect(front, at_version(SOUND, c))
    if b < 759 <= c:
        assert effect[:-8] == sound(c)  # The proxy supplies the missing sound seed.
    else:
        assert effect == sound(c) + (SEED if c >= 759 else b""), effect
    expect(front, at_version(PARTICLES, c), portal(c))
    expect(front, at_version(SLOT, c), hotbar(c, b))
    front.send(at_version(CREATIVE, c), b"\0\x25" + stack(c, creative=True))
    expect(peer, at_version(CREATIVE, b), b"\0\x25" + stack(b, creative=True))
    for _, expected in messages(c, b):
        check_message(c, expect(front, PROTOCOLS[c]["system_chat"]), world.system_type, expected)
    expect(front, PROTOCOLS[c]["payload"], marker + b"server")
    front.send(bungee_ids(c)[0], marker + b"client")
    expect(peer, bungee_ids(b)[0], marker + b"client")
    if deep:
        terrain(front, peer, c, b, world)
    peer.send(PROTOCOLS[b]["payload"], marker + b"received")
    expect(front, PROTOCOLS[c]["payload"], marker + b"received")
    if deep:
        # A synthetic batch acknowledgement must not leak to a legacy server.
        front.send(bungee_ids(c)[0], marker + b"complete")
        expect(peer, bungee_ids(b)[0], marker + b"complete")
    assert front.sent_compressed_packets >= 2 and peer.compressed_packets >= 2
    assert peer.sent_compressed_packets >= 4 and front.compressed_packets >= 4


def network(ports):
    entries = []
    routes = []
    for version, port in ports.items():
        name = f"v{version}"
        address = f"127.0.0.1:{port}"
        entries.append(f'{name} = {{ address = "{address}", version = {version} }}')
        routes.append(f'["{name}.matrix.test"] = "{name}"')
    return f"""
    return {{
        listeners = {{ public = "127.0.0.1:0" }},
        backends = {{ {", ".join(entries)} }},
        routes = {{ public = {{ {", ".join(routes)} }} }},
        metrics = "127.0.0.1:0",
        limits = {{ max_connections_per_address = 16384 }},
        translation = {{ enabled = true, detect = false }}
    }}
    """


@contextmanager
def session(port, listener, c, b, deep):
    name, host = f"M{c}_{b}", f"v{b}.matrix.test"
    with Client(port, 2, c, host) as front:
        front.protocol, front.phase, front.direction = c, "login", "clientbound"
        front.deadline = time.monotonic() + TIMEOUT
        front.send(0, login_start(name, offline(name), c))
        # A concurrent run can use more descriptors than select() supports.
        with selectors.DefaultSelector() as selector:
            for sock in (listener, front.socket):
                selector.register(sock, selectors.EVENT_READ)
            ready = [key.fileobj for key, _ in selector.select(TIMEOUT)]
        if listener not in ready:
            assert ready, "proxy never connected to the expected backend"
            raise AssertionError(f"refused before backend login {front.receive()!r}")
        sock, _ = listener.accept()
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with Client.__new__(Client) as peer:
            peer.protocol, peer.phase, peer.direction = b, "handshaking", "serverbound"
            peer.socket, peer.reader = sock, sock.makefile("rb")
            peer.threshold = None
            peer.compressed_packets = peer.sent_compressed_packets = 0
            peer.deadline = front.deadline
            login(front, peer, c, b, name, host, port)
            play(front, peer, c, b, deep)
            yield c, b, front, peer


def metrics_port(log):
    return int(re.search(r"rift: metrics on 127\.0\.0\.1:(\d+)", log())[1])


def verify_drained(monitor, expected):
    drained = idle_metrics(monitor)
    for key in ("rift_translation_stages", "rift_translation_buffer_bytes", "rift_players_reserved",
                "rift_terrain_cached_columns"):
        assert drained[key] == 0, (key, drained[key])
    if expected is not None:
        assert drained["rift_translated_sessions_total"] == expected, drained
        assert drained["rift_login_duration_seconds_count"] == drained["rift_logins_total"], drained
        assert drained['rift_login_duration_seconds_bucket{le="+Inf"}'] == drained["rift_logins_total"], drained
        assert not any(v for k, v in drained.items() if k.startswith("rift_backend_timeouts_total")), drained


def simultaneous(players, monitor):
    active = metrics(monitor)
    assert active["rift_players_active"] == len(players), active
    assert active["rift_translation_stages"] >= len(players), active
    # Send both ways on every connection before reading the first reply.
    # Protocol pairs identify the sender even after multiple conversion steps.
    def marker(c, b):
        return string("rift:matrix") + struct.pack(">HH", c, b) + bytes(range(128))

    for c, b, front, peer in players:
        peer.send(PROTOCOLS[b]["payload"], marker(c, b) + b"server")
        front.send(bungee_ids(c)[0], marker(c, b) + b"client")
    for c, b, front, peer in reversed(players):
        front.deadline = peer.deadline = time.monotonic() + TIMEOUT
        expect(front, PROTOCOLS[c]["payload"], marker(c, b) + b"server")
        expect(peer, bungee_ids(b)[0], marker(c, b) + b"client")
    print(f"{len(players)} players active together, {int(active['rift_translation_stages'])} translation stages")


def selection(value):
    versions = set()
    for part in value.split(","):
        first, _, last = part.partition("-")
        lo, hi = int(first), int(last or first)
        if lo not in VERSIONS or hi not in VERSIONS or lo > hi:
            raise argparse.ArgumentTypeError(f"invalid protocol range {part!r}")
        versions.update(v for v in VERSIONS if lo <= v <= hi)
    if len(versions) < 2:
        raise argparse.ArgumentTypeError("select at least two versions")
    return sorted(versions)


def pairs(args):
    if args.pair:
        for c, b in args.pair:
            if c not in VERSIONS or b not in VERSIONS or c == b:
                raise ValueError(f"expected distinct supported client and backend, got {c} and {b}")
        return args.pair
    if args.smoke:
        # Cover every protocol as both client and backend once, including
        # both entire routes and twenty other long routes in each direction.
        half = len(VERSIONS) // 2
        targets = VERSIONS[-1:] + VERSIONS[half:-1]
        return [(c, b) for lo, hi in zip(VERSIONS[:half], targets)
                for c, b in ((lo, hi), (hi, lo))]
    return [(c, b) for versions in args.versions or [VERSIONS]
            for c in versions for b in versions if c != b]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--binary", type=Path, default=ROOT / "rift")
    subset = parser.add_mutually_exclusive_group()
    subset.add_argument("--pair", nargs=2, type=int, action="append", metavar=("CLIENT", "BACKEND"))
    subset.add_argument("--versions", type=selection, action="append", metavar="A-B,C",
                        help="cross all versions in one group, repeat for independent groups")
    subset.add_argument("--smoke", action="store_true", help="44 long sessions with all client and backend versions")
    parser.add_argument("--keep-going", action="store_true", help="report failures and continue with other pairs")
    parser.add_argument("--deep", action="store_true", help="include full chunk columns, light and batch flow control")
    parser.add_argument("--concurrent", action="store_true", help="hold all players online and check bidirectional isolation")
    args = parser.parse_args()
    if not __debug__:
        parser.error("run without -O so validation is enabled")
    assert set(VERSIONS) == {p for p in PROTOCOLS if 335 <= p <= 779}
    try:
        cases = pairs(args)
    except ValueError as exc:
        parser.error(str(exc))
    if args.concurrent and len(set(map(tuple, cases))) != len(cases):
        parser.error("concurrent sessions need unique client and backend pairs")
    started = time.monotonic()
    failures = 0
    with ExitStack() as stack:
        listeners = {b: stack.enter_context(socket.create_server(("127.0.0.1", 0)))
                     for b in sorted({b for _, b in cases})}
        ports = {b: listener.getsockname()[1] for b, listener in listeners.items()}
        port, log = stack.enter_context(proxy(args.binary.resolve(), network(ports)))
        monitor = metrics_port(log)
        live = stack.enter_context(ExitStack())
        players = []
        for index, (c, b) in enumerate(cases, 1):
            try:
                attempt = session(port, listeners[b], c, b, args.deep)
                if args.concurrent:
                    players.append(live.enter_context(attempt))
                else:
                    with attempt:
                        pass
            except Exception as exc:
                detail = f"pair {index}/{len(cases)} client {c} -> backend {b}"
                if not args.keep_going:
                    raise AssertionError(f"{detail}\n{log()[-800:]}") from exc
                failures += 1
                frames = traceback.extract_tb(exc.__traceback__)
                failure = next(f for f in reversed(frames)
                               if f.filename == __file__ and f.name not in ("receive", "expect"))
                print(f"{detail} failed with {exc!r} in {failure.name} line {failure.lineno}", flush=True)
        if players:
            simultaneous(players, monitor)
        live.close()
        verify_drained(monitor, None if failures else len(cases))
    elapsed = time.monotonic() - started
    if failures:
        raise SystemExit(f"{failures}/{len(cases)} translated sessions failed in {elapsed:.1f}s")
    print(f"{len(cases)} compressed, cross-version sessions passed in {elapsed:.1f}s")


if __name__ == "__main__":
    main()
