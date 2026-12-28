#!/usr/bin/env python3
"""Exercise the host executor's dynamic slots after make toolchain."""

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
name = "pool_reuse"

[target]
host = "native"

[memory]
stacks = { reserve = "1 KB", clients = "4 MB" }
"""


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
    with tempfile.TemporaryDirectory(prefix="pool-reuse-", dir=BUILD) as folder:
        project = Path(folder)
        (project / "gyr.toml").write_text(PROJECT)
        (project / "src").mkdir()
        shutil.copyfile(ROOT / "tests/fixtures/pool_reuse.gyr", project / "src/main.gyr")
        binary = project / ("verify.exe" if os.name == "nt" else "verify")
        options = ["--wake", "epoll"] if sys.platform == "linux" else []
        subprocess.run([compiler.resolve(), "build", "--release", "--std", args.std.resolve(),
                        "--host", "native", *options, "-o", binary, "."], cwd=project, check=True)
        result = subprocess.run([binary], cwd=project, check=True, timeout=15, stdout=subprocess.PIPE, text=True)
        # A quiescent executor can exit successfully with a blocked waiter.
        if not result.stdout.startswith("ok: "):
            raise RuntimeError(f"pool test ended before the final reuse check: {result.stdout!r}")
        print(result.stdout.strip())


if __name__ == "__main__":
    main()
