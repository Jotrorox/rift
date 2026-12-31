#!/usr/bin/env python3
"""Rebuild the offline protocol fixture from pinned upstream inputs."""

import argparse
import hashlib
import json
import lzma
from pathlib import Path
import subprocess
import tempfile
import urllib.request

import minecraft
import protodef
import schema_patches

RELEASES = [schema_patches.BASE, *schema_patches.ORDER]
OUTPUT = Path(__file__).resolve().parent / "fixtures/protocols.xz"


def fetch_schema(version, pin, cache):
    revision = pin.get("commit", protodef.PINS["commit"])
    folder = pin["path"]
    path = cache / f"{revision}-{folder}-protocol.json"
    if path.exists():
        raw = path.read_bytes()
    else:
        url = f"https://raw.githubusercontent.com/PrismarineJS/minecraft-data/{revision}/data/pc/{folder}/protocol.json"
        with urllib.request.urlopen(url, timeout=60) as response:
            raw = response.read()
    if hashlib.sha256(raw).hexdigest() != pin["sha256"]:
        raise ValueError(f"minecraft-data checksum mismatch for {version}")
    if not path.exists():
        cache.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    return raw.decode("utf-8")


def select_reports(directory):
    registries = json.loads((directory / "registries.json").read_bytes())
    packets = json.loads((directory / "packets.json").read_bytes())
    return {
        "registries": {key: registries[key] for _, key, _ in schema_patches.MAPPERS},
        "packets": {phase: packets[phase] for phase in ("configuration", "play")},
    }


def generate_reports(version):
    release = "vanilla-" + version
    jar = minecraft.download(release).resolve()
    java = minecraft.java_binary(minecraft.SERVERS[release]["java"])
    with tempfile.TemporaryDirectory() as work:
        subprocess.run(
            [java, "-XX:ActiveProcessorCount=2", "-Xmx768M", "-DbundlerMainClass=net.minecraft.data.Main",
             "-jar", jar, "--reports", "--output", "out"],
            cwd=work, stdin=subprocess.DEVNULL, check=True, timeout=600)
        return select_reports(Path(work) / "out/reports")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schemas", type=Path, default=minecraft.CACHE / "minecraft-data",
                        help="local cache for pinned minecraft-data files")
    parser.add_argument("--reports", type=Path, nargs=len(RELEASES), metavar=tuple(RELEASES),
                        help="existing report directories to use in place of running Java")
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args()
    schemas = {v: fetch_schema(v, pin, args.schemas) for v, pin in protodef.PINS["protocols"].items()}
    if args.reports:
        reports = {v: select_reports(d) for v, d in zip(RELEASES, args.reports, strict=True)}
    else:
        reports = {v: generate_reports(v) for v in RELEASES}
    data = json.dumps(dict(schemas=schemas, reports=reports), sort_keys=True, separators=(",", ":"))
    args.output.write_bytes(lzma.compress(data.encode("utf-8")))
    print(f"Wrote {len(schemas)} pinned schemas and {len(reports)} release reports to {args.output}")


if __name__ == "__main__":
    main()
