#!/usr/bin/env python3
"""Exercise large template snapshots, interrupted transfers and offline recovery."""

import asyncio
import hashlib
import secrets
import shutil
import subprocess
import time

from bus_gyr import binary_argument, network
from cluster_configuration import applied, source, start
from cluster_gyr import eventually, ready
from cluster_membership import crash, digest, marker, wait_value
from cluster_replication import converged, http, tree
from cluster_storage import strict

MIB = 1024 * 1024
FEATURE = 64
CHUNK = MIB // 2


def config(nodes):
    return source(nodes, 123).replace('  listeners =', '  template_storage = "templates-" .. rift.peer,\n  listeners =')


def state(node):
    return node.command("cluster")["state"]


def storage(node):
    return node.root / ("state-" + node.name)


def command(node, *args, success=True):
    result = subprocess.run([node.binary, "cluster", *args], cwd=node.root, env=node.env,
                            capture_output=True, timeout=90)
    assert (result.returncode == 0) == success, (args, result.stderr, result.stdout)
    assert not list(node.root.glob(".rift-recover-*"))


def write_file(path, size, last, *, dense=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as file:
        if dense:
            # Distinct, incompressible blocks force real payload storage.
            for i in range(size // CHUNK):
                file.write(hashlib.shake_256(i.to_bytes(4, "big")).digest(CHUNK))
        else:
            file.write(b"first")
        file.seek(size - 1)
        file.write(bytes([last]))


def fingerprint(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def manifest(root):
    return {path.relative_to(root): (path.stat().st_size, fingerprint(path))
            for path in root.rglob("*") if path.is_file()}


def check_archive(archive, size):
    assert 64 * MIB < archive.stat().st_size == size < 74 * MIB
    with archive.open("rb") as file:
        header = file.read(38)
        assert header[:14] == b"RIFT-CLUSTER-4"
        history = int.from_bytes(header[14:22], "big")
        metadata = int.from_bytes(header[30:38], "big")
        digest = hashlib.sha256(header)
        digest.update(file.read(metadata + history - len(header)))
        seen = set()
        while file.tell() < size - 32:
            reference = file.read(36)
            length = int.from_bytes(reference[:4], "big")
            assert 0 < length <= CHUNK and reference[4:] not in seen
            seen.add(reference[4:])
            assert hashlib.sha256(file.read(length)).digest() == reference[4:]
            digest.update(reference)
        assert len(seen) > 128 and digest.digest() == file.read()


async def installed(node, expected):
    def complete():
        return not any(tree(node).glob(".rift-replicate-*")) and all(
            (tree(node) / path).is_file() and (tree(node) / path).stat().st_size == size
            for path, (size, _) in expected.items())

    # A repaired checkpoint can stage the same tree again right after the
    # first copy looks complete. Hash until one whole pass sees no change.
    end = time.monotonic() + 60
    while True:
        await eventually(complete, bool, timeout=60, interval=.2)
        try:
            actual = manifest(tree(node))
        except FileNotFoundError:
            actual = None
        if actual == expected:
            return
        assert time.monotonic() < end, (node.name, actual, expected)
        await asyncio.sleep(.2)


async def offline(node):
    node.env["RIFT_PEER"] = node.name
    original = config([node]).replace('require("initial_" .. rift.peer)', "false")
    node.config.write_text(original)
    # File, tree and aggregate each independently exceed the inline limit.
    root = tree(node)
    write_file(root / "world" / "huge.dat", 64 * MIB + 1, 21, dense=True)
    write_file(root / "world" / "map" / "level.dat", 64 * MIB + 11, 42)
    write_file(root / "server.jar", 128 * MIB + 57, 63)
    (root / "world" / "empty").mkdir()
    (root / "world" / "empty.txt").touch()
    expected = manifest(root)
    command(node, "init", node.config)
    store = storage(node)
    assert b"RBL2" in (store / "raft.state").read_bytes()
    blobs = list(store.glob("raft.blob.*"))
    assert 128 < len(blobs) < 150, len(blobs)
    for blob in blobs:
        assert blob.name == "raft.blob." + fingerprint(blob)
    shutil.rmtree(root)
    node.start(original)
    await ready(node)
    assert state(node)["features"] & FEATURE
    await installed(node, expected)
    assert (root / "world" / "empty").is_dir()
    info = node.command("cluster backup large.rift")
    archive = node.root / "large.rift"
    check_archive(archive, info["bytes"])
    crash(node)
    before = digest(store)
    assert b"checkpoint validated" in strict(node, True)
    command(node, "recover", node.config, "saved", "fenced", "--i-understand-data-loss")
    assert digest(store) == before
    assert b"RBL2" in (node.root / "saved" / "raft.state").read_bytes()
    # Corrupt one payload, leaving its name and size intact.
    repeated = store / ("raft.blob." + hashlib.sha256(bytes(CHUNK)).hexdigest())
    repeated.write_bytes(b"!" * CHUNK)
    assert b"incompatible Raft checkpoint" in strict(node, False)
    command(node, "recover", node.config, "broken", "broken", "--i-understand-data-loss", success=False)
    assert not (node.root / "broken").exists()
    shutil.rmtree(store)
    shutil.rmtree(root)
    node.env["RIFT_CLUSTER_TOKEN"] = secrets.token_hex(24)
    fresh = original.replace('storage_path = "state-" .. rift.peer', 'storage_path = "restored", group = "restored"')
    node.config.write_text(fresh)
    invalid = node.root / "damaged.rift"
    # Damage a payload, the root checksum and the framing independently.
    for offset in (-33, -1, None):
        shutil.copyfile(archive, invalid)
        with invalid.open("r+b") as file:
            if offset is None:
                file.truncate(info["bytes"] - 50)
            else:
                file.seek(offset, 2)
                changed = file.read(1)[0] ^ 1
                file.seek(offset, 2)
                file.write(bytes([changed]))
        command(node, "restore", node.config, invalid, "restored", "restored", success=False)
        assert not (node.root / "restored").exists()
        invalid.unlink()
    command(node, "restore", node.config, archive, "restored", "restored")
    archive.unlink()
    node.start(fresh)
    await ready(node)
    await installed(node, expected)
    print("ok: >64 MiB file, >128 MiB tree, >256 MiB total, offline recovery and deduplicated portable backup", flush=True)


async def compact(leader, peers):
    for i in range(72):
        marker(leader, str(i))
        if i % 8 == 7:
            await wait_value(peers, str(i))


async def replicated(nodes):
    original = config(nodes)
    start(nodes, original)
    leader = await converged(nodes)
    await applied(nodes, original, 123)
    for node in nodes:
        await eventually(lambda: state(node), lambda s: s["features"] & FEATURE)
    writer, behind = [n for n in nodes if n is not leader]
    behind.stop()
    # A small file-manager edit publishes the entire top-level folder,
    # including a pre-existing large file and cross-file chunk boundaries.
    root = tree(writer) / "map"
    write_file(root / "large.dat", 64 * MIB + 1, 57)
    (root / "adjacent.txt").write_text("another file")
    http(writer, "files/templates/map/version", "PUT", b"v1")
    expected = manifest(tree(writer))
    await installed(leader, expected)
    await compact(leader, [leader, writer])
    store = storage(leader)
    assert b"RBL2" in (store / "raft.state").read_bytes()
    # Resume with a corrupt block in the receiver's cache. An orphan can
    # only be discarded once the complete incoming checkpoint is durable.
    repeated = "raft.blob." + hashlib.sha256(bytes(CHUNK)).hexdigest()
    (storage(behind) / repeated).write_bytes(b"!" * CHUNK)
    orphan = storage(behind) / ("raft.blob." + "a" * 64)
    orphan.write_bytes(b"orphan")
    behind.start(original)
    await installed(behind, expected)
    await eventually(orphan.exists, lambda exists: not exists)
    assert (storage(behind) / repeated).read_bytes() == bytes(CHUNK)
    leader = await converged(nodes)
    victim = next(n for n in nodes if n is not leader)
    # The catalog still agrees byte for byte. Verification must inspect
    # the payload too and arrange a new transfer from the leader.
    damaged = storage(victim) / repeated
    damaged.write_bytes(b"?" * CHUNK)
    assert leader.command("cluster verify")["queued"]
    await eventually(lambda: state(victim), lambda s: s["repairs"] and not s["diverged_at"], timeout=60)
    assert damaged.read_bytes() == bytes(CHUNK)
    await installed(victim, expected)
    leader = await converged(nodes)
    http(leader, "files/templates/map", "DELETE")
    await compact(leader, nodes)
    for n in nodes:
        await eventually((tree(n) / "map").exists, lambda exists: not exists)
        await eventually((storage(n) / repeated).exists, lambda exists: not exists)
    print("ok: large live rollout, resumed snapshot, corruption repair and block collection", flush=True)


def main():
    binary = binary_argument()
    for names in (["alpha"], ["alpha", "bravo", "charlie"]):
        with network(binary, names) as nodes:
            try:
                asyncio.run(offline(nodes[0]) if len(nodes) == 1 else replicated(nodes))
            except BaseException:
                for n in nodes:
                    if n.log.exists():
                        print(n.name, n.log.read_text()[-2400:])
                raise


if __name__ == "__main__":
    main()
