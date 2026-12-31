#!/usr/bin/env python3
"""Exercise a C reactor and its worker through the real Rift component runner."""

import argparse
from contextlib import closing
from pathlib import Path
import shutil
import tempfile

from proxy import Backend, Player
from script_gyr import check, running


EXAMPLE = Path(__file__).resolve().parents[1] / "examples/plugins/c/rift.lua"


def test(binary, guest):
    with tempfile.TemporaryDirectory() as directory, closing(Backend("lobby")) as backend:
        root = Path(directory)
        shutil.copyfile(guest, root / "upper.wasm")
        source = EXAMPLE.read_text().replace(":25565", ":0").replace(":25566", f":{backend.port}")
        path = root / "rift.lua"
        check(binary, path, source.replace('"players.message", ', ''), "linking failed")
        check(binary, path, source)
        with running(binary, path) as (port, _), closing(Player(port, "Alex", 774)) as a, \
                closing(Player(port, "Steve", 774)) as b:
            a.command("upper")
            assert b"Usage /upper" in a.message()
            for i in range(16):
                a.command(f"upper alex {i} à ☃")
                b.command(f"upper steve {i}")
                assert f"ALEX {i} à ☃".encode() in a.message()
                assert f"STEVE {i}".encode() in b.message()
        path.write_text(source.replace("background = true", "background = false"))
        with running(binary, path) as (port, _), closing(Player(port, "Alex", 774)) as a:
            a.command("upper job")
            assert b"Worker unavailable" in a.message()
        assert not backend.errors, backend.errors
    print("ok: C command, worker isolation, UTF-8 results and disabled worker handling")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--guest", type=Path, required=True)
    args = parser.parse_args()
    test(args.binary.resolve(strict=True), args.guest.resolve(strict=True))
