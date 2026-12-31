#!/usr/bin/env python3
"""Back up a real game with a player inside and check the restored block on the wire."""
import argparse
import json
from pathlib import Path
import struct
import tempfile
import time

from managed_gyr import Proxy, await_condition, free_range, wait_job
from minecraft import PUMPKIN, download, pumpkin_config
from protodef import Reader
from pumpkin import PROTOCOL, Player

# A visible block in the pinned seed, inside the 1.12.2 client's height range.
X, Y, Z = 105, 151, -27
DIAMOND, GOLD = 57 << 4, 41 << 4
COLUMN = (X // 16, Z // 16)
POSITION = struct.pack(">Q", X << 38 | Y << 26 | (Z & 0x3ffffff))


def block(data):
    """Decode one 1.12.2 column, including dense packed values crossing a long."""
    reader = Reader(data)
    assert struct.unpack(">ii", reader.take(8)) == COLUMN
    assert reader.take(1) == b"\x01"
    mask = reader.varint()
    sections = Reader(reader.take(reader.varint()))
    for y in range(Y // 16 + 1):
        if not (mask >> y) & 1:
            continue
        width = sections.take(1)[0]
        assert 4 <= width <= 8 or width == 13
        palette = [sections.varint() for _ in range(sections.varint())]
        count = sections.varint()
        assert count == width * 64
        words = sections.take(count * 8)
        if y == Y // 16:
            index = ((Y % 16) * 256 + (Z % 16) * 16 + X % 16) * width
            start = index // 64 * 8
            bits = int.from_bytes(words[start:start + 8], "big")
            if index % 64 + width > 64:
                bits |= int.from_bytes(words[start + 8:start + 16], "big") << 64
            value = (bits >> (index % 64)) & ((1 << width) - 1)
            return palette[value] if palette else value
        sections.take(4096)  # block light and sky light
    return 0


def read_block(player):
    player.deadline = time.monotonic() + 60
    while True:
        kind, packet = player.next_packet()
        assert kind != "disconnect", packet[:200]
        if kind == "packet" and player.phase == "play" and packet[0] == player.packets["chunk"]:
            if struct.unpack_from(">ii", packet[1]) == COLUMN:
                return block(packet[1])


def set_block(proxy, player, name, state):
    proxy.request(f"console forest setblock {X} {Y} {Z} minecraft:{name}_block")
    player.deadline = time.monotonic() + 20
    while True:
        kind, packet = player.next_packet()
        assert kind != "disconnect", packet[:200]
        if kind == "packet" and packet[0] == 0x0B and packet[1].startswith(POSITION):
            assert Reader(packet[1][8:]).varint() == state
            return


def test(binary, root):
    server = download(PUMPKIN)
    port = free_range(3)
    game = root / "forest"
    game.mkdir()
    (game / "pumpkin.toml").write_text(pumpkin_config(port + 2, True, "Live backup"))
    options = f"""
      backups = {{ directory = "snapshots", interval_ms = 0 }},
      managed_servers = {{ forest = {{
        directory = "forest", command = {{ {json.dumps(str(server))} }},
        start_timeout_ms = 60000, stop_timeout_ms = 30000
      }} }},
    """
    route = f'forest = {{address = "127.0.0.1:{port + 2}", version = {PROTOCOL}}}'
    proxy = Proxy(binary, root, port, route, "forest", options)
    with proxy.running():
        with Player(port, name="Plant", protocol=340, chat=False) as player:
            assert read_block(player) == 0
            set_block(proxy, player, "diamond", DIAMOND)
            proxy.request("backup forest")
            snapshot, = wait_job(proxy, "forest")["snapshots"]
            assert snapshot["live"] and snapshot["flushed"], snapshot
            assert proxy.state("forest")["players"] == 1
            set_block(proxy, player, "gold", GOLD)
        await_condition(lambda: proxy.state("forest")["reservations"] == 0)
        proxy.request("stop forest")
        proxy.wait("forest", "stopped", timeout=40)
        proxy.request("restore forest " + snapshot["id"])
        wait_job(proxy, "forest")
        proxy.request("start forest")
        proxy.wait("forest", "running", timeout=65)
        with Player(port, name="Restored", protocol=340, chat=False) as player:
            assert read_block(player) == DIAMOND
        await_condition(lambda: proxy.state("forest")["reservations"] == 0)
        proxy.request("stop forest")
        proxy.wait("forest", "stopped", timeout=40)
    print("PASS: live Pumpkin backup, changed block and restore verified by a second player")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__ or not PUMPKIN:
        parser.error("use Python with assertions enabled on Linux x86-64 or macOS arm64")
    with tempfile.TemporaryDirectory(prefix="rift-live-restore-") as work:
        test(args.binary.resolve(strict=True), Path(work))
