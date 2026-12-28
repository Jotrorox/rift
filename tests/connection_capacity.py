#!/usr/bin/env python3
"""Exercise the actual dynamic session pools on a disposable Linux host.

Requires Python 3.11+, 70,000 open files per process and several GiB of RAM
at the maximum. All sockets remain on loopback. Use stress.py for play traffic.
"""
import argparse
import io
import json
from pathlib import Path
import re
import socket
import sys
import tempfile
import time

from bench import handshake, metrics, packet
from minecraft import process, read_varint, wait_ready


def pending(monitor, count):
    end = time.monotonic() + 30
    while True:
        values = metrics(monitor, timeout=max(.01, end - time.monotonic()))
        if values["rift_connections_active"] == count:
            return values
        assert time.monotonic() < end, {k: v for k, v in values.items() if k.startswith("rift_connections")}
        time.sleep(.025)


def respond(sock, port):
    sock.sendall(handshake(port, state=1) + packet(b"\0"))
    with sock.makefile("rb") as reader:
        frame = io.BytesIO(reader.read(read_varint(reader)))
        assert read_varint(frame) == 0
        data = json.loads(frame.read(read_varint(frame)))
        assert "pool-test" in str(data["description"]), data
    sock.close()


def run(binary, root, count):
    path = root / "capacity.lua"
    log = root / "capacity.log"
    path.write_text(f'''return {{
      listeners={{ public="127.0.0.1:0" }}, metrics="127.0.0.1:0",
      backends={{ idle="127.0.0.1:1" }}, routes={{ public="idle" }},
      rate_limit=false, server_list={{motd="pool-test"}},
      limits={{ max_connections={count}, max_connections_per_address={count},
               max_players={count}, handshake_timeout_ms=120000 }},
    }}
''')
    with process([str(binary), "--config", str(path)], root, log.name) as proxy:
        wait_ready(proxy, lambda: "rift: listening on" in log.read_text(), log)
        text = log.read_text()
        port = int(re.search(r"rift: listening on 127\.0\.0\.1:(\d+)", text)[1])
        monitor = int(re.search(r"rift: metrics on 127\.0\.0\.1:(\d+)", text)[1])
        clients = []

        def connect(index):
            # Avoid exhausting one source address's ephemeral port range.
            addr = (f"127.0.0.{2 + index % 8}", 0)
            return socket.create_connection(("127.0.0.1", port), timeout=15, source_address=addr)

        started = time.monotonic()
        try:
            for i in range(count):
                clients.append(connect(i))
                if (i + 1) % 8192 == 0:
                    pending(monitor, i + 1)
                    print(f"accepted {i + 1} pending handshakes after {time.monotonic() - started:.2f}s", flush=True)
            assert pending(monitor, count)["rift_connections_rejected_total"] == 0
            print(f"filled {count} slots after {time.monotonic() - started:.2f}s", flush=True)
            with connect(count) as extra:
                try:
                    assert extra.recv(1) == b""
                except ConnectionResetError:
                    pass
            assert pending(monitor, count)["rift_connections_rejected_total"] == 1
            targets = sorted({0, count - 1, *range(4095, count, 4096)})
            for i in targets:
                respond(clients[i], port)
            pending(monitor, count - len(targets))
            for i in targets:
                clients[i] = connect(i)
            assert pending(monitor, count)["rift_connections_rejected_total"] == 1
            for i in targets:
                respond(clients[i], port)
            print(f"verified {len(targets)} reused slots after {time.monotonic() - started:.2f}s", flush=True)
        except Exception:
            status = Path(f"/proc/{proxy.pid}/status")
            if status.exists():
                print(status.read_text(), file=sys.stderr)
            print(log.read_text()[-2048:], file=sys.stderr)
            raise
        finally:
            closing = time.monotonic()
            for client in clients:
                client.close()
        assert pending(monitor, 0)["rift_connections_rejected_total"] == 1
        print(f"drained all sockets in {time.monotonic() - closing:.2f}s", flush=True)
        print(f"ok: {count} active sockets, overflow rejection, responses, slot reuse and complete drain")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--connections", type=int, default=65535)
    args = parser.parse_args()
    if not sys.platform.startswith("linux") or not 1 <= args.connections <= 65535:
        parser.error("requires Linux and 1 to 65535 connections")
    with tempfile.TemporaryDirectory() as work:
        run(args.binary.resolve(strict=True), Path(work), args.connections)
