"""Upgrade a mixed group, verify live state and repair an injected replica fault."""

import argparse
import asyncio
from pathlib import Path

from bus_gyr import network
from cluster_gyr import eventually
from cluster_membership import config, converge, edit, marker, wait_value
from cluster_operations import fill_checkpoint
from permissions_parity import api as permission_api
from proxy import Backend


def state(node):
    return node.command("cluster")["state"]


async def verified(leader, nodes):
    through = max(state(n)["verified_index"] for n in nodes)
    assert leader.command("cluster verify")["queued"]
    results = await eventually(lambda: [state(n) for n in nodes],
                               lambda r: all(s["verified_index"] > through and not s["checking"] for s in r),
                               timeout=20)
    assert len({s["verified_index"] for s in results}) == 1
    assert all(not s["diverged_at"] for s in results)
    assert leader.metrics()["rift_cluster_verified_index"] == results[0]["verified_index"]


async def upgrade(nodes, backend, fixture):
    # A nonvoting allocation holds back activation both while offline
    # and while it answers as a peer from before the capability RPC.
    first, second, legacy = nodes
    release = legacy.binary
    roles = {first.name: "voter", second.name: "voter", legacy.name: "learner"}

    def source(n, initial, storage=None):
        text = config(n, nodes, backend, learners=[legacy], bootstrap=initial, storage=storage)
        if n is first:
            text = text.replace("return {", "return { limits={max_players=65535,max_connections=65535},", 1)
        return text

    first.start(source(first, True))
    second.start(source(second, True))
    voters = nodes[:2]
    leader = await converge(voters, {n.name: "voter" for n in voters})
    assert not state(leader)["features"]
    leader.command("cluster verify", ok=False)
    legacy.binary = fixture
    legacy.start(source(legacy, True))
    leader = await converge(nodes, roles)
    peer = next(p for p in leader.command("cluster")["peers"] if p["name"] == legacy.name)
    assert peer["protocol"] == 6 and peer["supported_features"] == 0
    assert not state(leader)["features"]
    assert first.metrics()["rift_player_limit"] == 32768
    marker(leader, "before")
    await wait_value(nodes, "before")
    # Keep publishing the legacy policy while any allocation needs it.
    player = "00112233445566778899aabbccddeeff"
    leader.command(f"perms user {player} permission set rolling.grant true")
    await eventually(lambda: legacy.command(f"perms check {player} rolling.grant"),
                     lambda line: line.endswith(" = true"))
    # Cross the 512 KiB compression threshold on both sides of the
    # upgrade. The old learner must decode this full image and audit.
    grants = [{"key": f"rolling.{i}." + "x" * 200} for i in range(2500)]
    imported = permission_api(leader, "import", {"users": {player: {"nodes": grants}}}, timeout=20)
    assert imported["nodes"] == len(grants)
    check = f"perms check {player} {grants[-1]['key']}"
    await eventually(lambda: legacy.command(check), lambda line: line.endswith(" = true"))
    event, = permission_api(legacy, f"audit?since={imported['revision'] - 1}")["events"]
    assert len(event["ops"]) == len(grants)
    extended = "x" * 300
    write = f"perms user {player} meta set rollout {extended}"
    leader.command(write, ok=False)
    assert "rollout" not in leader.command(f"perms meta {player}")["meta"]
    legacy.stop()
    assert not state(leader)["features"]
    legacy.binary = release
    legacy.start(source(legacy, False))
    leader = await converge(nodes, roles)
    for n in nodes:
        await eventually(lambda: state(n), lambda s: s["features"] & (15 | 128) == (15 | 128))
    assert first.metrics()["rift_player_limit"] == 65535
    leader.command(write)
    for n in nodes:
        await eventually(lambda: n.command(f"perms meta {player}")["meta"].get("rollout"),
                         lambda value: value == extended)
    await wait_value(nodes, "before")
    await verified(leader, nodes)

    # An empty stale binary cannot rejoin after the upgrade, even with
    # the right member certificate, token, founding roster and endpoint.
    legacy.stop()
    legacy.binary = fixture
    legacy.start(source(legacy, True, storage="old-release"))
    await asyncio.sleep(1.0)
    # The outgoing QUIC route to the stopped process may still be
    # awaiting its timeout. Wait for that route to expire as well.
    await eventually(lambda: next(p for p in leader.command("cluster")["peers"] if p["name"] == legacy.name),
                     lambda p: not p["connected"])
    assert not state(legacy)["ready"]
    legacy.stop()
    for n in voters:
        n.stop()
    for n in nodes:
        n.binary = release
        n.start(source(n, False))
    leader = await converge(nodes, roles)
    for n in nodes:
        assert state(n)["features"] & (15 | 128) == (15 | 128)
        assert n.command(f"perms meta {player}")["meta"]["rollout"] == extended
        assert n.command(f"perms check {player} rolling.grant").endswith(" = true")
        assert n.command(check).endswith(" = true")
    await verified(leader, nodes)
    print("ok: offline and old learners gate upgrades, feature activation survives restart and refuses downgrade")


async def repair(nodes, backend, fixture, *, large):
    leader, follower = nodes
    learners = [follower] if large else []
    roles = {leader.name: "voter", follower.name: "learner" if large else "voter"}

    def source(node, initial):
        return config(node, nodes, backend, bootstrap=initial, learners=learners)

    release = follower.binary
    follower.binary = fixture
    for node in nodes:
        node.start(source(node, True))
    current = await converge(nodes, roles)
    if current is follower:
        edit(follower, f"transfer-leader {leader.name}")
        await converge(nodes, roles, leader=leader)
    await eventually(lambda: state(leader), lambda s: s["features"] & 8)
    if large:
        await fill_checkpoint(leader)
    marker(leader, "authoritative")
    await wait_value(nodes, "authoritative")
    follower.command("cluster verify", ok=False)
    leader.command("cluster verify unexpected", ok=False)
    assert leader.command("cluster verify")["queued"]
    await eventually(lambda: state(follower), lambda s: s["repairs"] == 1 and not s["diverged_at"], timeout=25)
    await converge(nodes, roles, leader=leader)
    await wait_value(nodes, "authoritative")
    metrics = follower.metrics()
    assert metrics["rift_cluster_checksum_mismatches_total"] == metrics["rift_cluster_repairs_total"] == 1
    assert not metrics["rift_cluster_diverged"] and not state(leader)["repairs"]
    await verified(leader, nodes)
    follower.stop()
    follower.binary = release
    follower.start(source(follower, False))
    leader = await converge(nodes, roles)
    await wait_value(nodes, "authoritative")
    await verified(leader, nodes)
    assert all(state(n)["repairs"] == 0 for n in nodes)
    print("ok: live checksum mismatch repaired from", "block" if large else "inline", "snapshot and restarted")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    parser.add_argument("--fixture", type=Path, default=Path("rift-session-test"))
    args = parser.parse_args()
    binary, fixture = (p.resolve(strict=True) for p in (args.binary, args.fixture))
    backend = Backend("lobby")
    try:
        cases = [(upgrade, ["alpha", "bravo", "legacy"], {})]
        cases += [(repair, ["alpha", "divergent"], {"large": big}) for big in (False, True)]
        for fn, names, options in cases:
            with network(binary, names) as nodes:
                try:
                    asyncio.run(asyncio.wait_for(fn(nodes, backend, fixture, **options), 100))
                except BaseException:
                    for n in nodes:
                        if n.log.exists():
                            print(n.name, n.log.read_text()[-1600:])
                    raise
    finally:
        backend.close()


if __name__ == "__main__":
    main()
