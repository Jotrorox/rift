#!/usr/bin/env python3
"""Optional full-size replication and admission test. Run after make toolchain.

Build a temporary Gyr executable with direct access to module-private state.
The production module has no test exports. This exercises the Raft mailboxes,
snapshots, command batches, admissions, queue, claims and directory offline.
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gyr", default=os.environ.get("GYR"), help="path to the Gyr compiler")
    parser.add_argument("--std", type=Path, default=BUILD / ".rift-std/std")
    focus = parser.add_mutually_exclusive_group()
    focus.add_argument("--replication-only", action="store_true", help="skip the full player population")
    focus.add_argument("--directory-only", action="store_true", help="only fill, restore and evict player history")
    args = parser.parse_args()
    compiler = args.gyr or subprocess.check_output(
        [ROOT / "scripts/bootstrap-gyr", "--path"], cwd=ROOT, text=True
    ).strip()
    compiler = shutil.which(compiler) or compiler
    if not Path(compiler).is_file() or not args.std.is_dir():
        parser.error("run make toolchain first, or pass --gyr and --std")
    BUILD.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="admission-", dir=BUILD) as folder:
        project = Path(folder)
        for directory in ("src", "process_guard", "components/protocol", "database/protocol", "data"):
            shutil.copytree(ROOT / directory, project / directory,
                            ignore=shutil.ignore_patterns("tests", ".gyr", "build", "__pycache__"))
        for name in ("gyr.toml", "LICENSE", "THIRD_PARTY_NOTICES", "VERSION", "examples/rift.lua",
                     "components/src/bridge.lua", "wit/rift-plugin.wit"):
            (project / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, project / name)
        checks = []
        if not args.replication_only:
            shutil.copyfile(ROOT / "tests/fixtures/history_capacity.gyr", project / "src/history/history_capacity.gyr")
            checks.append("history.verify_directory()")
        if not args.directory_only:
            shutil.copyfile(ROOT / "tests/fixtures/replication_capacity.gyr", project / "src/cluster/replication_capacity.gyr")
            checks.append("cluster.verify_replication()")
        if not args.directory_only and not args.replication_only:
            shutil.copyfile(ROOT / "tests/fixtures/admission_capacity.gyr", project / "src/cluster/capacity.gyr")
            checks.append("cluster.verify_capacity()")
        (project / "src/main.gyr").write_text(
            "use cli\nuse gateway\nuse history\nuse cluster\nfn main() {\n    " + "\n    ".join(checks) + "\n}\n"
        )
        binary = project / ("verify.exe" if os.name == "nt" else "verify")
        options = ["--wake", "epoll"] if sys.platform == "linux" else []
        subprocess.run([Path(compiler).resolve(), "build", "--release", "--std", args.std.resolve(),
                        "--host", "native", *options, "-o", binary, "."], cwd=project, check=True)
        subprocess.run([binary], cwd=project, check=True)


if __name__ == "__main__":
    main()
