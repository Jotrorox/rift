#!/usr/bin/env python3
"""Check all CI artifact manifests and assemble a single release directory."""

import argparse
import hashlib
from pathlib import Path
import re
import shutil
import tarfile
import tempfile
import zipfile

if __package__:
    from .package import TARGETS, VERSION
else:
    from package import TARGETS, VERSION


def checksums(directory):
    expected = {}
    for target in (*TARGETS, "source"):
        name = f"rift-{VERSION}-{target}" + (".zip" if target.startswith("windows") else ".tar.gz")
        expected[name + ".sha256"] = {name}
    expected["java.sha256"] = {
        f"RiftPerms-{VERSION}.jar", f"rift-client-{VERSION}-all.jar", f"rift-maven-{VERSION}.zip"
    }
    manifests = {path.name for path in directory.glob("*.sha256")}
    if manifests != expected.keys():
        raise ValueError(f"Unexpected or missing checksums: {manifests ^ expected.keys()}")
    result = {}
    for manifest, files in expected.items():
        for line in (directory / manifest).read_text(encoding="ascii").splitlines():
            checksum, _, name = line.partition("  ")
            if name not in files or not re.fullmatch("[0-9a-f]{64}", checksum):
                raise ValueError(f"Invalid entry in {manifest}")
            files.remove(name)
            with (directory / name).open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != checksum:
                    raise ValueError(f"Checksum mismatch for {name}")
            result[name] = checksum
        if files:
            raise ValueError(f"Incomplete manifest {manifest}")
    return result


def assemble(directory):
    result = checksums(directory)
    with tempfile.TemporaryDirectory(dir=directory) as work:
        staging = Path(work)
        # Extract the exact proxy tested by CI for standalone downloads. The
        # archives are still required for installations that use either worker.
        for target in TARGETS:
            label = f"rift-{VERSION}-{target}"
            windows = target.startswith("windows")
            path = staging / (label + (".exe" if windows else ""))
            with path.open("xb") as output:
                if windows:
                    with zipfile.ZipFile(directory / (label + ".zip")) as package, \
                            package.open(label + "/rift.exe") as binary:
                        shutil.copyfileobj(binary, output)
                else:
                    with tarfile.open(directory / (label + ".tar.gz"), "r:gz") as package:
                        member = package.getmember(label + "/rift")
                        if not member.isfile():
                            raise ValueError(f"Missing regular file in {label}")
                        with package.extractfile(member) as binary:
                            shutil.copyfileobj(binary, output)
            if path.stat().st_size == 0:
                raise ValueError(f"Empty proxy in {label}")
            path.chmod(0o755)
            with path.open("rb") as stream:
                result[path.name] = hashlib.file_digest(stream, "sha256").hexdigest()
        manifest = staging / "SHA256SUMS"
        manifest.write_text("".join(f"{result[name]}  {name}\n" for name in sorted(result)),
                            encoding="ascii", newline="\n")
        for file in staging.iterdir():
            if file != manifest:
                file.replace(directory / file.name)
        manifest.replace(directory / manifest.name)
    print(f"Verified and prepared {len(result)} assets for {VERSION}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    assemble(parser.parse_args().directory)
