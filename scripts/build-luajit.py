#!/usr/bin/env python3
"""Build a pinned standalone interpreter for trusted LuaJIT plugins."""

import argparse
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile

from package import TARGETS, check_executable, native

REVISION = "b82d612fe6d4d9901e63cb9fb9d7ddd201b03180"
DIGEST = "f3d3ac2702e8fac5e7db30d8ac8092e5180113f769d6f5ae0ac88d1f79c2ae9e"


def source(cache: Path, work: Path) -> Path:
    archive = Path(os.environ.get("RIFT_LUAJIT_ARCHIVE", cache / f"LuaJIT-{REVISION}.tar.gz"))
    if not archive.is_file():
        if "RIFT_LUAJIT_ARCHIVE" in os.environ:
            raise FileNotFoundError(archive)
        download = work / "download.tar.gz"
        subprocess.run(["curl", "-fsSL", "--retry", "3", "--proto", "=https",
                        f"https://codeload.github.com/LuaJIT/LuaJIT/tar.gz/{REVISION}",
                        "-o", download], check=True)
    else:
        download = archive
    if hashlib.sha256(download.read_bytes()).hexdigest() != DIGEST:
        raise ValueError(f"{download} does not match the pinned LuaJIT source checksum")
    if download != archive:
        download.replace(archive)
    subprocess.run(["tar", "-xzf", archive.resolve(), "-C", work], check=True)
    return work / f"LuaJIT-{REVISION}" / "src"


def compile_runtime(directory: Path, target: str, zig: str) -> Path:
    # Minilua and buildvm execute on the build host, including cross builds.
    command = ["make", "-j4", "BUILDMODE=static", "HOST_CC=cc"]
    env = os.environ.copy()
    env.pop("MAKEFLAGS", None)
    main = directory / "luajit.c"
    header = "int main(int argc, char **argv)\n{"
    text = main.read_text()
    if text.count(header) != 1:
        raise ValueError("unexpected LuaJIT entry point")
    if target.startswith("linux"):
        # Apply the same process-dump policy as the proxy before reading
        # private IPC data, including on an interpreter restart.
        main.write_text(text.replace(header, "#include <sys/prctl.h>\n" + header +
                                    '\n  if (prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0)'
                                    '\n    fputs("rift-luajit: warning: cannot disable process dumps\\n", stderr);'))
    if target.startswith("windows"):
        # Rift speaks binary IPC on stdin and stdout. Disable the CRT's
        # default CR/LF conversion and control-Z EOF handling before boot.
        main.write_text(text.replace(header, "#include <io.h>\n#include <fcntl.h>\n" + header +
                                    "\n  _setmode(0, _O_BINARY);\n  _setmode(1, _O_BINARY);"))
        command.append("TARGET_SYS=Windows")
        if shutil.which("x86_64-w64-mingw32-gcc"):
            command.extend(["CC=gcc", "CROSS=x86_64-w64-mingw32-"])
        else:
            command.extend([f"CC={zig} cc -target x86_64-windows-gnu",
                            f"TARGET_AR={zig} ar rcs", "TARGET_STRIP=:"])
    elif target.startswith("linux") and target != native():
        cpu = target.split("-")[1]
        abi = "musl" if target.endswith("-musl") else "gnu"
        command.extend(["TARGET_SYS=Linux", f"CC={zig} cc -target {cpu}-linux-{abi}",
                        f"TARGET_AR={zig} ar rcs", "TARGET_STRIP=:"])
        # Zig's C cross compiler provides no system unwind library.
        command.append("XCFLAGS=-DLUAJIT_NO_UNWIND")
        if abi == "musl":
            command.append("TARGET_LDFLAGS=-static")
    elif target != native():
        raise ValueError(f"build {target} on a matching native host")
    if platform.system() == "Darwin":
        env.setdefault("MACOSX_DEPLOYMENT_TARGET", "11.0")
    subprocess.run(command, cwd=directory, env=env, check=True)
    return directory / ("luajit.exe" if target.startswith("windows") else "luajit")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", choices=("native", *TARGETS), required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--zig", default="zig")
    args = parser.parse_args()
    target = native() if args.host == "native" else args.host
    cache = Path("build/luajit")
    cache.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16]
    executable = cache / f"{target}-{key}"
    if not executable.is_file():
        with tempfile.TemporaryDirectory(dir=cache) as temp:
            path = compile_runtime(source(cache, Path(temp)), target, args.zig)
            check_executable(path, target, "rift-luajit")
            path.replace(executable)
    check_executable(executable, target, "rift-luajit")
    args.output.parent.mkdir(exist_ok=True, parents=True)
    # Replace atomically so a rebuild cannot truncate a running interpreter.
    with tempfile.TemporaryDirectory(dir=args.output.parent) as temp:
        path = Path(temp) / args.output.name
        shutil.copyfile(executable, path)
        path.chmod(0o755)
        path.replace(args.output)


if __name__ == "__main__":
    main()
