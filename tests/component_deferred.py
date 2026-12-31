#!/usr/bin/env python3
"""Exercise delayed guest decisions, cancellation and restart on live connections."""

import argparse
from contextlib import closing
import io
import os
from pathlib import Path
import secrets
import shutil
import tempfile
import time

from minecraft import read_varint, string, varint
from network_gyr import settings_id
from presentation_gyr import component, plain, read_string
from proxy import Backend, Player
from script_gyr import check, running
from script_gyr_components import operator, ready_operator


def suggestions(player):
    protocol = player.protocol
    player.client.send(settings_id(protocol) + 1, varint(402) + string("/deferred N"))
    packet, data = player.client.receive()
    assert packet == (16 if protocol == 764 else 15), packet
    stream = io.BytesIO(data)
    assert [read_varint(stream) for _ in range(4)] == [402, 10, 1, 3]
    assert read_string(stream) == "now" and stream.read(1) == b"\x01"
    rich = component(stream, protocol)
    assert plain(rich) == "Answer now" and rich["color"] == "green", rich
    assert read_string(stream) == "next" and stream.read(1) == b"\0"
    assert read_string(stream) == "never" and stream.read(1) == b"\x01"
    assert plain(component(stream, protocol)) == "mini:<red>Literal"
    assert not stream.read()
    for request, text, count in [(403, "/choices l", 1), (404, "/deferred L", 100)]:
        player.client.send(settings_id(protocol) + 1, varint(request) + string(text))
        packet, data = player.client.receive()
        assert packet == (16 if protocol == 764 else 15), packet
        stream = io.BytesIO(data)
        assert [read_varint(stream) for _ in range(4)] == [request, len(text) - 1, 1, count]
        if count == 1:
            assert read_string(stream) == "Last" and stream.read(1) == b"\0"
        else:
            for i in range(count):
                assert read_string(stream) == f"late-{i}" and stream.read(1) == b"\1"
                tip = component(stream, protocol)
                assert plain(tip) == "r" * 1024 and tip["color"] == "gold"
        assert not stream.read()


def test(binary, guest):
    os.environ["RIFT_ADMIN_TOKEN"] = secrets.token_hex(32)
    with tempfile.TemporaryDirectory() as directory, closing(Backend("lobby")) as lobby, \
            closing(Backend("games", -1)) as games:
        root = Path(directory)
        shutil.copyfile(guest, root / "deferred.wasm")
        source = """
          return {
            authentication = {allow_offline_hooks = true},
            listeners = {public = "127.0.0.1:0"},
            admin = {listen = "127.0.0.1:0", permissions = {"read", "plugins", "execute"}},
            backends = {lobby = "127.0.0.1:%d", games = "127.0.0.1:%d"},
            routes = {public = "lobby"},
            components = {
              decisions = {
                path = "deferred.wasm",
                allow = {"background.defer", "background.resolve", "timers.after", "log.log"},
              },
            },
          }
        """ % (lobby.port, games.port)
        path = root / "rift.lua"
        for grant in ["background.defer", "background.resolve"]:
            check(binary, path, source.replace(f'"{grant}",', ""), "linking failed")
        check(binary, path, source)
        with running(binary, path) as (port, wait):
            admin = ready_operator(wait)
            with closing(Player(port, "Blocked", 774)) as blocked:
                assert b"Denied later" in blocked.kicked, blocked.kicked
                assert not lobby.players and not games.players
            with closing(Player(port, "Older", 764)) as older:
                suggestions(older)
            with closing(Player(port, "Alex", 774)) as a, closing(Player(port, "Mapped", 774)) as b:
                assert a.where() == "lobby" and b.where() == "games"
                suggestions(a)
                a.command("deferred slow")
                b.command("deferred fast ☃")
                assert "Later fast ☃".encode() in b.message()
                assert b"Later slow" in a.message()
                a.command("say test")
                assert b"Moderated later" in a.message()
                a.command("server games")
                a.moved()
                assert a.where() == "games"
                # A disconnect packet (unlike EOF) invokes the kick hook.
                packet = varint(a.ids["disconnect"]) + b"\x08\x00\x06Closed"
                games.sockets[-1].sendall(varint(len(packet)) + packet)
                a.moved()
                assert plain(component(io.BytesIO(a.message()), a.protocol)) == "You were kicked from games: Closed"
                assert a.where() == "lobby"

                start = time.monotonic()
                a.command("deferred timeout")
                wait("holding timeout")
                b.command("deferred different")
                assert b"Later different" in b.message()
                assert b"could not run" in a.message()
                assert time.monotonic() - start >= 0.9
                a.command("deferred now")
                assert b"Immediate" in a.message()

                a.command("deferred retire")
                wait("holding retire")
                assert operator(admin, "/api/command", "plugins restart decisions")["ok"]
                assert b"could not run" in a.message()
                a.command("deferred now")
                assert b"Immediate" in a.message()
                # A hook that resolved early still has to return cleanly.
                a.command("deferred trap")
                assert b"could not run" in a.message()
                assert operator(admin, "/api/command", "plugins restart decisions")["ok"]
                b.command("deferred recovered")
                assert b"Later recovered" in b.message()
            assert not lobby.errors and not games.errors, (lobby.errors, games.errors)
    print("ok: JSON and NBT tooltips, all six deferred hooks, concurrent tickets, duplicate, stale and late replies, restart and trap")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--guest", type=Path, required=True)
    args = parser.parse_args()
    test(args.binary.resolve(strict=True), args.guest.resolve(strict=True))
