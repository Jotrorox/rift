#!/usr/bin/env python3
"""Exercise the data and config preopens through the C SDK and a real worker."""

import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import secrets
import shutil
import tempfile

from proxy import Backend, Player
from script_gyr import check, running
from script_gyr_components import operator, ready_operator, source


def exercise(binary, guest):
    os.environ["RIFT_ADMIN_TOKEN"] = secrets.token_hex(24)
    os.environ["RIFT_FIXTURE_LABEL"] = "isolated"
    os.environ["RIFT_FIXTURE_PRIVATE"] = "private"
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        backend = Backend("lobby")
        cleanup.callback(backend.close)
        cfg = root / "rift.lua"
        plugin = root / "plugins" / "files"
        (plugin / "config").mkdir(parents=True)
        settings = plugin / "config" / "name"
        settings.write_text("Ada")
        visits = plugin / "data" / "visits" / "count"
        generation = plugin / "data" / "generation"
        shutil.copy(guest, plugin / "plugin.wasm")
        original = source(backend.port).replace('{"plugins"}', '{"plugins","read"}')
        original = original.replace('guard = {path = "guard.wasm", config_json = "{}"}', '''
            files = {
                path = "plugins/files/plugin.wasm",
                allow = {"meta.data-dir", "meta.config-dir", "log.log"},
                env = {"RIFT_FIXTURE_LABEL"},
            }''')
        check(binary, cfg, original.replace('"meta.data-dir", ', ''), "linking failed")
        check(binary, cfg, original.replace('"meta.config-dir", ', ''), "linking failed")
        check(binary, cfg, original.replace('"RIFT_FIXTURE_LABEL"', '"BAD=VALUE"'), "environment name")
        check(binary, cfg, original.replace('"RIFT_FIXTURE_LABEL"', '"RIFT_FIXTURE_PRIVATE"'), "failed")
        link = plugin / "config" / "link"
        try:
            link.symlink_to(settings)
        except OSError:
            pass
        else:
            check(binary, cfg, original, "invalid plugin tree")
            link.unlink()
        # A nonportable output path has no valid host destination. Reject it
        # during validation, before activation could commit a private store.
        check(binary, cfg, original.replace('files = {', 'files = { config_json = "true",'), "failed")
        check(binary, cfg, original)
        assert not visits.exists() and not generation.exists() and settings.read_text() == "Ada"
        with running(binary, cfg) as (port, wait):
            admin = ready_operator(wait)
            wait(r"component files .*guest standard output")
            wait(r"component files .*guest standard error")
            assert visits.read_text() == "1"
            player = Player(port, "Visitor", 774)
            try:
                player.command("visit")
                assert b"visit 2" in player.message()
                assert visits.read_text() == "2"
            finally:
                player.close()
            assert operator(admin, "/api/command", "plugins restart files")["ok"]
            assert visits.read_text() == "3"
        with running(binary, cfg) as (port, wait):
            ready_operator(wait)
            assert visits.read_text() == generation.read_text() == "4"
            # An operator edit wins over a stale in-memory WASI snapshot.
            # The guest's next write must leave the external change intact.
            visits.write_text("81")
            player = Player(port, "Visitor", 774)
            try:
                player.command("visit")
                wait(r"component files .*component failed")
                assert visits.read_text() == "81"
                assert generation.read_text() == "4", "stale snapshot published a partial update"
            finally:
                player.close()
        assert settings.read_text() == "Ada" and not (plugin / "config" / "forbidden").exists()
        print("ok: WASI preopens, environment, stdout, stderr and persistent nested files")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--guest", type=Path, required=True)
    args = parser.parse_args()
    exercise(args.binary.resolve(), args.guest.resolve())
