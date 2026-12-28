#!/usr/bin/env python3
"""Exercise the Rust component with login, localization and a live inventory click."""

import argparse
import io
import os
import re
import secrets
import shutil
import tempfile
from contextlib import closing
from pathlib import Path

from minecraft import read_varint, varint
from presentation_gyr import Lobby, Viewer, plain
from proxy import Player, offline
from script_gyr import check, running
from script_gyr_components import operator, ready_operator

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/plugins/rust/rift.lua"


def menu(player):
    player.command("welcome menu")
    slot = io.BytesIO(player.expect(player.open_id))
    window = read_varint(slot)
    assert b"Your mailbox" in slot.read()
    for _ in range(5):
        packet = io.BytesIO(player.expect(player.slot_id))
        assert read_varint(packet) == window
        version = read_varint(packet)
        assert b"Welcome to the lobby!" not in packet.read()
    assert player.expect(94) == b"\0"
    player.click(window, version)
    assert player.expect(17) == varint(window)
    assert plain(player.message()) == "Welcome to the lobby!"


def run(binary, guest):
    os.environ["RIFT_ADMIN_TOKEN"] = secrets.token_hex(32)
    with tempfile.TemporaryDirectory() as directory, closing(Lobby("lobby")) as backend:
        root = Path(directory)
        shutil.copy(guest, root / "welcome.wasm")
        source = EXAMPLE.read_text().replace(":25565", ":0").replace(":25566", f":{backend.port}")
        path = root / "rift.lua"
        for grant in ("players.menu", "players.lookup", "players.search", "players.set-language",
                      "permissions.groups", "meta.version", "text.to-mini"):
            check(binary, path, source.replace(f'"{grant}",', ""), "linking failed")
        check(binary, path, source.replace('"Blocked"', "5"), "invalid type")
        check(binary, path, source)
        live = source.replace("return {", """
            return {
                translation = {detect = false}, server_list = false,
                permissions = {
                    groups = { guide = {}, staff = { inherits = { "guide" } } },
                    users = { Alex = { inherits = { "staff" } } },
                },
                admin = {
                    listen = "127.0.0.1:0", token_env = "RIFT_ADMIN_TOKEN",
                    permissions = {"read", "plugins", "execute"},
                },
        """, 1)
        path.write_text(live)
        with running(binary, path) as (port, wait):
            admin = ready_operator(wait)

            def console(args=""):
                return operator(admin, "/api/command", ("plugins run welcome " + args).strip())["message"]

            uuid = offline("Alex").hex

            def check_record(target, state, language):
                reply = console("player " + target)
                expected = rf"Alex \({uuid}\) {state} on lobby, language {language}, seen (\d+) to (\d+)"
                record = re.fullmatch(expected, reply)
                assert record and 0 < int(record[1]) <= int(record[2]), reply

            assert console() == "Menus opened: 0"
            release = (EXAMPLE.parents[3] / "VERSION").read_text().strip()
            assert console("version") == f"Version {release}"
            assert console("player Unknown") == "Unknown player"
            assert console("search z") == "No matches"
            with closing(Player(port, "Blocked", 774)) as refused:
                assert b"Login refused by Rust" in refused.kicked, refused.kicked
            with Viewer(port, 774, name="Alex") as player:
                player.command("salute")
                response = player.message()
                assert plain(response) == "Willkommen, Alex!" and "gold" in str(response), response
                assert console("search aL") == "Alex"
                assert set(console("groups Alex").split(", ")) == {"default", "staff", "guide"}
                preview = console("preview Alex")
                assert "gold" in preview and "Willkommen, Alex!" in preview, preview
                check_record("aLeX", "online", "auto")
                player.command("welcome language !")
                assert plain(player.message()) == "invalid player language"
                player.command("welcome language en")
                assert plain(player.message()) == "Language updated."
                player.command("welcome language")
                assert plain(player.message()) == "Client de_de, language en"
                player.command("welcome")
                assert plain(player.message()) == "Welcome, Alex!"
                preview = console("preview " + uuid)
                assert "gold" in preview and "Welcome, Alex!" in preview, preview
                check_record(uuid, "online", "en")
                menu(player)
                assert console() == "Menus opened: 1"
                path.write_text(live.replace('"Blocked"', "5"))
                wait("invalid type")
                with closing(Player(port, "Blocked", 774)) as refused:
                    assert b"Login refused by Rust" in refused.kicked, refused.kicked
                path.write_text(live.replace('"Blocked"', '"Steve"'))
                wait("reloaded configuration, revision 2")
                with closing(Player(port, "Steve", 774)) as refused:
                    assert b"Login refused by Rust" in refused.kicked, refused.kicked
                with Viewer(port, 774, name="Blocked") as accepted:
                    accepted.command("welcome")
                    assert plain(accepted.message()) == "Willkommen, Blocked!"
                assert console() == "Menus opened: 1"
                state = operator(admin, "/api/plugins")["components"][0]
                assert state["restarts"] == 0, state
                assert operator(admin, "/api/command", "plugins restart welcome")["ok"]
                assert console() == "Menus opened: 0"
                menu(player)
            check_record("Alex", "offline", "en")
            with Viewer(port, 774, name="Alex") as player:
                player.command("welcome")
                assert plain(player.message()) == "Welcome, Alex!"
                player.command("welcome language auto")
                assert plain(player.message()) == "Language updated."
                player.command("salute")
                assert plain(player.message()) == "Willkommen, Alex!"
            check_record(uuid, "offline", "auto")
            assert not backend.forwarded and not backend.errors, (backend.forwarded, backend.errors)
    print("ok: Rust login, localization, history, groups, version, markup, menu, hot reload and restart")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--guest", type=Path, required=True)
    args = parser.parse_args()
    run(args.binary.resolve(), args.guest.resolve())
