#!/usr/bin/env python3
"""Exercise the TinyGo example on Rift's real component runner."""

import argparse
import os
import secrets
import shutil
import tempfile
from contextlib import closing
from pathlib import Path

from proxy import Backend, Player
from script_gyr import check, running
from script_gyr_components import operator, ready_operator

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/plugins/go/rift.lua"


def test(binary, guest):
    os.environ["RIFT_ADMIN_TOKEN"] = secrets.token_hex(32)
    with tempfile.TemporaryDirectory() as directory, closing(Backend("lobby")) as backend:
        root = Path(directory)
        shutil.copy(guest, root / "hello.wasm")
        path = root / "rift.lua"
        source = EXAMPLE.read_text().replace(":25565", ":0").replace(":25566", f":{backend.port}")
        for grant in ("meta.name", "background.run", "background.defer", "background.resolve"):
            check(binary, path, source.replace(f'"{grant}",', ""), "linking failed")
        check(binary, path, source.replace('"Welcome"', "42"), "`greeting` must be a string")
        check(binary, path, source)
        assert not list(root.glob(".rift-*.store"))

        live = source.replace("return {", """
            return {
                admin = {
                    listen = "127.0.0.1:0", token_env = "RIFT_ADMIN_TOKEN",
                    permissions = {"read", "plugins", "execute"},
                },
        """, 1)
        path.write_text(live)
        with running(binary, path) as (port, wait):
            admin = ready_operator(wait)
            reply = operator(admin, "/api/command", "plugins run hi")
            assert reply["message"] == "Welcome from hello", reply
            with closing(Player(port, "Alex", 774)) as alex, closing(Player(port, "Steve", 774)) as steve:
                # The primary must match each worker handle to its own player's ticket.
                alex.command("hello banner")
                steve.command("hi banner")
                for player, name in ((steve, b"Steve"), (alex, b"Alex")):
                    line = b"Welcome, " + name + b"!"
                    edge = b"=" * len(line)
                    reply = player.message()
                    assert b"\n".join((edge, line, edge)) in reply, reply
                state = operator(admin, "/api/plugins")["components"][0]
                assert state["jobs"] == 2 and state["worker_running"], state
                for i in range(1, 33):
                    alex.command("hello" if i % 2 else "hi")
                    body = alex.message()
                    assert f"Welcome, Alex! #{i}".encode() in body, body
                steve.command("hi")
                assert b"Welcome, Steve! #1" in steve.message()
                assert operator(admin, "/api/command", "plugins restart hello")["ok"]
                alex.command("hello banner")
                assert b"\nWelcome, Alex!\n" in alex.message()
                alex.command("hi")
                assert b"Welcome, Alex! #33" in alex.message()
        assert (root / ".rift-hello.store").stat().st_size
        with running(binary, path) as (port, wait):
            ready_operator(wait)
            with closing(Player(port, "Steve", 774)) as steve:
                steve.command("hello")
                assert b"Welcome, Steve! #2" in steve.message()
        # Settings-only reloads require a primary without a background worker.
        hot = live.replace("background = true", "hot_reload = true")
        path.write_text(hot)
        with running(binary, path) as (port, wait):
            admin = ready_operator(wait)
            with closing(Player(port, "Alex", 774)) as alex:
                path.write_text(hot.replace('"Welcome"', "42"))
                wait("`greeting` must be a string")
                alex.command("hello")
                assert b"Welcome, Alex! #34" in alex.message()
                path.write_text(hot.replace('"Welcome"', '"Howdy"'))
                wait("reloaded configuration, revision 2")
                reply = operator(admin, "/api/command", "plugins run hi")
                assert reply["message"] == "Howdy from hello", reply
                alex.command("hi")
                assert b"Howdy, Alex! #35" in alex.message()
                path.write_text(hot.replace('{"greeting":"Welcome"}', '{}'))
                wait("reloaded configuration, revision 3")
                alex.command("hello")
                assert b"Hello, Alex! #36" in alex.message()
                state = operator(admin, "/api/plugins")["components"][0]
                assert state["restarts"] == 0, state
        # A failed job still resolves its ticket. A missing worker returns
        # immediately and leaves the next player command free to run.
        for config, reason in (
            (source.replace("Welcome", "x" * 80), b"Could not render your banner."),
            (source.replace("background = true", "background = false"), b"Banner worker unavailable."),
        ):
            path.write_text(config)
            with running(binary, path) as (port, _), closing(Player(port, "Alex", 774)) as alex:
                alex.command("hello banner")
                assert reason in alex.message()
                assert alex.where() == "lobby"
        assert not backend.errors, backend.errors
    print("ok: Go validation, hot reload, player and console commands, deferred banners and persistent store")


def policy(binary, guest):
    """Use a Go subscriber as the login responder with no network broker."""
    with tempfile.TemporaryDirectory() as directory, closing(Backend("lobby")) as backend:
        root = Path(directory)
        shutil.copy(guest, root / "policy.wasm")
        source = (EXAMPLE.parent / "policy/rift.lua").read_text()
        source = source.replace(":25565", ":0").replace(":25566", f":{backend.port}")
        path = root / "rift.lua"
        check(binary, path, source.replace('"bus.subscribe", ', ""), "linking failed")
        check(binary, path, source.replace('"Blocked"', '""'), "set blocked_name")
        check(binary, path, source)
        with running(binary, path) as (port, wait):
            with closing(Player(port, "Blocked", 774)) as refused:
                assert b"Login refused by Go" in refused.kicked, refused.kicked
            with closing(Player(port, "Alex", 774)) as accepted:
                assert accepted.where() == "lobby"
            path.write_text(source.replace('"Blocked"', '"Alex"'))
            wait("reloaded configuration, revision 2")
            with closing(Player(port, "Alex", 774)) as refused:
                assert b"Login refused by Go" in refused.kicked, refused.kicked
            with closing(Player(port, "Blocked", 774)) as accepted:
                assert accepted.where() == "lobby"
        # Local components do not have an authenticated QUIC principal.
        path.write_text(source.replace('subject = "policy.login"', 'subject = "policy.login", '
                                       'responder = "external", timeout_ms = 100, deny_message = "No policy"'))
        with running(binary, path) as (port, _), closing(Player(port, "Alex", 774)) as refused:
            assert b"No policy" in refused.kicked, refused.kicked
        assert not backend.errors, backend.errors
    print("ok: Go login responder, subscription, reply and required external identity")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--guest", type=Path, required=True)
    parser.add_argument("--policy", type=Path, help="also test the Go decision responder")
    args = parser.parse_args()
    test(args.binary.resolve(), args.guest.resolve())
    if args.policy:
        policy(args.binary.resolve(), args.policy.resolve())
