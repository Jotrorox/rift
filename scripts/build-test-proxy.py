#!/usr/bin/env python3
"""Build a test-only login verifier without modifying the release source tree."""

import argparse
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compiler", required=True, type=Path)
    parser.add_argument("--std", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    if output.name not in ("rift-session-test", "rift-session-test.exe"):
        parser.error("use the dedicated rift-session-test output name")
    output.parent.mkdir(exist_ok=True, parents=True)
    (ROOT / "build").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="session-test-", dir=ROOT / "build") as directory:
        project = Path(directory)
        for folder in ("src", "process_guard", "components/protocol", "database/protocol", "data", "wit"):
            shutil.copytree(ROOT / folder, project / folder)
        for name in ("gyr.toml", "gyr.lock", "VERSION", "LICENSE", "THIRD_PARTY_NOTICES",
                     "components/src/bridge.lua", "examples/rift.lua"):
            (project / name).parent.mkdir(exist_ok=True, parents=True)
            shutil.copyfile(ROOT / name, project / name)
        (project / "src/auth/fixtures.gyr").write_text("const TEST_SESSION_SERVER: bool = true\n")
        command = [args.compiler.resolve(), "build", "--release", "--locked", "--std", args.std.resolve(),
                   "--host", "native"]
        if sys.platform.startswith("linux"):
            command.extend(["--wake", "epoll"])
        subprocess.run([*command, "-o", output, "."], cwd=project, check=True)


if __name__ == "__main__":
    main()
