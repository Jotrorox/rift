#!/usr/bin/env python3
"""Exercise permission snapshots over QUIC, follower writes and Raft recovery.

    python -m pip install aioquic==1.2.0
    python tests/permissions_gyr_bus.py --binary ./rift
"""
import asyncio
import json
import time

from bus_gyr import binary_argument, network, service
from cluster_gyr import eventually, ready, source
from permissions_gyr import Console
from proxy import Backend, Player, offline


NAME = "Builder"
ID = str(offline(NAME))
RULES = """
  permissions = {
    groups = {
      default = { permissions = { ["chat.read"] = true } },
      builder = { weight = 42, permissions = { ["build.*"] = true }, prefix = "[Build] " },
    },
    tracks = { ranks = { "default", "builder" } },
    access = { lobby = { deny = { "Denied" } } },
  },
"""


async def subject(client, identity=ID):
    return await service(client, "rift.perms.subject.get", {"uuid": identity})


async def broker(node):
    """A read concurrent with an edit sees a coherent old or new bank."""
    node.start(node.source(callback=RULES))
    async with node.client("RIFT_TEST_SERVICE") as client:
        before = await service(client, "rift.perms.revision")
        initial = await subject(client)
        assert before == initial["revision"] and initial["primary_group"] == "default"
        assert not initial["prefix"]
        await service(client, "rift.perms.subject.get", {"uuid": "not a valid name"}, ok=False)
        writer = asyncio.create_task(asyncio.to_thread(node.command, f"perms user {ID} promote ranks"))
        during = await subject(client)
        await writer
        after = await subject(client)
        assert during in (initial, after)
        assert after["revision"] == before + 1 and after["primary_group"] == "builder"
        assert after["prefix"][0]["t"] == "[Build] "
        assert any(n["key"] == "build.*" and n["v"] for n in after["entries"])
        assert await service(client, "rift.perms.revision") == after["revision"]
        assert node.command(f"perms compiled {ID}") == after
        node.command(f"perms user {ID} permission settemp build.fly true 2s")
        temporary = await subject(client)
        entry = next(n for n in temporary["entries"] if n["key"] == "build.fly")
        assert entry["exp"] > time.time() and entry["v"]
        assert console(node).metrics()["rift_permissions_nodes_temporary"] == 1
        await asyncio.sleep(max(0, entry["exp"] - time.time()) + .04)
        expired = await subject(client)
        assert not any(n["key"] == "build.fly" for n in expired["entries"])
        assert expired["revision"] == temporary["revision"]
        assert console(node).metrics()["rift_permissions_nodes_expired"] == 1
        node.command("perms sweep")
        swept = await subject(client)
        assert swept["entries"] == expired["entries"] and swept["revision"] == expired["revision"] + 1
        assert console(node).metrics()["rift_permissions_nodes_expired"] == 0
        assert node.command("perms sweep") == "No changes."


def config(node, nodes, backend, bootstrap, rules=RULES):
    cfg = source(node, nodes, backend, bootstrap)
    cfg = cfg.replace("storage_path =", "permissions = true, storage_path =")
    return cfg.replace("return {", "return {" + rules, 1)


async def committed(nodes, revision):
    for node in nodes:
        await eventually(lambda: node.command("perms"), lambda p: p["revision"] == revision)
        await eventually(console(node).metrics, lambda m: m["rift_permissions_ready"] == 1)


def console(node):
    return Console(node.admin, node.env["RIFT_ADMIN_TOKEN"])


async def elect(nodes, previous=""):
    status = await eventually(lambda: nodes[0].command("cluster"),
                              lambda p: p["state"]["leader"] not in ("", previous))
    name = status["state"]["leader"]
    leader = next(n for n in nodes if n.name == name)
    await eventually(console(leader).metrics, lambda m: m["rift_permissions_ready"] == 1)
    return leader


async def concurrent_grants(peers, revision):
    # Race several sockets per member through a checkpoint boundary.
    # Every reply must name a distinct commit and every edit must survive.
    keys = [f"grant.{i}" for i in range(72)]
    for start in range(0, len(keys), 9):
        actions = [f"perms user {ID} permission set {key}" for key in keys[start:start + 9]]
        replies = await asyncio.gather(*(asyncio.to_thread(peers[i % len(peers)].command, line)
                                         for i, line in enumerate(actions)))
        assert set(replies) == {f"Updated permissions at revision {revision + i + 1}."
                                for i in range(len(actions))}, replies
        revision += len(actions)
        await committed(peers, revision)
    for node in peers:
        rows = node.command(f"perms compiled {ID}")["entries"]
        assert set(keys) <= {row["key"] for row in rows if row["v"]}
    return revision


async def raft(nodes, backend):
    first, second, isolated = nodes
    base = config(first, nodes, backend, True)
    first.check(base, True)
    first.check(base.replace("permissions = {\n    groups", 'permissions = {file="local.json",\n    groups'), False)
    first.check(base.replace("permissions = {\n    groups", 'permissions = {users={Alias={}},\n    groups'), False)
    for node in (first, second):
        node.start(config(node, nodes, backend, True))
    # A different static rule yields a different group identity.
    isolated.start(config(isolated, nodes, backend, True, RULES.replace("chat.read", "chat.write")))
    await eventually(lambda: first.command("cluster"), lambda c: c["state"]["leader"])
    assert not any(p["connected"] for p in isolated.command("cluster")["peers"])
    isolated.stop()
    # Discard only the deliberately incompatible, isolated test member's
    # fresh store by choosing a new directory for the correct identity.
    def correct_configuration():
        (isolated.root / "replacement").mkdir(exist_ok=True)
        return config(isolated, nodes, backend, True).replace("state-" + isolated.name, "replacement")
    isolated.start(correct_configuration())
    for node in nodes:
        await ready(node)
    leader = await elect(nodes)
    followers = [n for n in nodes if n is not leader]
    assert "UUID" in str(leader.command("perms user Offline promote ranks", ok=False))
    blocked = Player(leader.game, "Denied", 774)
    assert blocked.kicked
    blocked.close()
    player = Player(leader.game, NAME, 774)
    try:
        assert not player.kicked and player.where() == "lobby"
        player.command("perms check Builder chat.read")
        assert b"do not have permission" in player.message()
        await eventually(lambda: followers[0].command("cluster players"),
                         lambda rows: any(row["name"] == NAME for row in rows))
        result = followers[0].command(f"perms user {NAME} promote ranks")
        assert "Updated permissions at revision 2" in result, result
        await committed(nodes, 2)
        assert leader.command("perms check Builder build.place").endswith(" = true")
        assert leader.command("perms compiled Builder")["uuid"] == offline(NAME).hex
        for node in nodes:
            async with node.client("RIFT_TEST_SERVICE") as client:
                item = await subject(client)
                assert item["revision"] == 2 and item["primary_group"] == "builder", item
                assert item["prefix"][0]["t"] == "[Build] "
                assert any(n["key"] == "chat.read" and n["v"] for n in item["entries"])
                assert item == node.command(f"perms compiled {ID}")
        leader.command("reload")
        assert leader.command("perms")["revision"] == 2
        editor = followers[0]
        old = editor.config.read_text()
        editor.config.write_text(old.replace("chat.read", "chat.changed"))
        editor.command("reload")
        await committed(nodes, 3)
        for node in nodes:
            assert node.command(f"perms check {ID} chat.changed").endswith(" = true")
            assert node.command(f"perms check {ID} chat.read").endswith(" = undefined")
            assert node.command(f"perms check {ID} build.place").endswith(" = true")
            assert node.command("perms")["changes"][-1]["actor"] == "system:config"
        editor.command("reload")
        assert editor.command("perms")["revision"] == 3
        # A LuckPerms input is available only at proposal time. Peers must
        # receive the parsed grants rather than rerunning the import.
        lp = leader.root / "grant.json"
        lp.write_text(json.dumps({"users": {
            ID: {"nodes": [{"key": "play.team"}, {"key": "R=unsupported.*"}, {"key": "old.reward", "expiry": 1}]},
            "not-a-uuid": {},
        }}))
        result = followers[1].command("perms import grant.json")
        assert "Updated permissions at revision 4" in result and "Skipped 3" in result, result
        assert "No changes." in followers[1].command("perms import grant.json")
        lp.unlink()
        await committed(nodes, 4)
        for node in nodes:
            assert node.command(f"perms check {ID} play.team").endswith(" = true")
            assert node.command(f"perms check {ID} old.reward").endswith(" = undefined")
    finally:
        player.close()
    original = leader.config.read_text()
    leader.stop()
    writer = await elect(followers, leader.name)
    via = next(n for n in followers if n is not writer)
    result = via.command(f"perms user {ID} permission set build.delete false")
    assert "Updated permissions at revision 5" in result, result
    await committed(followers, 5)
    # Force a checkpoint containing revision 5 while the original leader
    # is down. Other log entries also advance compaction. Stop once the
    # grant is covered and don't issue writes while quorum is stale.
    grant_index = writer.metrics()["rift_cluster_raft_applied"]
    for i in range(70):
        progress = await eventually(writer.metrics, lambda m: m["rift_cluster_raft_ready"])
        if progress["rift_cluster_raft_compacted"] >= grant_index:
            break
        value = f"rev-{i}"
        assert writer.command(f"cluster set marker {value}")["queued"]
        await eventually(lambda: writer.command("cluster get marker"), lambda s: s["value"] == value, interval=.01)
    await eventually(writer.metrics, lambda m: m["rift_cluster_raft_compacted"] >= grant_index)
    leader.start(original.replace("bootstrap = true", "bootstrap = false"))
    await ready(leader)
    await committed(nodes, 5)
    assert leader.metrics()["rift_cluster_raft_compacted"] >= grant_index
    for node in nodes:
        assert node.command(f"perms check {ID} chat.changed").endswith(" = true")
        assert node.command(f"perms check {ID} build.delete").endswith(" = false")
        assert node.command(f"perms check {ID} build.place").endswith(" = true")
        assert node.command(f"perms check {ID} play.team").endswith(" = true")
    writer = await elect(nodes)
    revision = await concurrent_grants(nodes, 5)
    writer.command(f"perms user {ID} permission settemp grant.temporary true 4s")
    await committed(nodes, revision + 1)
    deadlines = set()
    for node in nodes:
        entries = node.command(f"perms compiled {ID}")["entries"]
        deadlines.add(next(e["exp"] for e in entries if e["key"] == "grant.temporary"))
    assert len(deadlines) == 1
    # No majority means no authority to make a positive access decision.
    for node in nodes:
        if node is not writer:
            node.stop()
    await eventually(console(writer).metrics, lambda m: not m["rift_permissions_ready"], timeout=4)
    snapshot = writer.command("perms")
    assert snapshot["replicated"] and not snapshot["ready"] and snapshot["revision"] == revision + 1
    writer.command(f"perms user {ID} permission set grant.partition", ok=False)
    writer.command(f"perms check {ID} build.place", ok=False)
    async with writer.client("RIFT_TEST_SERVICE") as client:
        await service(client, "rift.perms.subject.get", {"uuid": ID}, ok=False)
    denied = Player(writer.game, NAME, 774)
    assert denied.kicked
    denied.close()
    assert not backend.errors, backend.errors


def main():
    binary = binary_argument()
    with network(binary, ["solo"]) as nodes:
        asyncio.run(asyncio.wait_for(broker(nodes[0]), 30))
    print("Passed QUIC permission snapshots, concurrent edits and expiry.")
    backend = Backend("lobby")
    try:
        with network(binary, ["alpha", "bravo", "charlie"]) as nodes:
            asyncio.run(asyncio.wait_for(raft(nodes, backend), 90))
    finally:
        backend.close()
    print("Passed replicated permissions, login aliases, reload, failover and checkpoint replay.")


if __name__ == "__main__":
    main()
