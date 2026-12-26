#!/usr/bin/env python3
"""Exercise permission snapshots over QUIC, leader writes and Raft recovery.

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


async def concurrent_grants(writer, peers, revision):
    # The leader may commit the first proposal before the second arrives.
    # Every acknowledged image must have its own revision in either case.
    actions = [f"perms user {ID} permission set grant.{i}" for i in range(2)]
    admin = console(writer)
    results = await asyncio.gather(*(asyncio.to_thread(admin.request, line, None) for line in actions))
    accepted = {i for i, reply in enumerate(results) if reply.get("ok")}
    assert accepted, results
    revision += len(accepted)
    await committed(peers, revision)
    for i, action in enumerate(actions):
        if i not in accepted:
            assert "one at a time" in results[i]["error"], results
            writer.command(action)
            revision += 1
            await committed(peers, revision)
    for n in peers:
        for i in range(2):
            assert n.command(f"perms check {ID} grant.{i}").endswith(" = true")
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
    assert "leader" in str(followers[0].command(f"perms user {ID} promote ranks", ok=False)).lower()
    assert "UUID" in str(leader.command("perms user Offline promote ranks", ok=False))
    blocked = Player(leader.game, "Denied", 774)
    assert blocked.kicked
    blocked.close()
    player = Player(leader.game, NAME, 774)
    try:
        assert not player.kicked and player.where() == "lobby"
        player.command("perms check Builder chat.read")
        assert b"do not have permission" in player.message()
        result = leader.command(f"perms user {NAME} promote ranks")
        assert "Queued permission revision 2" in result, result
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
        old = leader.config.read_text()
        leader.config.write_text(old.replace("chat.read", "chat.changed"))
        leader.command("reload", ok=False)
        leader.config.write_text(old)
        assert leader.command("perms check Builder chat.read").endswith(" = true")
        # A LuckPerms input is available only at proposal time. Peers must
        # receive the parsed grants rather than rerunning the import.
        lp = leader.root / "grant.json"
        lp.write_text(json.dumps({"users": {ID: {"nodes": [{"key": "play.team"}]}}}))
        result = leader.command("perms import grant.json")
        assert "Queued permission revision 3" in result, result
        lp.unlink()
        await committed(nodes, 3)
        for node in nodes:
            assert node.command(f"perms check {ID} play.team").endswith(" = true")
    finally:
        player.close()
    original = leader.config.read_text()
    leader.stop()
    writer = await elect(followers, leader.name)
    result = writer.command(f"perms user {ID} permission set build.delete false")
    assert "Queued permission revision 4" in result, result
    await committed(followers, 4)
    # Force a checkpoint while the original leader is down.
    for i in range(70):
        assert writer.command(f"cluster set marker rev-{i}")["queued"]
        if i % 10 == 9:
            await eventually(lambda: writer.command("cluster get marker"), lambda s: s["value"] == f"rev-{i}")
    leader.start(original.replace("bootstrap = true", "bootstrap = false"))
    await ready(leader)
    await committed(nodes, 4)
    for node in nodes:
        assert node.command(f"perms check {ID} build.delete").endswith(" = false")
        assert node.command(f"perms check {ID} build.place").endswith(" = true")
        assert node.command(f"perms check {ID} play.team").endswith(" = true")
    writer = await elect(nodes)
    revision = await concurrent_grants(writer, nodes, 4)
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
