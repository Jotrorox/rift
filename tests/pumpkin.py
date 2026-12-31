#!/usr/bin/env python3
"""Exercise real Pumpkin worlds, cross-version switches and crash recovery.

    python3 tests/pumpkin.py --binary ./rift --all-versions

The optional version sweep covers every translated protocol. The switch
checks mix old and new clients on two worlds with different compression.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
from pathlib import Path
import struct
import tempfile
import time
import uuid

import protodef
from minecraft import (PROTOCOLS, PUMPKIN, SERVERS, download, play, process, pumpkin_config,
                       status, status_ready, unused_port, wait_ready)
from network_wire import NetworkClient
from proxy import proxy

PROTOCOL = SERVERS["pumpkin"]["protocol"]
SAMPLE = (335, 404, 754, 763, 765, 774, 776, PROTOCOL)
SWITCH = (335, 763, 765, PROTOCOL)
# A slow world can send its second heartbeat before it finishes loading.
# Require nine independently addressed columns even if packets repeat.
MIN_COLUMNS = 9


class Player(NetworkClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.frames = []

    def receive(self):
        pid, data = super().receive()
        self.frames.append((self.phase, pid, data))
        return pid, data

    def player_identity(self):
        # The pinned Pumpkin implementation derives its own offline UUID.
        return uuid.UUID(bytes=hashlib.sha256(self.name.encode()).digest()[:16])

    def world(self):
        """Require a new Join, a teleport, terrain and two server heartbeats."""
        previous = len(self.joins)
        seen = dict(position=0, keepalive=0)
        columns = set()
        self.deadline = time.monotonic() + 40
        while time.monotonic() < self.deadline:
            event, body = self.next_packet()
            if event == "disconnect":
                raise AssertionError(f"protocol {self.protocol} disconnected: {body[:200]!r}")
            if event != "packet" or len(self.joins) == previous:
                continue
            assert len(self.joins) == previous + 1 and self.phase == "play"
            packet_id, data = body
            if packet_id == self.packets["chunk"]:
                columns.add(struct.unpack_from(">ii", data))
            for key in seen:
                seen[key] += packet_id == self.packets[key]
            if seen["keepalive"] >= 2 and seen["position"] and len(columns) >= MIN_COLUMNS:
                assert self.transitions == previous
                assert self.socket.getsockname() == self.frontend
                return len(columns)
        raise AssertionError(f"incomplete world for protocol {self.protocol}: {seen}, {len(columns)} columns")


def check_packets(version, frames):
    # Validate outside the live session so that schema parsing cannot delay
    # a heartbeat, teleport, configuration acknowledgement or transfer.
    for phase, pid, body in frames:
        protodef.validate(version, phase, "clientbound", pid, body)
    return len(frames)


def exercise(front, versions, workers):
    def visit(version):
        frames = []
        try:
            chunks, compressed = play(front, f"Visitor{version}", version, pumpkin=True,
                                      min_columns=MIN_COLUMNS, frames=frames)
        except Exception as error:
            raise AssertionError(f"Pumpkin login or play failed on protocol {version}") from error
        return version, chunks, compressed, check_packets(version, frames)

    total = 0
    for version, chunks, compressed, count in workers.map(visit, versions):
        total += count
        print(f"ok: client {version} to Pumpkin {PROTOCOL}, {chunks} chunks, "
              f"{compressed} compressed, {count} decoded packets", flush=True)
    return total


def lifecycle(front, two, workers, protocols):
    with ExitStack() as stack:
        players = [stack.enter_context(Player(front, name=f"Walker{v}", chat=False, protocol=v)) for v in protocols]

        def arrive(target):
            counts = dict(zip(protocols, workers.map(Player.world, players), strict=True))
            print(f"ok: {target}, distinct columns by protocol {counts}", flush=True)

        arrive("one")
        for target in ("two", "one", "two"):
            for player in players:
                player.command(f"server {target}")
            arrive(target)
        two.kill()
        arrive("recovered to one after two crashed")
    return sum(check_packets(player.protocol, player.frames) for player in players)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--all-versions", action="store_true", help="play on every protocol from 1.12 onwards")
    parser.add_argument("--all-transfers", action="store_true",
                        help="also move and recover every supported translated protocol in groups of four")
    args = parser.parse_args()
    if not __debug__:
        parser.error("run without -O so validation is enabled")
    if PUMPKIN is None:
        parser.error("the pinned Pumpkin binaries support Linux x86-64 and macOS arm64")
    assert SERVERS[PUMPKIN]["protocol"] == PROTOCOL
    binary = str(args.binary.resolve(strict=True))
    versions = tuple(v for v in PROTOCOLS if v >= 335) if args.all_versions or args.all_transfers else SAMPLE
    transfers = versions if args.all_transfers else SWITCH
    for version in versions:
        protodef.schema_for(version)
    server = download(PUMPKIN)
    with tempfile.TemporaryDirectory() as root:
        ports = [unused_port(), unused_port()]
        while ports[0] == ports[1]:
            ports[1] = unused_port()
        directories = [Path(root) / "one", Path(root) / "two"]
        for port, directory in zip(ports, directories):
            directory.mkdir()
            compression = directory.name == "one"
            (directory / "pumpkin.toml").write_text(pumpkin_config(port, compression, directory.name))
        with process([str(server)], directories[0], "server.log", server=True) as one:
            wait_ready(one, lambda: status_ready(ports[0], PROTOCOL), directories[0] / "server.log")
            config = f"""return {{
                server_list = false,
                listeners = {{ public = "127.0.0.1:0" }},
                backends = {{
                    one = {{ address = "127.0.0.1:{ports[0]}", version = {PROTOCOL} }},
                    two = {{ address = "127.0.0.1:{ports[1]}", version = {PROTOCOL} }},
                }},
                routes = {{ public = "one" }}, fallback = true,
            }}"""
            with proxy(binary, config) as (front, log), ThreadPoolExecutor(max_workers=4) as workers:
                try:
                    assert status(front, PROTOCOL) == status(ports[0], PROTOCOL)
                    count = exercise(front, versions, workers)
                    for start in range(0, len(transfers), 4):
                        # The previous group ended by crashing this backend.
                        # Reopen its port and reuse the world for the next group.
                        with process([str(server)], directories[1], "server.log", server=True) as two:
                            wait_ready(two, lambda: status_ready(ports[1], PROTOCOL), directories[1] / "server.log")
                            count += lifecycle(front, two, workers, transfers[start:start + 4])
                except Exception:
                    print(log()[-2000:])
                    for directory in directories:
                        path = directory / "server.log"
                        if path.exists():
                            print(directory.name, path.read_text(errors="replace")[-2000:])
                    raise
    print(f"PASS: {len(versions)} real-server protocols, {len(transfers)} transfer and recovery clients, "
          f"{count} fully decoded packets")


if __name__ == "__main__":
    main()
