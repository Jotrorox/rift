#!/usr/bin/env python3
"""Verify an archive made by package.py, then smoke-test native executables."""

import argparse
import hashlib
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import zipfile

from package import VERSION, TARGETS, check_executable, check_plugin, entries, native


def verify(archive, plugin=None):
    name = archive.name
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if (archive.parent / (name + ".sha256")).read_text() != f"{digest}  {name}\n":
        raise ValueError(f"wrong checksum for {name}")
    label = name.removesuffix(".tar.gz").removesuffix(".zip")
    target = label.removeprefix(f"rift-{VERSION}-")
    windows = target.startswith("windows")
    if target not in (*TARGETS, "source") or name != f"rift-{VERSION}-{target}" + (".zip" if windows else ".tar.gz"):
        raise ValueError("unexpected archive name or version")
    files = {f"{label}/{key}": (path, mode) for key, path, mode in entries("source", None, None)}
    if target != "source":
        for exe in ("rift", "rift-component", "rift-database", "rift-luajit"):
            files[f"{label}/{exe}" + (".exe" if windows else "")] = None, 0o755
        if plugin:
            files[f"{label}/RiftPerms-{VERSION}.jar"] = plugin, 0o644
    with tempfile.TemporaryDirectory(prefix="rift-dist-") as directory:
        root = Path(directory) / label

        def extract(key, mode, stream):
            # Extract only names from the source manifest, exactly once.
            if key not in files:
                raise ValueError(f"unexpected archive entry: {key}")
            original, expected_mode = files.pop(key)
            if mode != expected_mode:
                raise ValueError(f"incorrect file mode for {key}")
            path = Path(directory) / key
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as dest:
                shutil.copyfileobj(stream, dest)
            path.chmod(mode)
            if original and path.read_bytes() != original.read_bytes():
                raise ValueError(f"archive contents differ from the checkout for {key}")

        if windows:
            with zipfile.ZipFile(archive) as source:
                for member in source.infolist():
                    with source.open(member) as stream:
                        extract(member.filename, (member.external_attr >> 16) & 0o7777, stream)
        else:
            with tarfile.open(archive, "r:gz") as source:
                for member in source:
                    if not member.isfile():
                        raise ValueError(f"unexpected archive entry: {member.name}")
                    with source.extractfile(member) as stream:
                        extract(member.name, member.mode, stream)
        if files:
            raise ValueError(f"missing archive entries: {', '.join(sorted(files))}")
        suffix = ".exe" if windows else ""
        if target != "source":
            for program in ("rift", "rift-component", "rift-database", "rift-luajit"):
                check_executable(root / (program + suffix), target, program)
            if plugin:
                check_plugin(root / f"RiftPerms-{VERSION}.jar")
        if target.removesuffix("-musl") == native():
            def request(*args):
                return subprocess.run([root / ("rift" + suffix), *args], cwd=directory, check=True,
                                      text=True, capture_output=True, timeout=15).stdout
            if request("--version").strip() != f"rift {VERSION}" or "Copyright" not in request("--license"):
                raise ValueError("wrong embedded metadata")
            request("init")
            config = Path(directory) / "rift.lua"
            if config.read_bytes() != (root / "examples/rift.lua").read_bytes():
                raise ValueError("starter configuration differs from the release example")
            request("check")
            shutil.copyfile(root / "components/tests/guard.wasm", Path(directory) / "guard.wasm")
            plugin = Path(directory) / "plugins" / "smoke"
            plugin.mkdir(parents=True)
            (plugin / "init.lua").write_text('assert(jit.version_num >= 20100)\n')
            config.write_text("""return {
                listeners = {public = "127.0.0.1:0"},
                backends = {lobby = "127.0.0.1:25566"},
                routes = {public = "lobby"},
                database = {backend = "sqlite"},
                authentication = {allow_offline_hooks = true},
                components = {
                    guard = {path = "guard.wasm", config_json = "{}"},
                    smoke = {path = "plugins/smoke/init.lua", trusted = true},
                },
            }""")
            request("check")
            if not windows:
                # The launch path has no adjacent workers. The proxy must
                # locate all worker programs through the actual executable.
                launcher = Path(directory) / "proxy-link"
                launcher.symlink_to(root / "rift")
                subprocess.run([launcher, "check"], cwd=directory, check=True,
                               capture_output=True, timeout=15)
    print(f"Verified {name}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", type=Path, nargs="+")
    parser.add_argument("--plugin", type=Path, help="jar that every binary archive must contain")
    args = parser.parse_args()
    for item in args.archives:
        verify(item, args.plugin)
