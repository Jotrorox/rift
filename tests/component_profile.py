#!/usr/bin/env python3
"""Verify authenticated profile properties using a live C component.

    sdk/c/build.sh tests/fixtures/guests/profile.c -o build/profile.wasm
    python3 tests/component_profile.py --binary ./rift --guest build/profile.wasm
"""
import argparse
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import threading
from urllib.parse import parse_qs, urlparse

from managed_gyr import Proxy, await_condition, free_range
from minecraft import PROTOCOLS, read_varint
from proxy import Backend, Player, SECRET, online_login


class Session(BaseHTTPRequestHandler):
    def do_GET(self):
        name = parse_qs(urlparse(self.path).query)["username"][0]
        properties = [
            {"name": "textures", "value": "x" * 4097, "signature": "fixture-signature"},
            {"name": "custom", "value": "café"},
            {"name": "empty", "value": "", "signature": ""},
        ] if name == "Signed" else []
        identity = {"Signed": "11", "Bare": "22", "Reused": "33"}[name] * 16
        data = json.dumps({"id": identity, "name": name, "properties": properties}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


@contextmanager
def joined(proxy, name):
    (kind, body), client = online_login(proxy.front, name, 774)
    try:
        assert kind == 3, (kind, body, proxy.log.read_text())
        client.threshold = read_varint(io.BytesIO(body))
        assert client.receive()[0] == 2
        player = Player.__new__(Player)
        player.protocol, player.ids, player.client = 774, PROTOCOLS[774], client
        client.send(3)
        player.configure()
        assert player.where() == "lobby"
        yield player
    finally:
        client.socket.close()
        await_condition(lambda: all(p["name"] != name for p in proxy.request("players")["players"]))


def check_guest(player, pair=False):
    player.command("profile pair" if pair else "profile")
    message = player.message()
    assert b"profile ok" in message, message


def exercise(binary, guest, root, lobby, games, url):
    shutil.copyfile(guest, root / "profile.wasm")
    extra = """
        forwarding = { mode = "velocity" },
        authentication = { online_mode = true },
        components = { profile = {path = "profile.wasm", allow = {"players.get", "players.list"}} },
    """
    servers = f"lobby='127.0.0.1:{lobby.port}', games='127.0.0.1:{games.port}'"
    proxy = Proxy(binary, root, free_range(2), servers, "lobby", extra)
    proxy.env.update(RIFT_TEST_SESSION_URL=url, RIFT_FORWARDING_SECRET=SECRET.decode())
    proxy.check()
    # Online mode generates a fresh server key before binding the listener.
    with proxy.running(startup_timeout=30):
        with joined(proxy, "Signed") as first:
            check_guest(first)
            with joined(proxy, "Bare") as second:
                check_guest(second, pair=True)
                check_guest(first, pair=True)
            first.command("server games")
            first.moved()
            assert first.where() == "games"
            check_guest(first)
            assert games.forwarded[0] == lobby.forwarded[0]
            assert b"fixture-signature" in games.forwarded[0]
        # Both sessions have departed. The next join reuses the first
        # directory slot and must never see the former player's signature.
        with joined(proxy, "Reused") as next_player:
            check_guest(next_player)
        assert b"fixture-signature" not in lobby.forwarded[-1]
    assert not lobby.errors and not games.errors, (lobby.errors, games.errors)
    print("ok: component profile properties, signed and unsigned values, transfers and slot reuse")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("./rift"))
    parser.add_argument("--guest", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__:
        parser.error("assertions must be enabled")
    with ThreadingHTTPServer(("127.0.0.1", 0), Session) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}/session/minecraft/hasJoined"
        try:
            with TemporaryDirectory(prefix="rift-profile-") as directory, \
                    closing(Backend("lobby", forwarding=True)) as lobby, \
                    closing(Backend("games", forwarding=True)) as games:
                exercise(args.binary.resolve(), args.guest.resolve(), Path(directory), lobby, games, url)
        finally:
            server.shutdown()
            thread.join(timeout=3)


if __name__ == "__main__":
    main()
