#!/usr/bin/env python3
"""Exercise the platform reload signal independently of the file watcher."""
import argparse
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time

from admin_gyr import Proxy, configuration


def console_reload(binary):
    flags = 0
    if os.name == "nt":
        # A CI runner can have redirected output and no attached console.
        # The child needs a shared console, but a separate process group so
        # only Rift receives the Ctrl+Break sent by this test.
        import ctypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        if not kernel.GetConsoleProcessList((ctypes.c_ulong * 1)(), 1):
            if not kernel.AllocConsole():
                raise ctypes.WinError(ctypes.get_last_error())
        flags = subprocess.CREATE_NEW_PROCESS_GROUP
        reload_signal = signal.CTRL_BREAK_EVENT
    else:
        reload_signal = signal.SIGHUP
    with tempfile.TemporaryDirectory() as work:
        p = Proxy(binary, Path(work), configuration())
        try:
            p.start(creationflags=flags)
            initial = p.cli("config")
            # No --watch. A changed file alone must leave the active source
            # untouched and each delivered signal must reload it exactly.
            for index in range(2):
                updated = configuration() + f"-- console reload {index}\n"
                p.path.write_bytes(updated.encode())
                assert p.cli("config")["revision"] == initial["revision"]
                p.child.send_signal(reload_signal)
                deadline = time.monotonic() + 10
                while (current := p.cli("config"))["source"] != updated:
                    assert p.child.poll() is None and time.monotonic() < deadline, p.log.read_text()
                    time.sleep(.025)
                initial = current
            assert p.cli("shutdown")["ok"]
            assert p.child.wait(timeout=10) == 0, p.log.read_text()
        finally:
            if hasattr(p, "child") and p.child.poll() is None:
                p.child.kill()
                p.child.wait()
    print("ok: repeated console reloads without --watch and graceful shutdown")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", required=True, type=Path)
    console_reload(parser.parse_args().binary.resolve())
