#!/usr/bin/env python3
"""Check substitute items and crowded worlds over compressed Minecraft connections."""

import argparse
import io
import socket
import struct
import uuid
from contextlib import ExitStack
from pathlib import Path

from minecraft import PROTOCOLS, ROOT, read_varint, varint
from proxy import proxy
from translate_matrix import CREATIVE, SLOT, VERSIONS, at_version, expect, network, session

# Backend item IDs from the vanilla registries. Include both short trips
# and routes crossing the original flattening and the component migration.
CASES = (
    (340, 393, 781, "Trident"),
    (340, 578, 878, "Honeycomb"),
    (340, 735, 606, "Netherite Sword"),
    (340, 777, 1235, "Straw Bed"),
    (404, 578, 878, "Honeycomb"),
    (578, 735, 606, "Netherite Sword"),
    (754, 755, 8, "Deepslate"),
    (756, 757, 1027, "Music Disc Otherside"),
    (758, 759, 834, "Recovery Compass"),
    (761, 762, 28, "Cherry Planks"),
    (764, 765, 1311, "Trial Key"),
    (765, 766, 796, "Armadillo Scute"),
    (765, 767, 1172, "Music Disc Creator"),
    (765, 777, 1235, "Straw Bed"),
    (766, 767, 1172, "Music Disc Creator"),
    (767, 768, 969, "Red Bundle"),
    (767, 769, 376, "Resin Clump"),
    (767, 777, 1235, "Straw Bed"),
    (768, 777, 1235, "Straw Bed"),
    (766, 771, 816, "Red Harness"),
    (768, 769, 376, "Resin Clump"),
    (769, 770, 970, "Blue Egg"),
    (769, 777, 1235, "Straw Bed"),
    (769, 778, 1259, "Straw Bed"),
    (769, 779, 1259, "Straw Bed"),
    (770, 771, 816, "Red Harness"),
    (771, 772, 1256, "Music Disc Lava Chicken"),
    (772, 773, 916, "Copper Sword"),
    (773, 774, 1299, "Iron Spear"),
    (774, 775, 230, "Golden Dandelion"),
    (775, 776, 26, "Sulfur"),
    (776, 777, 1235, "Straw Bed"),
)


CLICK = {769: 16, 771: 17, 775: 18}


def creative(version, stack, label):
    if version < 770:
        return stack
    # A creative component carries an explicit byte length. Verify this is
    # the protocol's item_name component, with no extra private data.
    stream = io.BytesIO(stack)
    assert read_varint(stream) == 1
    read_varint(stream)
    assert (read_varint(stream), read_varint(stream)) == (1, 0)
    assert read_varint(stream) == (9 if version >= 774 else 6)
    prefix = stack[:stream.tell()]
    value = stream.read()
    assert value == b"\x08" + struct.pack(">H", len(label)) + label
    return prefix + varint(len(value)) + value


def substitute(front, peer, c, b, item, name):
    if b < 404:
        original = struct.pack(">hBB", item, 1, 0)
    else:
        original = b"\1" + varint(item) + (b"\1\0" if b < 766 else b"\0\0")
    label = name.encode()
    slot = b"\0\x24"
    other = b"\0\x25"

    def issue(stack=original, title=label):
        peer.send(at_version(SLOT, b), b"\0" + (b"\1" if b >= 756 else b"") + slot + stack)
        received = expect(front, at_version(SLOT, c))
        header = b"\0" + (b"\1" if c >= 756 else b"") + slot
        assert received.startswith(header) and title in received, (c, b, received)
        return received[len(header):]

    visible = issue()
    returned = creative(c, visible, label)
    front.send(at_version(CREATIVE, c), slot + returned)
    expect(peer, at_version(CREATIVE, b), slot + original)
    # A label alone must never recover a backend item after consumption.
    front.send(at_version(CREATIVE, c), slot + returned)
    assert expect(peer, at_version(CREATIVE, b)) != slot + original
    for clear_first in (False, True):
        returned = creative(c, issue(), label)
        if clear_first:
            front.send(at_version(CREATIVE, c), slot + (b"\xff\xff" if c < 404 else b"\0"))
            expect(peer, at_version(CREATIVE, b), slot + (b"\xff\xff" if b < 404 else b"\0"))
        front.send(at_version(CREATIVE, c), other + returned)
        expect(peer, at_version(CREATIVE, b), other + original)
        # A copy and a two-packet move each spend one issued observation.
        front.send(at_version(CREATIVE, c), other + returned)
        assert expect(peer, at_version(CREATIVE, b)) != other + original
    if (c, b) in ((340, 393), (578, 735)):
        header = b"\0" + slot + b"\0\0\1\0"
        front.send(7 if c == 340 else 9, header + issue())
        expect(peer, 8 if c == 340 else 9, header + original)

    if c >= 769:
        # An empty click on another slot cannot invalidate this one.
        issued = issue()
        empty = b"\0\1\0\x25\0\0\0\0"
        front.send(at_version(CLICK, c), empty)
        expect(peer, at_version(CLICK, b), empty)
        front.send(at_version(CREATIVE, c), slot + creative(c, issued, label))
        expect(peer, at_version(CREATIVE, b), slot + original)
    if c == 769:
        # The client reports an empty slot and a full carried stack. Only
        # the final backend receives a prediction with component hashes.
        header = b"\0\1" + slot + b"\0\0\1" + slot + b"\0"
        # Two stone. Count and item ID swap order in a hashed prediction.
        front.send(at_version(CLICK, c), header + b"\2\1\0\0")
        expect(peer, at_version(CLICK, b), header + b"\1\1\2\0\0")
        carried = issue()
        expected = header + b"\1" + varint(item) + b"\1\0\0"
        front.send(at_version(CLICK, c), header + carried)
        expect(peer, at_version(CLICK, b), expected)
        front.send(at_version(CLICK, c), header + carried)
        assert expect(peer, at_version(CLICK, b)) != expected
        changed = issue()
        front.send(at_version(CLICK, c), header + b"\2" + changed[1:])
        fallback = expect(peer, at_version(CLICK, b))
        assert read_varint(io.BytesIO(fallback[len(header) + 1:])) != item
    if (c, b) == (404, 578):
        line = b'{"text":"Colored line","color":"red"}'
        lore = (b"\x0a\0\0\x0a\0\x07display\x09\0\x04Lore\x08\0\0\0\1"
                + struct.pack(">H", len(line)) + line + b"\0\0")
        supplied = original[:-1] + lore
        visible = issue(supplied)
        assert b"Colored line" in visible
        front.send(at_version(CREATIVE, c), other + visible)
        expect(peer, at_version(CREATIVE, b), other + supplied)
    if (c, b) == (765, 767):
        # The old NBT representation would otherwise reorder custom data
        # and custom_name, losing the later stage's exact observation.
        components = b"\0\x0a\x03\0\x06matrix\x12\x34\x56\x78\0\x05\x08\0\x06Rifted"
        supplied = original[:-2] + b"\2\0" + components
        front.send(at_version(CREATIVE, c), other + issue(supplied, b"Rifted"))
        expect(peer, at_version(CREATIVE, b), other + supplied)
    if (c, b) == (765, 777):
        supplied = b"\x18" + varint(item) + b"\1\0\1\x20"
        front.send(at_version(CREATIVE, c), other + issue(supplied))
        expect(peer, at_version(CREATIVE, b), other + supplied[:-1] + b"\1\x20")

    # Intermediate revisions can drop item models or gliding. The backend
    # must receive the original field after several translation stages.
    component = {
        (767, 769): (7, b"\x11minecraft:diamond"),
        (767, 777): (10, b"\x11minecraft:diamond"),
        (766, 771): (30, b""),
    }.get((c, b))
    if component is not None:
        kind, payload = component
        prefix = original[:-2] + bytes([1, 0, kind])
        front.send(at_version(CREATIVE, c), other + issue(prefix + payload))
        size = varint(len(payload)) if b >= 770 else b""
        expect(peer, at_version(CREATIVE, b), other + prefix + size + payload)


def crowded_world(front, peer):
    # 1.16 -> 1.15.2 arrows require type-specific metadata. Keep all of
    # them active until after the inline table and two pages have filled.
    def arrow(i):
        pose = struct.pack(">dddBBihhh", float(i % 24), 67.0, float(i // 24), 0, 0, 0, 0, 0, 0)
        return varint(i) + uuid.UUID(int=i, version=4).bytes + varint(2) + pose

    for start in range(1000, 3048, 256):
        wave = [arrow(i) for i in range(start, start + 256)]
        peer.send_batch((0, packet) for packet in wave)
        for packet in wave:
            expect(front, 0, packet)
    nonce = b"crowded!"
    peer.send(PROTOCOLS[735]["keepalive"], nonce)
    expect(front, PROTOCOLS[578]["keepalive"], nonce)


def copy_named_beds(front, peer, c):
    # The backend sends four named straw beds. Older component clients
    # need an added stack limit for the substitute yellow bed. The real
    # item must get only its original name and count back in the offhand.
    name = b"\x08\0\x04Dawn"
    original = b"\4" + varint(1235) + b"\1\0\6"
    peer.send(at_version(SLOT, 777), b"\0\1\0\x24" + original + name)
    header = b"\0" + (b"\1" if c >= 756 else b"") + b"\0\x24"
    packet = expect(front, at_version(SLOT, c))
    assert packet.startswith(header) and b"Dawn" in packet and b"Straw Bed" not in packet
    visible = packet[len(header):]
    returned = visible
    if c >= 770:
        custom_name = b"\6" if c >= 774 else b"\5"
        suffix = b"\2\0\1\x40" + custom_name + name
        assert visible.endswith(suffix)
        returned = visible[:-len(suffix)] + b"\2\0\1\1\x40" + custom_name + b"\7" + name

    def copy_to_offhand():
        front.send(at_version(CREATIVE, c), b"\0\x2d" + returned)
        expect(peer, at_version(CREATIVE, 777), b"\0\x2d" + original + b"\7" + name)

    copy_to_offhand()
    # Direct inventory updates use hotbar index 0 for menu slot 36.
    direct = {768: 102, 770: 101, 773: 106, 775: 108, 777: 110}
    peer.send(direct[777], b"\0" + original + name)
    if c >= 768:
        expect(front, at_version(direct, c), b"\0" + visible)
    else:
        assert expect(front, at_version(SLOT, c)).endswith(b"\0\0" + visible)
    copy_to_offhand()
    # A full inventory includes nine empty slots after slot 36 and a
    # cursor, sent as a separate slot update before protocol 756.
    peer.send(at_version(SLOT, 777) - 2, b"\0\1\x2e" + bytes(36) + original + name + bytes(10))
    empty = b"\xff\xff" if c < 404 else b"\0"
    content = expect(front, at_version(SLOT, c) - 2)
    assert content[3:] == empty * 36 + visible + empty * (10 if c >= 756 else 9)
    if c < 756:
        expect(front, at_version(SLOT, c), b"\xff\xff\xff" + empty)
    copy_to_offhand()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "rift")
    args = parser.parse_args()
    with ExitStack() as live:
        listeners = {b: live.enter_context(socket.create_server(("127.0.0.1", 0)))
                     for b in sorted({b for _, b, _, _ in CASES})}
        ports = {b: listener.getsockname()[1] for b, listener in listeners.items()}
        port, _ = live.enter_context(proxy(args.binary.resolve(), network(ports)))
        for c, b, item, name in CASES:
            with session(port, listeners[b], c, b, False) as (_, _, front, peer):
                substitute(front, peer, c, b, item, name)
                if (c, b) == (578, 735):
                    crowded_world(front, peer)
        for c in VERSIONS:
            if c < 777:
                with session(port, listeners[777], c, 777, False) as (_, _, front, peer):
                    copy_named_beds(front, peer, c)
    print(f"{len(CASES)} item routes, named copies for every older client, and 2,048 active arrows passed")


if __name__ == "__main__":
    main()
