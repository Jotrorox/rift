#!/usr/bin/env python3
"""Verify the four static executables and exercise all workers on Linux."""

import argparse
from http.client import HTTPConnection
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
HOSTS = ("linux-aarch64", "linux-x86_64")


def verify(host, directory):
    sys.path.insert(0, str(ROOT / "scripts"))
    from package import check_executable

    interpreter = directory / "rift-luajit"
    if not interpreter.stat().st_mode & 0o111:
        raise ValueError(f"{interpreter} is not executable")
    check_executable(interpreter, host + "-musl", "rift-luajit")
    checker = ROOT / "scripts/link-musl.py"
    for name in ("rift", "rift-component", "rift-database"):
        binary = directory / name
        if not binary.stat().st_mode & 0o111:
            raise ValueError(f"{binary} is not executable")
        subprocess.run([sys.executable, checker, host, "--verify", binary, "--program", name], check=True)
    mixed = subprocess.run([sys.executable, checker, host, "--verify", directory / "rift-database",
                            "--program", "rift"], capture_output=True, text=True)
    if mixed.returncode != 1 or "expected rift, found rift-database" not in mixed.stderr:
        raise ValueError("the verifier accepted a database worker as the proxy")
    swapped = subprocess.run([sys.executable, checker, host, "--verify", directory / "rift-component",
                              "--program", "rift-database"], capture_output=True, text=True)
    if swapped.returncode != 1 or "expected rift-database, found rift-component" not in swapped.stderr:
        raise ValueError("the verifier accepted a component worker as the database worker")
    other, = set(HOSTS) - {host}
    wrong = subprocess.run([sys.executable, checker, other, "--verify", directory / "rift"],
                           capture_output=True, text=True)
    if wrong.returncode != 1 or f"expected {other} executable" not in wrong.stderr:
        raise ValueError("the verifier accepted a mismatched release target")
    with tempfile.TemporaryDirectory() as temp:
        partial = Path(temp) / "rift-component"
        with (directory / "rift-component").open("rb") as stream:
            partial.write_bytes(stream.read(4096))
        damaged = subprocess.run([sys.executable, checker, host, "--verify", partial],
                                 capture_output=True, text=True)
        if damaged.returncode != 1 or "truncated ELF load segment" not in damaged.stderr:
            raise ValueError("the verifier accepted a truncated worker")
        # A binary carrying PT_INTERP would need a loader in the container.
        # Turn the program-header descriptor into one without changing any
        # segment that maps the executable or links its imports.
        dynamic = Path(temp) / "rift"
        image = bytearray((directory / "rift").read_bytes())
        offset, = struct.unpack_from("<Q", image, 32)
        stride, count = struct.unpack_from("<HH", image, 54)
        descriptor = next(pos for pos in range(offset, offset + stride * count, stride)
                          if struct.unpack_from("<I", image, pos)[0] == 6)
        struct.pack_into("<I", image, descriptor, 3)
        dynamic.write_bytes(image)
        loader = subprocess.run([sys.executable, checker, host, "--verify", dynamic],
                                capture_output=True, text=True)
        if loader.returncode != 1 or "depends on a runtime loader" not in loader.stderr:
            raise ValueError("the verifier accepted an interpreter")
    print(f"ok: {host} static ELF, worker executables, thread-local storage and release target")


def smoke(binary):
    from script_gyr import check, running

    subprocess.run([binary, "--version"], check=True, timeout=10)
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        shutil.copyfile(ROOT / "components/tests/guard.wasm", root / "guard.wasm")
        plugin = root / "plugins" / "smoke"
        plugin.mkdir(parents=True)
        (plugin / "init.lua").write_text('assert(jit.version_num >= 20100)\n')
        config = root / "rift.lua"
        source = """
            return {
                listeners = {public = "127.0.0.1:0"},
                backends = {lobby = "localhost:25566"},
                routes = {public = "lobby"},
                metrics = "127.0.0.1:0",
                authentication = {allow_offline_hooks = true},
                components = {
                    guard = {path = "guard.wasm", config_json = "{}"},
                    smoke = {path = "plugins/smoke/init.lua", trusted = true},
                },
                database = {backend = "sqlite", file = "state.db"},
            }
        """
        check(binary, config, source)
        with running(binary, config) as (_, wait):
            port = int(wait(r"metrics on 127\.0\.0\.1:(\d+)")[1])
            client = HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                client.request("GET", "/metrics")
                response = client.getresponse()
                if response.status != 200 or not response.read():
                    raise ValueError("metrics endpoint did not return data")
            finally:
                client.close()
        if not (root / "state.db").stat().st_size:
            raise ValueError("database worker did not create its database")
        check(binary, config, source)
    print("ok: resolver, threaded SQLite database, Wasm component, bundled LuaJIT, metrics and restart")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", choices=HOSTS)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    directory = args.directory.resolve()
    verify(args.host, directory)
    machine = platform.machine().lower()
    arch = {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)
    if sys.platform == "linux" and args.host == f"linux-{arch}":
        smoke(directory / "rift")
    else:
        print(f"skipped live worker test on {sys.platform}/{arch}")


if __name__ == "__main__":
    main()
