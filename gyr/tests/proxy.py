#!/usr/bin/env python3
"""End-to-end checks of the Gyr proxy against scripted backends (Python 3.11+).

    gyr/tests/proxy.py --binary gyr/rift-gyr

What ../tests/protocol_wire.py does not reach: the Lua file and its hooks,
/server, fallback, Velocity forwarding, status, and compression thresholds
that differ between the two sides.
"""
import argparse
import contextlib
import hashlib
import hmac
import io
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from minecraft import Client, PROTOCOLS, login_start, read_varint, status, string, varint  # noqa: E402

SECRET = b"a test secret"
MODERN = [number for number in PROTOCOLS if number >= 764]
BIG = bytes(range(256)) * 2000


def offline(name):
    return uuid.UUID(bytes=hashlib.md5(f"OfflinePlayer:{name}".encode()).digest(), version=3)


class Backend:
    """A server that logs players in and answers in play; one thread per client."""

    def __init__(self, name, threshold=256, forwarding=False):
        self.name, self.threshold, self.forwarding = name, threshold, forwarding
        self.players, self.settings, self.forwarded = [], [], []
        self.refuse = None
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.sockets = []
        self.errors = []
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            self.sockets.append(sock)
            threading.Thread(target=self.run, args=(sock,), daemon=True).start()

    def run(self, sock):
        try:
            self.session(sock)
        except (EOFError, OSError):
            pass
        except Exception as error:  # reported by the test
            self.errors.append(error)
        finally:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()

    def session(self, sock):
        peer = Client.__new__(Client)
        peer.socket, peer.reader, peer.threshold = sock, sock.makefile("rb"), None
        peer.compressed_packets = peer.sent_compressed_packets = 0
        peer.deadline = time.monotonic() + 60
        _, body = peer.receive()
        body = io.BytesIO(body)
        protocol = read_varint(body)
        body.read(read_varint(body) + 2)
        if read_varint(body) == 1:
            peer.receive()
            peer.send(0, string('{"description":"%s"}' % self.name))
            peer.send(*peer.receive())
            return
        _, body = peer.receive()
        body = io.BytesIO(body)
        name = body.read(read_varint(body)).decode()
        if self.refuse:
            peer.send(0, string('{"text":"%s"}' % self.refuse))
            return
        if self.forwarding:
            peer.send(4, varint(0xFFFFFF85) + string("velocity:player_info") + b"\4")
            packet_id, body = peer.receive()
            assert packet_id == 2 and body[:6] == varint(0xFFFFFF85) + b"\1", body[:10]
            mac, data = body[6:38], body[38:]
            assert hmac.digest(SECRET, data, "sha256") == mac, "forwarding signature"
            self.forwarded.append(data)
        if self.threshold >= 0:
            peer.send(3, varint(self.threshold))
            peer.threshold = self.threshold
        identity = offline(name)
        peer.send(2, identity.bytes + string(name) + b"\0"
                  + (uuid.UUID(int=2).bytes if protocol >= 776 else b"")
                  + (b"\0" if protocol in (766, 767) else b""))
        assert peer.receive() == (3, b"")
        self.players.append(name)
        finish = 3 if protocol >= 766 else 2
        peer.send(7 if protocol >= 766 else 5, b"registry of " + self.name.encode())
        peer.send(finish)
        while (packet := peer.receive()) != (finish, b""):
            if packet[0] == 0:
                self.settings.append(packet[1])
        # In play: 0x7e says who this is, 0x7f echoes, 0x7d closes.
        while True:
            packet_id, body = peer.receive()
            if packet_id == 0x7E:
                peer.send(0x7E, self.name.encode())
            elif packet_id == 0x7F:
                peer.send(0x7F, body)
            elif packet_id == 0x7D:
                return
            elif packet_id == PROTOCOLS[protocol]["command"]:
                peer.send(0x7C, body)

    def close(self):
        self.listener.close()
        for sock in self.sockets:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)


class Player:
    def __init__(self, port, name, protocol, hostname="localhost"):
        self.protocol, self.ids = protocol, PROTOCOLS[protocol]
        self.client = Client(port, 2, protocol, hostname)
        self.client.send(0, login_start(name, offline(name), protocol))
        while True:
            packet_id, body = self.client.receive()
            if packet_id == 3:
                threshold = read_varint(io.BytesIO(body))
                self.client.threshold = threshold
            elif packet_id == 0:
                self.kicked = body
                return
            else:
                assert packet_id == 2, packet_id
                break
        self.kicked = None
        self.client.send(3)
        self.client.send(0, b"settings of " + name.encode())
        self.configure()

    def configure(self):
        finish = 3 if self.protocol >= 766 else 2
        self.registry = None
        while True:
            packet_id, body = self.client.receive()
            if packet_id == finish:
                break
            self.registry = body
        self.client.send(finish)

    def where(self):
        self.client.send(0x7E)
        packet_id, body = self.client.receive()
        assert packet_id == 0x7E, (packet_id, body)
        return body.decode()

    def echo(self, data):
        self.client.send(0x7F, data)
        assert self.client.receive() == (0x7F, data)

    def command(self, line):
        self.client.send(self.ids["command"], string(line))

    def moved(self):
        """The proxy starts a new configuration; packets already on the way are fine."""
        packet_id, _ = self.client.receive()
        assert packet_id == self.ids["start_configuration"], packet_id
        self.client.send(0x7F, b"meant for the old server")
        self.client.send(self.ids["configuration_ack"])
        self.configure()

    def message(self):
        packet_id, body = self.client.receive()
        assert packet_id == self.ids["system_chat"], packet_id
        return body

    def close(self):
        self.client.__exit__()


@contextlib.contextmanager
def proxy(binary, config):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "rift.lua"
        path.write_text(config)
        log = open(Path(directory) / "log", "w+")
        process = subprocess.Popen([binary, "--config", str(path)], stdout=log, stderr=log,
                                   env=os.environ | {"RIFT_FORWARDING_SECRET": SECRET.decode()})
        text = lambda: (Path(directory) / "log").read_text()
        try:
            deadline = time.monotonic() + 10
            while not (found := re.search(r"listening on 127\.0\.0\.1:(\d+)", text())):
                assert process.poll() is None and time.monotonic() < deadline, text()
                time.sleep(0.02)
            yield int(found[1]), text
            assert process.poll() is None, text()
        finally:
            process.kill()
            process.wait()
            log.close()


def configuration(*backends, extra=""):
    listed = ", ".join(f'{b.name} = "127.0.0.1:{b.port}"' for b in backends)
    return f"""
local seen = 0
return {{
    listeners = {{ public = "127.0.0.1:0" }},
    backends = {{ {listed} }},
    routes = {{ public = {{ ["localhost"] = "{backends[0].name}" }} }},
    {extra}
}}
"""


def check_switch(binary):
    lobby, games = Backend("lobby", 256), Backend("games", 64)
    plain = Backend("plain", -1)
    with proxy(binary, configuration(lobby, games, plain)) as (port, _):
        for protocol in MODERN:
            player = Player(port, "Walker", protocol)
            assert player.registry == b"registry of lobby" and player.where() == "lobby"
            player.command("say hello")
            assert player.client.receive() == (0x7C, string("say hello"))
            for target in (games, plain, lobby):
                player.command(f"server {target.name}")
                player.moved()
                assert player.registry == b"registry of " + target.name.encode()
                assert player.where() == target.name
                for data in (b"", b"small", b"x" * 63, b"x" * 300, BIG):
                    player.echo(data)
                assert target.settings[-1] == b"settings of Walker"
            player.command("server lobby")
            assert b"already" in player.message()
            player.command("server nowhere")
            assert all(name in player.message() for name in (b"lobby",))
            assert player.where() == "lobby"
            player.close()
        games.refuse = "Full."
        player = Player(port, "Walker", 774)
        player.command("server games")
        assert b"refused" in player.message()
        games.listener.close()
        player.command("server games")
        assert b"cannot be reached" in player.message()
        assert player.where() == "lobby"
        player.close()
    for backend in (lobby, games, plain):
        assert not backend.errors, backend.errors
        backend.close()
    print(f"ok: /server on {len(MODERN)} versions, across thresholds 256, 64 and none")


def check_fallback(binary):
    lobby, games = Backend("lobby", 256), Backend("games", 64)
    with proxy(binary, configuration(lobby, games, extra="fallback = true,")) as (port, _):
        for protocol in MODERN:
            player = Player(port, "Faller", protocol)
            player.command("server games")
            player.moved()
            player.client.send(0x7D)
            player.moved()
            assert player.where() == "lobby"
            player.close()
        # The other server is down too.
        player = Player(port, "Faller", 774)
        games.close()
        time.sleep(0.05)
        player.client.send(0x7D)
        packet_id, body = player.client.receive()
        assert packet_id == player.ids["disconnect"] and b"connection was lost" in body
        player.close()
    lobby.close()
    print("ok: fallback, and the kick when there is nowhere to go")


def check_hooks(binary):
    lobby, games = Backend("lobby"), Backend("games")
    hooks = """
    on_route = function(c)
        seen = seen + 1
        assert(c.listener == "public" and c.peer_ip == "127.0.0.1")
        if c.host == "games.example" then return "games" end
        if c.host == "broken.example" then error("on purpose") end
        if c.host == "typo.example" then return "gamse" end
    end,
    on_login = function(p)
        if p.name == "Banned" then return 'You are "banned", ' .. p.name end
        print("login", p.name, p.uuid, p.protocol, seen, rift.players())
    end,
"""
    with proxy(binary, configuration(lobby, games, extra=hooks)) as (port, log):
        for host, expected in (("localhost", "lobby"), ("games.example", "games"),
                               ("LOCALHOST", "lobby"), ("localhost.", "lobby")):
            player = Player(port, "Hooked", 774, host)
            assert player.where() == expected, host
            player.close()
        for host, why in (("nowhere.example", b"no server"), ("broken.example", b"could not choose"),
                          ("typo.example", b"could not choose")):
            player = Player(port, "Hooked", 774, host)
            assert why in player.kicked, (host, player.kicked)
            player.close()
        player = Player(port, "Banned", 774)
        assert player.kicked[1:] == b'{"text":"You are \\"banned\\", Banned"}', player.kicked
        player.close()
        assert f"login\tHooked\t{offline('Hooked')}\t774\t1\t0" in log(), log()
        assert "on purpose" in log()
        # As many at once as macOS queues for one listener (kern.ipc.somaxconn is
        # 128), every one through both hooks.
        failed = []

        def visit(i):
            try:
                player = Player(port, f"P{i}", 774, "games.example")
                assert player.where() == "games"
                player.close()
            except Exception as error:
                failed.append(error)
        threads = [threading.Thread(target=visit, args=(i,)) for i in range(100)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not failed, failed[:3]
        assert status(port)["description"] == "lobby"
        assert status(port, hostname="games.example")["description"] == "games"
    lobby.close()
    games.close()
    print("ok: on_route, on_login, status by hostname, 100 players at once")


def check_forwarding(binary):
    lobby, games = Backend("lobby", forwarding=True), Backend("games", forwarding=True)
    extra = 'forwarding = { mode = "velocity" },'
    with proxy(binary, configuration(lobby, games, extra=extra)) as (port, _):
        player = Player(port, "Forwarded", 774)
        player.command("server games")
        player.moved()
        assert player.where() == "games"
        player.close()
    expected = (b"\4" + string("127.0.0.1") + offline("Forwarded").bytes + string("Forwarded") + b"\0")
    assert lobby.forwarded == games.forwarded == [expected], lobby.forwarded
    with proxy(binary, configuration(lobby, games)) as (port, _):
        assert b"not configured" in Player(port, "Forwarded", 774).kicked
    lobby.close()
    games.close()
    print("ok: Velocity forwarding, signed, to the first server and the next")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    binary = str(parser.parse_args().binary.resolve())
    for check in (check_switch, check_fallback, check_hooks, check_forwarding):
        check(binary)
    print("PASS")
