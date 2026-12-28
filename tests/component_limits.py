#!/usr/bin/env python3
"""Check Wasm resource limits in both primary and background instances."""
import argparse
import os
from pathlib import Path
import secrets
import shutil
import tempfile

from plugin_limits import quoted
from plugins_persistent import check, config, eventually, extension, inventory, ready_operator, running


def exercise(binary, guest):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "rift.lua"
        shutil.copy(guest, root / "limits.wasm")

        def source(marker, options):
            return config(25566, f'''limits={{path="limits.wasm", timeout_ms=10000, http=true,
                deadlines={{init=10000}}, config_json={quoted(marker)}, {options}}}''')

        # Initial guest allocation, memory.grow and work-init must all use
        # the same cap, including limits above the previous 64 MiB ceiling.
        check(binary, path, source("s", "memory_limit_mb=4, background=true"))
        check(binary, path, source("a", "memory_limit_mb=64"), "unexpected linear memory growth")
        check(binary, path, source("a", "memory_limit_mb=80, background=true"))
        check(binary, path, source("a", "memory_limit_mb=0"))
        check(binary, path, source("a", "memory_limit_mb=4096"))
        check(binary, path, source("f", "memory_limit_mb=512"), "Fuel")

        path.write_text(source("a", "hot_reload=true, background=true"))
        with running(binary, path) as (_, wait):
            admin = ready_operator(wait)
            eventually(lambda: extension(admin, "limits", "/value"), lambda value: value == "a")
            path.write_text(source("b", "hot_reload=true, background=true"))
            wait("reloaded configuration, revision 2")
            assert inventory(admin)["limits"]["restarts"] == 0
            assert extension(admin, "limits", "/value") == "b"
    print("ok Wasm subscriptions, timers, memory growth, full settings and hot reload")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--guest", type=Path, required=True)
    args = parser.parse_args()
    os.environ["RIFT_ADMIN_TOKEN"] = secrets.token_hex(24)
    exercise(args.binary.resolve(), args.guest.resolve())
