#!/usr/bin/env python3
"""The Gyr proxy in front of two real Pumpkin servers (Python 3.11+).

    gyr/tests/pumpkin.py --binary gyr/rift-gyr

A scripted player logs in through the proxy, loads chunks, moves to the other
server and back with /server, and is moved again when its server crashes. (One
that stops in order kicks its players itself, and the proxy passes that on.)
"""
import argparse
from pathlib import Path
import platform
import sys
import tempfile
import time
import uuid

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "tests")]
from minecraft import (PROTOCOLS, SERVERS, Client, client_settings, download, login_start, play, process,  # noqa: E402
                       pumpkin_config, status, status_ready, string, teleport_acknowledgement, unused_port, wait_ready)
from proxy import proxy, read_varint  # noqa: E402
import io  # noqa: E402

NAME = "pumpkin-macos-arm64" if platform.system() == "Darwin" else "pumpkin"
PROTOCOL = SERVERS[NAME]["protocol"]
IDS = PROTOCOLS[PROTOCOL]


class Player:
    def __init__(self, port, name):
        self.client = Client(port, 2, PROTOCOL)
        self.client.send(0, login_start(name, uuid.uuid4(), PROTOCOL))
        while (packet := self.client.receive())[0] != 2:
            assert packet[0] == 3, packet
            self.client.threshold = read_varint(io.BytesIO(packet[1]))
        self.client.send(3)
        self.client.send(0, client_settings(PROTOCOL))
        self.configure()

    def configure(self):
        while True:
            packet_id, body = self.client.receive()
            if packet_id == IDS["known_packs"]:
                self.client.send(7, b"\0")
            elif packet_id in (4, 5):
                self.client.send(packet_id, body)
            elif packet_id == 3:
                return self.client.send(3)
            assert packet_id != 2, body

    def play(self, until_moved=False):
        """Plays until the world is there and the server has accepted a keepalive reply."""
        seen = dict(join=0, position=0, chunk=0, keepalive=0)
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            packet_id, body = self.client.receive()
            for key in seen:
                seen[key] += packet_id == IDS[key]
            if packet_id == IDS["position"]:
                self.client.send(0, teleport_acknowledgement(body, PROTOCOL))
                if IDS["loaded"] is not None:
                    self.client.send(IDS["loaded"])
            elif packet_id == IDS["batch_finished"]:
                self.client.send(IDS["batch_reply"], b"\x41\x20\0\0")
            elif packet_id == IDS["keepalive"]:
                self.client.send(IDS["keepalive_reply"], body)
            elif packet_id == IDS["start_configuration"]:
                assert until_moved, "moved without being asked"
                self.client.send(IDS["configuration_ack"])
                return self.configure()
            assert packet_id != IDS["disconnect"], body
            if not until_moved and seen["keepalive"] >= 2 and all(seen.values()):
                return seen["chunk"]
        raise AssertionError(f"incomplete play: {seen}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    binary = str(parser.parse_args().binary.resolve())
    server = download(NAME)
    server.chmod(0o755)
    with tempfile.TemporaryDirectory() as root:
        ports, directories = [unused_port(), unused_port()], [Path(root) / "one", Path(root) / "two"]
        for port, directory in zip(ports, directories):
            directory.mkdir()
            compression = directory.name == "one"
            (directory / "pumpkin.toml").write_text(pumpkin_config(port, compression, directory.name))
        with process([str(server)], directories[0], "server.log", server=True) as one:
            wait_ready(one, lambda: status_ready(ports[0], PROTOCOL), directories[0] / "server.log")
            config = f"""return {{
                listeners = {{ public = "127.0.0.1:0" }},
                backends = {{ one = "127.0.0.1:{ports[0]}", two = "127.0.0.1:{ports[1]}" }},
                routes = {{ public = "one" }}, fallback = true,
            }}"""
            with proxy(binary, config) as (front, _):
                assert status(front, PROTOCOL) == status(ports[0], PROTOCOL)
                chunks, compressed = play(front, "Direct", PROTOCOL, pumpkin=True)
                print(f"ok: rift's own client played through the proxy ({chunks} chunks, {compressed} compressed packets)")
                with process([str(server)], directories[1], "server.log", server=True) as two:
                    wait_ready(two, lambda: status_ready(ports[1], PROTOCOL), directories[1] / "server.log")
                    player = Player(front, "Walker")
                    print(f"ok: one: {player.play()} chunks")
                    for target in ("two", "one", "two"):
                        player.client.send(IDS["command"], string(f"server {target}"))
                        player.play(until_moved=True)
                        print(f"ok: {target}: {player.play()} chunks")
                    two.kill()
                    player.play(until_moved=True)
                    print(f"ok: moved to one when two crashed: {player.play()} chunks")
                    player.client.__exit__()
    print("PASS")


if __name__ == "__main__":
    main()
