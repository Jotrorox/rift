#!/usr/bin/env python3
"""Run small programs built with --release after make toolchain.

They cover what `gyr test` cannot: the executor's dynamic slots and copies
into growing arrays, which only a release build does in vector registers.
"""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "build"
PROJECT = """[project]
name = "verify"

[target]
host = "native"
"""
POOLS = """
[memory]
stacks = { reserve = "1 KB", clients = "4 MB" }
"""
# Each program's settings, and the functions its build must report a
# vectorized loop in. The compiler inlines the library's copies into them.
PROGRAMS = {
    "pool_reuse": (POOLS, []),
    "bulk_copy": ("", ["add", "add32", "add64", "zero", "std.mem.try_reserve<u8>"]),
}


def verify(name, settings, functions, compiler, std):
    with tempfile.TemporaryDirectory(prefix=f"{name}-", dir=BUILD) as folder:
        project = Path(folder)
        (project / "gyr.toml").write_text(PROJECT + settings)
        (project / "src").mkdir()
        shutil.copyfile(ROOT / f"tests/fixtures/{name}.gyr", project / "src/main.gyr")
        binary = project / ("verify.exe" if os.name == "nt" else "verify")
        options = ["--wake", "epoll"] if sys.platform == "linux" else []
        build = subprocess.run([compiler.resolve(), "build", "--release", "-v", "--std", std.resolve(),
                                "--host", "native", *options, "-o", binary, "."],
                               cwd=project, stderr=subprocess.PIPE, text=True)
        if build.returncode:
            raise RuntimeError(f"{name} does not build:\n{build.stderr}")
        for function in functions:
            if not any(line.startswith(f"vectorize: {function}: ") and " in lanes of " in line
                       for line in build.stderr.splitlines()):
                raise RuntimeError(f"{name}: the compiler vectorized no loop in {function}")
        result = subprocess.run([binary], cwd=project, check=True, timeout=15, stdout=subprocess.PIPE, text=True)
        # A quiescent executor can exit successfully with a blocked waiter.
        if not result.stdout.startswith("ok: "):
            raise RuntimeError(f"{name} ended before its final check: {result.stdout!r}")
        print(result.stdout.strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gyr", default=os.environ.get("GYR"), help="path to the Gyr compiler")
    parser.add_argument("--std", type=Path, default=BUILD / ".rift-std/std")
    args = parser.parse_args()
    compiler = args.gyr or ROOT / subprocess.check_output(
        [ROOT / "scripts/bootstrap-gyr", "--path"], cwd=ROOT, text=True
    ).strip()
    compiler = Path(shutil.which(compiler) or compiler)
    if not compiler.is_file() or not args.std.is_dir():
        parser.error("run make toolchain first, or pass --gyr and --std")
    BUILD.mkdir(exist_ok=True)
    for name, (settings, functions) in PROGRAMS.items():
        verify(name, settings, functions, compiler, args.std)


if __name__ == "__main__":
    main()
