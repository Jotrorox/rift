#!/usr/bin/env python3
"""Package a tested Java release or rebuild the Pages repository from release assets."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
GROUP = "io.github.jotrorox.rift"
PREFIX = Path(*GROUP.split("."))
MODULES = ("rift-api", "rift-client", "rift-paper", "rift-test")
VERSION = r"[0-9]+(?:[.][0-9]+)+(?:[-+][A-Za-z0-9.+-]+)?"
ARCHIVE = re.compile(rf"rift-maven-({VERSION})[.]zip")
HASHES = ("md5", "sha1", "sha256", "sha512")


def digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            checksum.update(chunk)
    return checksum.hexdigest()


def version_key(version):
    """Sort numeric components numerically, with a final release after its qualifiers."""
    number, _, qualifier = version.partition("-")
    parts = re.findall(r"[0-9]+|[^0-9]+", qualifier.lower())
    return (tuple(int(s) for s in number.split("+")[0].split(".")), not qualifier,
            tuple((1, int(s)) if s.isdigit() else (0, s) for s in parts), version)


def metadata(directory, versions, *, updated=None):
    versions = sorted(versions, key=version_key)
    releases = [v for v in versions if not v.endswith("-SNAPSHOT")]
    root = ET.Element("metadata")
    ET.SubElement(root, "groupId").text = GROUP
    ET.SubElement(root, "artifactId").text = directory.name
    info = ET.SubElement(root, "versioning")
    ET.SubElement(info, "latest").text = versions[-1]
    ET.SubElement(info, "release").text = (releases or versions)[-1]
    rows = ET.SubElement(info, "versions")
    for version in versions:
        ET.SubElement(rows, "version").text = version
    # Only the published, mutable index has a publication time.
    if updated is not None:
        ET.SubElement(info, "lastUpdated").text = updated.strftime("%Y%m%d%H%M%S")
    ET.indent(root)
    data = ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"
    path = directory / "maven-metadata.xml"
    path.write_bytes(data)
    for algorithm in HASHES:
        checksum = hashlib.new(algorithm, data, usedforsecurity=False).hexdigest()
        path.with_suffix(f".xml.{algorithm}").write_text(checksum, encoding="ascii")


def add_file(archive, file, name):
    """Keep local timestamps and permissions out of the release checksum."""
    entry = ZipInfo(name.as_posix())
    entry.create_system = 3
    entry.external_attr = (stat.S_IFREG | 0o644) << 16
    entry.compress_type = ZIP_DEFLATED
    with file.open("rb") as source, archive.open(entry, "w") as target:
        shutil.copyfileobj(source, target)


def package(output):
    version = (ROOT / "VERSION").read_text().strip()
    if not re.fullmatch(VERSION, version):
        raise ValueError("Invalid Maven version in VERSION")
    configured = os.environ.get("RIFT_JAVA_BUILD_DIR")
    build = Path(configured) if configured else ROOT / "java/build"
    repository = build / "maven"
    output.mkdir(parents=True, exist_ok=True)
    assets = []
    for module, name, publication in (
        ("paper", f"RiftPerms-{version}.jar", f"rift-paper-{version}.jar"),
        ("client", f"rift-client-{version}-all.jar", f"rift-client-{version}-all.jar"),
    ):
        libs = (build / module if configured else ROOT / "java" / module / "build") / "libs"
        source = libs / name
        published = repository / PREFIX / f"rift-{module}" / version / publication
        if digest(source) != digest(published):
            raise ValueError(f"{name} differs from its Maven publication")
        with ZipFile(source) as jar:
            if jar.testzip() is not None:
                raise ValueError(f"{name} is corrupt")
        target = output / name
        shutil.copyfile(source, target)
        assets.append(target)

    archive = output / f"rift-maven-{version}.zip"
    with ZipFile(archive, "w") as result:
        for module in MODULES:
            artifact = repository / PREFIX / module
            directory = artifact / version
            for suffix in (".pom", ".jar", "-sources.jar", "-javadoc.jar"):
                file = directory / f"{module}-{version}{suffix}"
                if not file.is_file() or file.stat().st_size == 0:
                    raise ValueError(f"Missing publication file {file}")
                checksum = file.with_suffix(file.suffix + ".sha256")
                if digest(file) != checksum.read_text().strip():
                    raise ValueError(f"Bad Gradle checksum for {file}")
            # Only the current release belongs in its archive, even on a reused build tree.
            for path in sorted(directory.iterdir()):
                add_file(result, path, path.relative_to(repository))
            with TemporaryDirectory() as temporary:
                index = Path(temporary) / module
                index.mkdir()
                metadata(index, [version])
                for path in sorted(index.iterdir()):
                    add_file(result, path, PREFIX / module / path.name)
    assets.append(archive)
    checksums = "".join(f"{digest(path)}  {path.name}\n" for path in assets)
    (output / "java.sha256").write_text(checksums, encoding="ascii")
    print(checksums, end="")


def downloads(directory):
    """Read published releases from the workflow's repository, including older pages."""
    repo = os.environ.get("GH_REPO") or os.environ["GITHUB_REPOSITORY"]
    query = ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100"]
    for page in json.loads(subprocess.check_output(query)):
        for release in page:
            # Nightlies share a development version, so their jars belong only
            # to that build. Publishing one here would replace a tagged version.
            if release["draft"] or release.get("tag_name", "").startswith("nightly-"):
                continue
            for asset in release["assets"]:
                name = asset["name"]
                if not ARCHIVE.fullmatch(name):
                    continue
                path = directory / name
                print(f"Downloading {name}", flush=True)
                with path.open("xb") as target:
                    subprocess.run(["gh", "api", f"repos/{repo}/releases/assets/{int(asset['id'])}",
                                    "--header", "Accept: application/octet-stream"], stdout=target, check=True)
                if asset.get("digest") and asset["digest"] != f"sha256:{digest(path)}":
                    raise ValueError(f"GitHub asset digest mismatch for {name}")
                yield path


def unpack(archive, destination):
    """Copy Maven version files only. Rebuild indexes after merging all versions."""
    match = ARCHIVE.fullmatch(archive.name)
    if not match:
        raise ValueError(f"Unexpected Maven archive {archive.name}")
    version = match[1]
    modules = set()
    with ZipFile(archive) as source:
        for entry in source.infolist():
            if entry.is_dir():
                continue
            path = PurePosixPath(entry.filename)
            if path.parts[:len(PREFIX.parts)] != PREFIX.parts or stat.S_ISLNK(entry.external_attr >> 16):
                raise ValueError(f"Unexpected Maven path {path} in {archive.name}")
            tail = path.parts[len(PREFIX.parts):]
            if len(tail) == 2 and tail[1].startswith("maven-metadata.xml"):
                continue
            if len(tail) != 3 or tail[1] != version or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", tail[0]):
                raise ValueError(f"Unexpected Maven path {path} in {archive.name}")
            module, _, name = tail
            if not name.startswith(f"{module}-{version}") or not re.fullmatch(r"[a-zA-Z0-9_+.-]+", name):
                raise ValueError(f"Unexpected Maven file {path} in {archive.name}")
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.open(entry) as data, target.open("xb") as output:
                shutil.copyfileobj(data, output)
            modules.add(module)
    if not modules:
        raise ValueError(f"No Maven modules in {archive.name}")
    for module in modules:
        directory = destination / PREFIX / module / version
        for suffix in (".pom", ".jar"):
            if not (directory / f"{module}-{version}{suffix}").is_file():
                raise ValueError(f"Incomplete publication {module} {version}")
    return modules, version


def pages(output, archives):
    output.parent.mkdir(parents=True, exist_ok=True)
    versions = {}
    with TemporaryDirectory(dir=output.parent) as temp:
        staging = Path(temp) / "repository"
        staging.mkdir()
        sources = sorted(archives.glob("rift-maven-*.zip")) if archives else downloads(Path(temp))
        for archive in sources:
            modules, version = unpack(archive, staging)
            for module in modules:
                versions.setdefault(module, set()).add(version)
        if archives and not versions:
            raise ValueError(f"No Maven archives found in {archives}")
        published = datetime.now(timezone.utc)
        for module, available in sorted(versions.items()):
            metadata(staging / PREFIX / module, available, updated=published)
            print(f"{GROUP}:{module} has {len(available)} versions")
        # The Pages build owns an empty directory inside a fresh site.
        if output.exists():
            output.rmdir()
        staging.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    release = commands.add_parser("package", help="collect jars and Gradle publications for a GitHub release")
    release.add_argument("output", type=Path)
    site = commands.add_parser("pages", help="merge all published Maven release archives into a fresh directory")
    site.add_argument("output", type=Path)
    site.add_argument("--archives", type=Path, help="directory of release zip files for an offline build")
    args = parser.parse_args()
    if args.action == "package":
        package(args.output)
    else:
        pages(args.output, args.archives)


if __name__ == "__main__":
    main()
