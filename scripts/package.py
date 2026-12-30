#!/usr/bin/env python3
"""Build a deterministic, self-contained Rift source or binary distribution."""

import argparse
import gzip
import hashlib
import io
import mmap
from pathlib import Path
import platform
import re
import struct
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile


ROOT = Path(__file__).resolve().parents[1]
VERSION = (ROOT / "VERSION").read_text().strip()
TARGETS = ("linux-x86_64", "linux-aarch64", "linux-x86_64-musl", "linux-aarch64-musl",
           "macos-aarch64", "windows-x86_64")
# The source is small enough to ship with the binaries. The archive can be
# rebuilt and all relative links to the operator guides and examples work.
FILES = (
    "README.md", "LICENSE", "THIRD_PARTY_NOTICES", "CHANGELOG.md", "SECURITY.md", "VERSION",
    "gyr.toml", "gyr.lock", "gyr.version", "Makefile",
    "scripts/bootstrap-gyr", "scripts/prepare-std", "scripts/gyr-tls-ip.patch",
    "scripts/java-maven.py", "scripts/build-musl", "scripts/link-musl.py",
    "scripts/build-luajit.py", "scripts/luajit-COPYRIGHT",
    "scripts/musl-COPYRIGHT", "scripts/musl-ZIG-LICENSE",
    "scripts/gyr-compiler.patch", "scripts/gyr-io-capacity.patch", "scripts/gyr-sighup.patch", "scripts/gyr-raft-members.patch",
    "scripts/gyr-raft-windows.patch", "scripts/gyr-quic-poll.patch", "scripts/gyr-wasi-host.patch", "scripts/gyr-wasm-memory.patch",
    "scripts/check-docs.py", "scripts/package.py", "scripts/test.py", "scripts/build-test-proxy.py", "scripts/verify-package.py",
    "scripts/nightly.py", "scripts/release.py",
    "site/README.md", "site/package.json", "site/package-lock.json",
    "process_guard/gyr.toml",
    "database/gyr.toml", "database/gyr.lock", "database/protocol/gyr.toml",
    "components/gyr.toml", "components/gyr.lock", "components/protocol/gyr.toml",
    "components/tests/guard.wat", "components/tests/guard.wasm",
    "components/tests/host.wat", "components/tests/host.wasm",
    "components/tests/jobs.wat", "components/tests/jobs.wasm", "components/tests/http.wit", "wit/rift-plugin.wit",
    "java/gradlew", "java/gradlew.bat", "java/gradle/wrapper/gradle-wrapper.jar",
    "java/gradle/wrapper/gradle-wrapper.properties", "java/settings.gradle.kts", "java/build.gradle.kts",
    "adapters/pumpkin/Cargo.toml", "adapters/pumpkin/Cargo.lock",
    "sdk/c/rift.h", "sdk/c/rift_plugin_defaults.c", "sdk/c/build.sh",
    "sdk/go/go.mod", "sdk/go/go.sum", "sdk/go/regenerate.sh", "sdk/go/Makefile",
    "sdk/backend/Cargo.toml", "sdk/backend/Cargo.lock",
    "sdk/rust/Cargo.toml", "sdk/rust/Cargo.lock",
    "examples/plugins/go/go.mod", "examples/plugins/go/go.sum",
    "examples/plugins/rust/Cargo.toml", "examples/plugins/rust/Cargo.lock",
    "examples/compose.yaml", "examples/cluster/rift-cluster.service", "examples/cluster/rift-witness.service",
    "examples/Dockerfile", "examples/Dockerfile.dockerignore", "examples/rift.service", "examples/rift-node.service",
    "examples/rift.lua", "examples/admin.lua",
    "examples/online.lua", "examples/network.lua", "examples/permissions.lua", "examples/services.lua",
    "examples/managed.lua", "examples/messaging.lua", "examples/cluster/alpha.lua",
    "examples/cluster/bravo.lua", "examples/cluster/charlie.lua", "examples/cluster/lua/local_cluster.lua",
    "examples/cluster/lua/game_hosts.lua",
    "tests/dashboard/package.json", "tests/dashboard/package-lock.json", "tests/dashboard/check.cjs",
    "tests/minecraft_data.json", "tests/fixtures/protocols.xz", "tests/fixtures/luckperms-export.json",
    "tests/servers.json", "tests/requirements-quic.txt", "tests/fixtures/permissions/README.md",
    "tests/fixtures/README.md", "tests/fixtures/translate_registries.xz",
    "scripts/fetch_velocity.py", "tests/velocity.json", "tests/online_plugins.json",
    "tests/real_client_tools.json", "tests/REAL_CLIENT.md", "tests/fixtures/real-client/GameplayProbe.java",
    "tests/fixtures/online-plugin/plugin.yml", "tests/fixtures/online-plugin/RiftOnlineProbe.java",
)
PATTERNS = (
    "site/*.mjs", "site/assets/*",
    "components/src/*.lua", "components/support/*.gyr",
    "docs/*.md", "src/**/*.gyr", "components/src/*.gyr", "components/protocol/src/*.gyr",
    "process_guard/src/**/*.gyr",
    "database/src/**/*.gyr", "database/protocol/src/**/*.gyr",
    "java/*/build.gradle.kts", "java/*/src/**/*.java", "java/*/src/*/resources/*.yml",
    "java/*.md", "adapters/pumpkin/*.md", "adapters/pumpkin/src/**/*.rs", "adapters/pumpkin/examples/*.rs",
    "sdk/backend/*/*.toml", "sdk/backend/*/src/**/*.rs", "sdk/backend/*/tests/**/*.rs",
    "sdk/backend/*/examples/*.rs", "sdk/backend/ffi/include/*.h", "sdk/backend/ffi/tests/c/*.c",
    "sdk/*/*.md", "sdk/*/Makefile", "sdk/go/**/*.go", "sdk/go/**/*.s", "sdk/rust/src/**/*.rs", "sdk/rust/tests/*.rs",
    "examples/plugins/*/Makefile", "examples/plugins/**/*.lua", "examples/plugins/**/*.md",
    "examples/plugins/c/*.c", "examples/plugins/go/**/*.go", "examples/plugins/rust/src/**/*.rs",
    "src/web/*.js", "src/web/*.html", "src/web/*.css", "src/web/*.svg",
    "data/translation/*.nbt", "data/translation/*.bin", "data/translation/*.md", "tests/*.py", "tests/*.gyr",
    "tests/fixtures/permissions/*.json", "tests/fixtures/guests/*.c", "tests/fixtures/*.gyr",
    "tests/fixtures/paper/*.java", "tests/fixtures/paper/plugin.yml", "wit/deps/**/*.wit",
)


EXECUTABLES = {"scripts/bootstrap-gyr", "scripts/prepare-std", "scripts/build-musl", "java/gradlew",
               "sdk/c/build.sh", "sdk/go/regenerate.sh"}


def native():
    arch = platform.machine().lower()
    cpu = {"arm64": "aarch64", "amd64": "x86_64"}.get(arch, arch)
    system = {"Darwin": "macos", "Linux": "linux", "Windows": "windows"}.get(platform.system())
    return f"{system}-{cpu}"


def executable_target(path):
    with path.open("rb") as f:
        header = f.read(64)
        if header.startswith(b"\x7fELF\x02\x01"):
            machine = struct.unpack_from("<H", header, 18)[0]
            return {62: "linux-x86_64", 183: "linux-aarch64"}.get(machine)
        if header.startswith(b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01"):
            return "macos-aarch64"
        if header.startswith(b"MZ") and len(header) == 64:
            f.seek(struct.unpack_from("<I", header, 60)[0])
            if f.read(6) == b"PE\0\0\x64\x86":
                return "windows-x86_64"
    return None


def check_executable(path, target, program):
    host = target.removesuffix("-musl")
    if not path or executable_target(path) != host:
        raise ValueError(f"{program} must be a {target} executable")
    # The pinned release compiler keeps only the selected branch of
    # auth.configure. Check the image even for renamed or cross-built files.
    with path.open("rb") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as image:
        if image.find(b"A local test server will verify logins") >= 0:
            raise ValueError("the session-test build cannot be distributed")
        if program == "rift" and image.find(b"RIFT_TEST_SESSION_URL requires the session-test build") < 0:
            raise ValueError("missing production session verifier in rift")
    if target.endswith("-musl") and program == "rift-luajit":
        # The interpreter is built by its own toolchain. Require an ELF
        # executable without an interpreter or a dynamic section.
        data = path.read_bytes()
        offset = struct.unpack_from("<Q", data, 32)[0]
        stride, count = struct.unpack_from("<HH", data, 54)
        if stride != 56 or not count or any(
                struct.unpack_from("<I", data, offset + i * stride)[0] in (2, 3) for i in range(count)):
            raise ValueError("rift-luajit is not statically linked")
    elif target.endswith("-musl"):
        # Inspect the program headers, Gyr image, linked imports and TLS
        # before packing and again after extracting the final archive.
        subprocess.run([sys.executable, ROOT / "scripts/link-musl.py", host,
                        "--verify", path, "--program", program], check=True)


def check_plugin(path):
    """The Paper plugin that permissions = true installs must match this release."""
    with zipfile.ZipFile(path) as jar:
        manifest = jar.read("plugin.yml").decode()
        if "io/github/jotrorox/rift/permissions/paper/RiftPermsPlugin.class" not in jar.namelist():
            raise ValueError(f"{path} is not the shaded RiftPerms jar")
    if not re.search(rf"^version: '?{re.escape(VERSION)}'?$", manifest, re.MULTILINE):
        raise ValueError(f"{path} belongs to another version")


def locked_inputs(paths):
    """Keep the source archive rebuildable with all shipped lock files."""
    for root in (ROOT, ROOT / "components", ROOT / "database"):
        with (root / "gyr.lock").open("rb") as stream:
            lock = tomllib.load(stream)
        if lock.get("version") != 1:
            raise ValueError(f"unrecognized Gyr lock format in {root}")
        for item in lock.get("read", []):
            path = (root / item["path"]).resolve()
            if path not in paths:
                raise ValueError(f"compile-time input missing from package: {path}")
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            if path.stat().st_size != item["size"] or digest != item["sha256"]:
                raise ValueError(f"compile-time input changed since the last Gyr build: {path}")


def entries(target, binary, component, database=None, luajit=None, plugin=None):
    if target != "source":
        suffix = ".exe" if target.startswith("windows") else ""
        for name, path in (("rift", binary), ("rift-component", component), ("rift-database", database),
                           ("rift-luajit", luajit)):
            check_executable(path, target, name)
            yield name + suffix, path, 0o755
        if plugin:
            check_plugin(plugin)
            yield f"RiftPerms-{VERSION}.jar", plugin, 0o644
    paths = {ROOT / file for file in FILES}
    for pattern in PATTERNS:
        paths.update(ROOT.glob(pattern))
    locked_inputs(paths)
    for path in sorted(paths):
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(ROOT):
            raise ValueError(f"invalid distribution input {path}")
        key = path.relative_to(ROOT).as_posix()
        yield key, path, 0o755 if key in EXECUTABLES else 0o644


def pack(stream, label, entries, windows):
    if windows:
        with zipfile.ZipFile(stream, "w") as archive:
            for name, path, mode in entries:
                member = zipfile.ZipInfo(f"{label}/{name}", date_time=(1980, 1, 1, 0, 0, 0))
                member.create_system = 3
                member.external_attr = (0o100000 | mode) << 16
                archive.writestr(member, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
    else:
        with gzip.GzipFile(filename="", mode="wb", fileobj=stream, mtime=0) as compressed, \
                tarfile.open(fileobj=compressed, mode="w|", format=tarfile.PAX_FORMAT) as archive:
            for name, path, mode in entries:
                member = tarfile.TarInfo(f"{label}/{name}")
                data = path.read_bytes()
                member.size = len(data)
                member.mode = mode
                member.mtime = 0
                archive.addfile(member, io.BytesIO(data))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--component", type=Path)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--luajit", type=Path)
    parser.add_argument("--plugin", type=Path, help="shaded RiftPerms jar, required for a release archive")
    parser.add_argument("--host", choices=("native", "source", *TARGETS), default="native")
    parser.add_argument("--dist", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    target = native() if args.host == "native" else args.host
    if target not in (*TARGETS, "source"):
        parser.error(f"unsupported target {target}")
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?", VERSION):
        parser.error("invalid VERSION")
    windows = target.startswith("windows")
    label = f"rift-{VERSION}-{target}"
    name = label + (".zip" if windows else ".tar.gz")
    args.dist.mkdir(parents=True, exist_ok=True)
    artifact = args.dist / name
    with tempfile.TemporaryDirectory(dir=args.dist) as folder:
        tmp = Path(folder) / name
        with tmp.open("wb") as stream:
            pack(stream, label, entries(target, args.binary, args.component, args.database, args.luajit, args.plugin), windows)
        with tmp.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        manifest = tmp.with_name(name + ".sha256")
        manifest.write_text(f"{digest}  {name}\n", encoding="ascii", newline="\n")
        tmp.replace(artifact)
        manifest.replace(args.dist / manifest.name)
    print(artifact)


if __name__ == "__main__":
    main()
