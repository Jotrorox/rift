#!/usr/bin/env python3
"""Verify Rift against independent Python/zlib peers; no game server or downloads.

Exercises the control packet layouts used by the session layer, including
pre-configuration login, version-specific acknowledgements and disconnects.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import random
import re
import socket
import tempfile
import time
import uuid

from minecraft import Client, PROTOCOLS, ROOT, connection_options, login_start, process, string, varint, wait_ready

PLAYER_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
PAYLOAD = random.Random(2026).randbytes(40000) + b"Minecraft compression" * 4000
VERSIONS = tuple(PROTOCOLS)


def receive_peer(sock):
    peer = Client.__new__(Client)
    peer.socket = sock
    sock.settimeout(10)
    peer.reader = sock.makefile("rb")
    peer.threshold = None
    peer.compressed_packets = peer.sent_compressed_packets = 0
    peer.deadline = time.monotonic() + 20
    return peer


def backend_session(listener, protocol, threshold):
    sock, _ = listener.accept()
    peer = receive_peer(sock)
    try:
        assert peer.receive()[0] == 0  # Handshake.
        assert peer.receive()[0] == 0  # Login start.
        peer.send(3, varint(threshold & 0xFFFFFFFF))
        peer.threshold = threshold if threshold >= 0 else None
        identity = string(str(PLAYER_ID)) if protocol < 735 else PLAYER_ID.bytes
        success = identity + string("Interop") + (b"\0" if protocol >= 759 else b"")
        if protocol >= 776:
            success += uuid.UUID(int=2).bytes  # Backend session UUID, added in 26.2.
        success += connection_options(protocol, peer.threshold)
        if protocol in (766, 767):
            success += b"\0"  # Strict error handling, only present in these versions.
        peer.send(2, success)
        if protocol >= 764:
            assert peer.receive() == (3, b"")
            finish = 2 if protocol < 766 else 3
            peer.send(finish)
            assert peer.receive() == (finish, b"")
        peer.send(0x7F, PAYLOAD)
        assert peer.receive() == (0x7F, PAYLOAD)
    finally:
        peer.reader.close()
        sock.close()


def check_client(port, protocol, threshold):
    with Client(port, 2, protocol) as client:
        client.send(0, login_start("Interop", PLAYER_ID, protocol))
        assert client.receive()[0] == 3
        client.threshold = threshold if threshold >= 0 else None
        assert client.receive()[0] == 2
        if protocol >= 764:
            client.send(3)
            finish = 2 if protocol < 766 else 3
            assert client.receive() == (finish, b"")
            client.send(finish)
        assert client.receive() == (0x7F, PAYLOAD)
        client.send(0x7F, PAYLOAD)
        kick, reason = client.receive()
        expected = PROTOCOLS[protocol]["disconnect"]
        assert kick == expected, (protocol, kick, expected)
        assert b"connection was lost" in reason


def closed(peer):
    peer.read_timeout = 2
    try:
        kind, data = peer.receive()
    except (EOFError, ConnectionResetError):
        return
    raise AssertionError(f"relayed invalid transition: {kind}, {data[:48]!r}")


def invalid_transition(listener, port, protocol, case):
    finish = 2 if protocol < 766 else 3
    name = f"Phase{protocol}{case}"
    with Client(port, 2, protocol) as client:
        client.send(0, login_start(name, PLAYER_ID, protocol))
        sock, _ = listener.accept()
        with receive_peer(sock) as peer:
            assert peer.receive()[0] == 0
            assert peer.receive()[0] == 0
            success = PLAYER_ID.bytes + string(name) + b"\0"
            peer.send(2, success)
            assert client.receive()[0] == 2
            if case == "login":
                client.send(3, b"\0")
            else:
                client.send(3)
                assert peer.receive() == (3, b"")
                if case == "early":
                    client.send(finish)
                elif case == "trailing":
                    peer.send(finish, b"\0")
                else:
                    peer.send(finish)
                    assert client.receive() == (finish, b"")
                    if case == "repeat":
                        peer.send(finish)
                    else:
                        client.send(finish, b"\0")
            closed(peer)
            closed(client)


def check(binary):
    with socket.socket() as backend, tempfile.TemporaryDirectory() as raw:
        backend.bind(("127.0.0.1", 0))
        backend.listen()
        backend.settimeout(10)
        # Every deliberate backend close is a structured failure. A pipe
        # read only at startup would fill and block the proxy mid-session.
        log = Path(raw) / "proxy.log"
        command = [str(binary), "127.0.0.1:0", f"127.0.0.1:{backend.getsockname()[1]}", "--translation", "off", "--backend-status"]
        with process(command, log.parent, log.name) as proxy:
            def listener():
                return re.search(r"rift: listening on 127\.0\.0\.1:(\d+)", log.read_text())
            wait_ready(proxy, listener, log, timeout=10)
            port = int(listener()[1])
            with ThreadPoolExecutor(max_workers=1) as pool:
                for protocol in VERSIONS:
                    for threshold in (-1, 0, 64, 256):
                        server = pool.submit(backend_session, backend, protocol, threshold)
                        check_client(port, protocol, threshold)
                        server.result(timeout=10)
            for protocol in (764, 765, 768, 774):
                for case in ("login", "early", "trailing", "repeat", "ack"):
                    invalid_transition(backend, port, protocol, case)
            print("PASS: rejected 20 malformed, repeated or out-of-order phase transitions.")
            print(f"PASS: {len(VERSIONS) * 4} wire sessions, {len(VERSIONS)} protocol versions, four compression thresholds; "
                  "Python zlib verified both directions and state-correct disconnects.")
        events = [json.loads(line) for line in log.read_text().splitlines() if line.startswith("{")]
        lost = [e for e in events if e["failure"] == "backend_disconnected"]
        assert len(lost) == len(VERSIONS) * 4
        assert len({e["connection_id"] for e in lost}) == len(lost)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "rift")
    args = parser.parse_args()
    if not __debug__:
        parser.error("assertions must be enabled")
    check(args.binary.resolve())
