"""Move one client of every translated version through the same two live worlds.

    python3 tests/pumpkin_crowd.py --binary ./rift
    python3 tests/pumpkin_crowd.py --binary ./rift --versions 335,763-765,777
"""
import argparse
import struct
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import protodef
from bench import metrics
from minecraft import (
    PUMPKIN,
    download,
    process,
    pumpkin_config,
    status_ready,
    unused_port,
    wait_ready,
)
from proxy import proxy
from pumpkin import MIN_COLUMNS, PROTOCOL, Player, check_packets
from translate_matrix import VERSIONS, metrics_port, selection, verify_drained

VISITS = ("one", "two", "one", "two", "one")


class Frames:
    """Keep the per-player packet history on disk until the live test finishes."""

    phases = ("login", "configuration", "play")
    header = struct.Struct(">BII")

    def __init__(self, stream):
        self.stream = stream
        self.count = 0

    def append(self, record):
        phase, packet, data = record
        self.stream.write(self.header.pack(self.phases.index(phase), packet, len(data)))
        self.stream.write(data)
        self.count += 1

    def __iter__(self):
        self.stream.seek(0)
        for _ in range(self.count):
            phase, packet, size = self.header.unpack(self.stream.read(self.header.size))
            data = self.stream.read(size)
            assert len(data) == size
            yield self.phases[phase], packet, data
        assert not self.stream.read(1)

    def __len__(self):
        return self.count


def visit(front, version, frames, reached, start, advance, done):
    start.wait()
    with Player(front, name=f"Walk{version}", chat=False, protocol=version) as client:
        client.frames = frames
        client.deadline = time.monotonic() + 320
        client.read_timeout = 45
        seen = sent = 0
        while not done.is_set():
            event, body = client.next_packet()
            if event == "disconnect":
                raise AssertionError((version, seen, body[:200]))
            if not client.joins or event != "packet" or client.phase != "play":
                continue
            if seen != len(client.joins):
                assert len(client.joins) == seen + 1 and len(reached) == seen, (version, seen, reached)
                seen += 1
                assert seen <= len(VISITS)
                columns = set()
                keepalives = 0
                positioned = False
            packet, data = body
            if packet == client.packets["chunk"]:
                columns.add(struct.unpack_from(">ii", data))
            if packet == client.packets["keepalive"]:
                keepalives += 1
            if packet == client.packets["position"]:
                positioned = True
            if len(reached) < seen and positioned and keepalives >= 2 and len(columns) >= MIN_COLUMNS:
                assert client.socket.getsockname() == client.frontend
                assert client.transitions == seen - 1
                reached.append(len(columns))
            # Continue answering heartbeats while the slowest player loads.
            if sent < seen <= len(advance) and advance[seen - 1].is_set():
                assert seen == sent + 1 and len(reached) == seen
                client.command("server " + VISITS[seen])
                sent += 1


def exercise(binary, root, histories):
    game = download(PUMPKIN)
    count = len(histories)
    reached = {v: [] for v in histories}
    start = threading.Barrier(count, timeout=60)
    advance = [threading.Event() for _ in range(3)]
    done = threading.Event()
    with ExitStack() as stack:
        games, ports = {}, {}
        for world in ("one", "two"):
            folder = root / world
            folder.mkdir()
            port = ports[world] = unused_port()
            config = pumpkin_config(port, world == "one", world, max_players=64)
            (folder / "pumpkin.toml").write_text(config)
            games[world] = stack.enter_context(process([str(game)], folder, "game.log", server=True))
            wait_ready(games[world], lambda port=port: status_ready(port, PROTOCOL), folder / "game.log")
        config = f"""return {{
            listeners = {{ public = "127.0.0.1:0" }}, metrics = "127.0.0.1:0",
            backends = {{
                one = {{ address = "127.0.0.1:{ports["one"]}", version = {PROTOCOL} }},
                two = {{ address = "127.0.0.1:{ports["two"]}", version = {PROTOCOL} }},
            }},
            routes = {{ public = "one" }}, fallback = true,
        }}"""
        front, log = stack.enter_context(proxy(binary, config))
        monitor = metrics_port(log)
        with ThreadPoolExecutor(max_workers=count) as pool:
            tasks = [pool.submit(visit, front, v, frames, reached[v], start, advance, done)
                     for v, frames in histories.items()]
            try:
                for stage, world in enumerate(VISITS, 1):
                    until = time.monotonic() + 55
                    while min(map(len, reached.values())) < stage:
                        for task in tasks:
                            if task.done():
                                task.result()
                        if time.monotonic() > until:
                            raise TimeoutError((world, stage, reached))
                        time.sleep(0.05)
                    results = metrics(monitor)
                    switches = results["rift_switches_total"]
                    recoveries = results["rift_recoveries_total"]
                    assert results["rift_players_active"] == count
                    assert switches == (stage - 1) * count, results
                    assert recoveries == (count if stage == len(VISITS) else 0), results
                    columns = min(r[stage - 1] for r in reached.values())
                    hits = results["rift_terrain_cache_hits_total"]
                    print(f"Visit {stage} {world} {count} players together, minimum columns {columns} "
                          f"switches {switches} recoveries {recoveries} repeated columns {hits}", flush=True)
                    if stage <= len(advance):
                        advance[stage - 1].set()
                    elif stage == len(VISITS) - 1:
                        games["two"].kill()
            except Exception:
                for path in root.glob("*/game.log"):
                    print(path.parent.name, path.read_text(errors="replace")[-1400:])
                print(log()[-1400:])
                raise
            finally:
                done.set()
            for task in tasks:
                task.result()
        verify_drained(monitor, sum(v != PROTOCOL for v in histories) * len(VISITS))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("./rift"))
    parser.add_argument("--versions", type=selection, default=VERSIONS)
    args = parser.parse_args()
    if not __debug__ or not PUMPKIN:
        parser.error("use Python with assertions enabled on Linux x86-64 or macOS arm64")
    with tempfile.TemporaryDirectory(prefix="rift-crowd-") as work, ExitStack() as files:
        histories = {}
        for version in args.versions:
            protodef.schema_for(version)
            stream = files.enter_context(tempfile.TemporaryFile(dir=work, buffering=262144))
            histories[version] = Frames(stream)
        exercise(args.binary.resolve(strict=True), Path(work), histories)
        total = sum(check_packets(v, frames) for v, frames in histories.items())
        print(f"PASS {len(histories)} players on distinct protocols, three switches and crash recovery, "
              f"{total} decoded packets")


if __name__ == "__main__":
    main()
