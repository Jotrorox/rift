"""Check the shipped proxy's durable Raft path, including on Windows."""

import asyncio
import hashlib
import os
import secrets
import stat
import subprocess
from contextlib import closing

from bus_gyr import binary_argument, network
from cluster_gyr import eventually
from cluster_membership import config, converge, crash, marker, recover, wait_value
from permissions_parity import api, node_change
from proxy import Backend, offline


def source(node, nodes, backend, **settings):
    # A configured permission authority also keeps its own durable change
    # journal, even when Raft holds the shared policy and retained streams.
    return config(node, nodes, backend, **settings).replace("return {", "return { permissions = {},", 1)


def strict(node, expected):
    result = subprocess.run([node.binary, "check", "--strict", node.config], cwd=node.root,
                            env=node.env, capture_output=True, timeout=20, check=False)
    assert (result.returncode == 0) == expected, (result.stdout, result.stderr)
    return result.stdout + result.stderr


def shutdown(node):
    node.command("shutdown")
    assert node.process.wait(timeout=15) == 0, node.log.read_text()
    node.stop()


def blocked_replacement(node, state):
    # A Windows read-only destination permits recovery but prevents the
    # first election from replacing the previous durable term and vote.
    before = state.read_bytes()
    state.chmod(stat.S_IREAD)
    try:
        result = subprocess.run([node.binary, "--config", node.config], cwd=node.root,
                                env=node.env, capture_output=True, timeout=20, check=False)
        assert result.returncode != 0 and b"failed to persist consensus checkpoint" in result.stderr, result
        assert state.read_bytes() == before
        assert not list(state.parent.glob("raft.state.tmp-*"))
    finally:
        state.chmod(stat.S_IREAD | stat.S_IWRITE)


def restore(node, archive, group, expected):
    dest = node.root / group
    result = subprocess.run([node.binary, "cluster", "restore", node.config, archive, dest, group],
                            cwd=node.root, env=node.env, capture_output=True, timeout=30, check=False)
    assert (result.returncode == 0) == expected, (result.stdout, result.stderr)
    assert dest.exists() == expected


async def storage(nodes, backend):
    roles = {node.name: "voter" for node in nodes}
    for node in nodes:
        node.start(source(node, nodes, backend))
    leader = await converge(nodes, roles)
    # A second process may see both checkpoint files but must never read
    # a running member's disk as a fenced recovery source.
    busy = recover(leader, "blocked", "recovered", False)
    assert b"cannot lock the source" in busy.stderr, busy.stderr
    assert not (leader.root / "blocked").exists()
    grant = f"perms user {offline('Checkpoint')} permission set storage.test"
    assert "Updated permissions at revision 2" in leader.command(grant)
    journal = leader.config.with_name(leader.config.name + ".perms.changes")
    await eventually(journal.read_bytes, lambda data: b"storage.test" in data)
    # Keep more than one 4 KiB read buffer of data, even after compaction.
    values = {f"key{i}": f"{i}-" + "x" * 800 for i in range(8)}
    for key, value in values.items():
        assert leader.command(f"cluster set {key} {value}")["queued"]
    marker(leader, "committed")
    await wait_value(nodes, "committed")
    print("ok exclusive lock and replicated multi-page checkpoint", flush=True)

    # Kill every voter. A surviving process must not supply the lost data.
    for node in nodes:
        crash(node)
        node.config.write_text(source(node, nodes, backend, bootstrap=False))
    store = leader.root / f"state-{leader.name}"
    state = store / "raft.state"
    checkpoint = state.read_bytes()
    assert len(checkpoint) > 4096
    assert b"checkpoint validated" in strict(leader, True)
    lock = store / "raft.lock"
    identity = lock.read_bytes()
    lock.write_bytes(identity[:-1])
    assert b"incompatible Raft checkpoint" in strict(leader, False)
    assert state.read_bytes() == checkpoint
    lock.write_bytes(identity)
    damaged = checkpoint[:-1] + bytes([checkpoint[-1] ^ 1])
    state.write_bytes(damaged)
    assert b"incompatible Raft checkpoint" in strict(leader, False)
    assert state.read_bytes() == damaged
    state.write_bytes(checkpoint)
    for node in nodes:
        node.start(node.config.read_text())
    leader = await converge(nodes, roles)
    await wait_value(nodes, "committed")
    for node in nodes:
        restored = node.command("cluster state")
        assert all(restored[key] == value for key, value in values.items())
        assert node.command("perms")["revision"] == 2
    marker(leader, "reopened")
    await wait_value(nodes, "reopened")
    export = "cluster backup checkpoint.rift"
    backup = leader.command(export)
    archive = leader.root / "checkpoint.rift"
    image = archive.read_bytes()
    assert backup["bytes"] == len(image)
    assert hashlib.sha256(image[:-32]).digest() == image[-32:]
    leader.command(export, ok=False)
    assert archive.read_bytes() == image
    # Keep a version 2 archive for backwards compatibility, then force an
    # event too large for the Raft notification tail and back it up too.
    original = api(leader, "audit?since=0")
    changes = [node_change(f"storage.{i}", subject={"group": "default"}) for i in range(150)]
    api(leader, "apply", {"change": {"op": "batch", "changes": changes}})
    history = api(leader, "audit?since=0")
    assert len(history["events"][-1]["ops"]) == len(changes)
    exported = leader.command("cluster backup history.rift")
    complete = leader.root / "history.rift"
    data = complete.read_bytes()
    assert len(data) == exported["bytes"] and hashlib.sha256(data[:-32]).digest() == data[-32:]
    for node in nodes:
        shutdown(node)
    print("ok full crash, corruption rejection, restart and portable backup", flush=True)

    nested = leader.root / f"state-{leader.name}" / "existing"
    nested.mkdir()
    recover(leader, nested / "dest", "recovered", False)
    assert not (nested / "dest").exists()
    recover(leader, "recovered", "recovered", True)
    leader.env["RIFT_CLUSTER_TOKEN"] = secrets.token_hex(24)
    fresh = source(leader, [leader], backend, storage="recovered", group="recovered", bootstrap=False)
    if os.name == "nt":
        leader.config.write_text(fresh)
        blocked_replacement(leader, leader.root / "recovered" / "raft.state")
    leader.start(fresh)
    await converge([leader], {leader.name: "voter"})
    await wait_value([leader], "reopened")
    assert api(leader, "audit?since=0") == history
    shutdown(leader)
    print("ok verified snapshot publication and singleton recovery", flush=True)

    for group, backup, expected in (("legacy", archive, original), ("restored", complete, history)):
        fresh = source(leader, [leader], backend, storage="temporary", group=group, bootstrap=False)
        fresh = fresh.replace('storage_path = "temporary"', f'storage_path = "{group}"')
        leader.config.write_text(fresh)
        if backup == complete:
            broken = leader.root / "broken.rift"
            body = data[:-33] + bytes([data[-33] ^ 1])
            broken.write_bytes(body + data[-32:])
            restore(leader, broken, group, False)
            # A matching outer checksum cannot make a damaged frame valid.
            broken.write_bytes(body + hashlib.sha256(body).digest())
            restore(leader, broken, group, False)
        restore(leader, backup, group, True)
        leader.start(fresh)
        await converge([leader], {leader.name: "voter"})
        assert api(leader, "audit?since=0") == expected
        shutdown(leader)
    print("ok portable recovery with and without permission audit history", flush=True)


def main():
    with network(binary_argument(), ["alpha", "bravo", "charlie"]) as nodes, closing(Backend("lobby")) as backend:
        asyncio.run(storage(nodes, backend))


if __name__ == "__main__":
    main()
