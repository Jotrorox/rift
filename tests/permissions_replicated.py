#!/usr/bin/env python3
"""Exercise concurrent follower writes, conditional edits and multi-entry permission images."""

import asyncio
import gzip
import json
import random
import secrets
import sqlite3
from contextlib import closing

from bus_gyr import addresses, binary_argument, network, service
from cluster_bootstrap import invoke, launch
from cluster_configuration import applied, edit, fingerprint, source as deployment_source, start
from cluster_gyr import eventually, ready
from cluster_membership import converge, recover
from cluster_storage import restore, shutdown, source as history_source
from permissions_gyr_bus import ID, RULES, config, console, elect
from permissions_parity import api, node_change
from proxy import Backend, Player


def source(node, nodes, backend, bootstrap):
    node.env.setdefault("RIFT_PERMISSION_BACKEND", secrets.token_hex(24))
    node.env.setdefault("RIFT_PERMISSION_BOT", secrets.token_hex(24))
    principal = """
      {name="server.lobby", token_env="RIFT_PERMISSION_BACKEND",
       publish={"rift.perms.command", "rift.perms.apply", "rift.perms.context"}},
      {name="automation", token_env="RIFT_PERMISSION_BOT", control=true,
       publish={"rift.perms.command", "rift.perms.apply"}},
    """
    senior = """senior = {permissions={
        ["rift.perms.user.permission.set"]=true, ["rift.perms.escalate"]=true,
        ["rift.perms.user.meta.set"]={value=true,contexts={["rift:zone"]="west pier"}}
    }}, """
    rules = RULES.replace("builder = {", senior + "builder = {").replace(
        '"default", "builder"', '"default", "builder", "senior"')
    rules = rules.replace("access = {", 'report_contexts = {"rift:zone"}, limits = { groups = 2048 }, access = {')
    return config(node, nodes, backend, bootstrap, rules).replace("principals = {", "principals = {" + principal)


async def at_revision(nodes, revision):
    for node in nodes:
        # A peer installing an image must fail permission reads closed
        # until it has applied the full commit and renewed its lease.
        await eventually(console(node).metrics, lambda m: m["rift_permissions_ready"] == 1
                         and m["rift_permissions_revision"] == revision, timeout=20)


async def edits(nodes, leader):
    one, two = [node for node in nodes if node is not leader]
    action = f"perms user {ID} promote ranks"
    replies = await asyncio.gather(*(asyncio.to_thread(node.command, action) for node in (one, two)))
    assert set(replies) == {f"Updated permissions at revision {n}." for n in (2, 3)}, replies
    await at_revision(nodes, 3)
    for node in nodes:
        assert node.command(f"perms compiled {ID}")["primary_group"] == "senior"

    scoped = {"op": "set_node", "subject": {"user": ID}, "node": {
        "kind": "meta", "key": "full", "value": "a" * 1024, "contexts": {"rift:zone": ["north shore", "south"]}}}
    batch = {"op": "batch", "changes": [node_change("built.http"), scoped]}
    first = api(one, "apply", {"change": batch, "if_revision": 3})
    assert first["revision"] == 4 and first["changed"] and not first["queued"], first
    await at_revision(nodes, 4)
    api(two, "apply", {"change": node_change("stale.http"), "if_revision": 3}, status=409)
    denied = {"change": node_change("denied.bus")}
    async with two.client("RIFT_PERMISSION_BACKEND") as server:
        await service(server, "rift.perms.apply", denied, ok=False)
        await service(server, "rift.perms.apply", {**denied, "actor_uuid": ID}, ok=False)
    async with two.client("RIFT_PERMISSION_BOT") as bot:
        reply = await service(bot, "rift.perms.command", {"args": ["user", ID, "permission", "set", "built.bot"]})
        assert reply["accepted"] and reply["revision"] == 5, reply
        answer = await service(bot, "rift.perms.apply", {"change": node_change("built.bus"), "if_revision": 5})
        assert answer["revision"] == 6 and not answer["queued"], answer
        await service(bot, "rift.perms.apply", {"change": node_change("stale.bus"), "if_revision": 5}, ok=False)
    await at_revision(nodes, 6)
    for node in nodes:
        assert all(node.command(f"perms check {ID} {key}").endswith(" = true")
                   for key in ("built.http", "built.bot", "built.bus"))
        assert all(node.command(f"perms check {ID} {key}").endswith(" = undefined")
                   for key in ("stale.http", "denied.bus", "stale.bus"))
    # A reload cannot hide an existing runtime grant.
    original = one.config.read_text()
    conflict = 'users = { ["%s"] = { permissions = { ["built.http"] = false } } },' % ID
    one.config.write_text(original.replace("permissions = {\n    groups", "permissions = {\n    " + conflict + "\n    groups"))
    one.command("reload", ok=False)
    one.config.write_text(original)
    assert api(one, "revision")["revision"] == 6
    player = Player(two.game, "Builder", 774)
    try:
        assert not player.kicked and player.where() == "lobby"
        player.command("perms user Builder permission set built.player")
        result = player.message()
        assert b"Updated permissions at revision 7." in result, result
        await at_revision(nodes, 7)
        assert leader.command(f"perms check {ID} built.player").endswith(" = true")
        # Neither the player nor the leader is on the proxy receiving
        # the request. The backend must prove the live player session.
        await eventually(lambda: one.command("cluster players"),
                         lambda rows: any(row["name"] == "Builder" for row in rows))
        async with one.client("RIFT_PERMISSION_BACKEND") as server:
            meta = {"op": "set_node", "subject": {"user": ID},
                    "node": {"kind": "meta", "key": "remote", "value": "confirmed"}}
            request = {"actor_uuid": ID, "change": {"op": "batch", "changes": [node_change("built.backend"), meta]}}
            await service(server, "rift.perms.apply", request, ok=False)
            # Only the last value in a proof larger than 64 KiB grants
            # the metadata verb. The report goes to the socket owner.
            values = [f"sector {i:03d} " + "x" * 245 for i in range(255)] + ["west pier"]
            report = {"uuid": ID, "contexts": {"rift:zone": values}}
            assert await service(server, "rift.perms.context", report)
            answer = await service(server, "rift.perms.apply", request)
            assert answer["revision"] == 8 and not answer["queued"], answer
        await at_revision(nodes, 8)
        assert leader.command(f"perms check {ID} built.backend").endswith(" = true")
        assert leader.command(f"perms meta {ID}")["meta"]["remote"] == "confirmed"
    finally:
        player.close()
    await eventually(lambda: one.command("cluster players"), lambda rows: not rows)
    async with one.client("RIFT_PERMISSION_BACKEND") as server:
        await service(server, "rift.perms.apply", {"actor_uuid": ID, **denied}, ok=False)
    assert api(one, "revision")["revision"] == 8


async def import_image(nodes, writer, document, revision):
    """Import once, following the advice in an unconfirmed reply.

    Installing this image can outlast an election timeout on a starved
    host. The writer then reports that the outcome is unknown. Consult the
    committed revision before sending it again, so it never applies twice.
    """
    for last in (False, False, False, True):
        try:
            return api(writer, "import", document, timeout=30)
        except AssertionError as error:
            if last or error.args[0][2] != 503:
                raise
        for node in nodes:
            await ready(node)
        await asyncio.sleep(1)
        if api(writer, "revision")["revision"] == revision:
            return None


async def large_image(nodes, leader, backend):
    async def check_grant(node, uid, key):
        # Installing or auditing this image on another voter can outlast
        # the quorum lease observed by at_revision. Retry only the explicit
        # availability refusal. An incorrect permission must fail immediately.
        client = console(node)
        unavailable = "Replicated permissions are unavailable until this proxy has a current quorum."
        reply = await eventually(lambda: client.request(f"perms check {uid} {key}", success=None),
                                 lambda r: r.get("error") != unavailable)
        assert reply.get("ok") and reply["message"].endswith(" = true"), reply

    # The UUID and key entropy force multiple 512 KiB forwarding frames
    # and multiple 1 MiB Raft log entries even with image compression.
    rng = random.Random(1902)
    grants = {rng.randbytes(16).hex(): "build." + rng.randbytes(64).hex() for _ in range(17000)}
    imported = {"groups": {f"g{n}": {} for n in range(2045)},
                "users": {uid: {"nodes": [{"key": key}]} for uid, key in grants.items()}}
    document = json.dumps(imported, separators=(",", ":")).encode()
    assert len(gzip.compress(document, compresslevel=1)) > 1024 * 1024
    writer = next(n for n in nodes if n is not leader)
    revision = api(writer, "revision")["revision"] + 1
    # Allow for compression, forwarding, and several durable commits before
    # the follower can acknowledge this multi-megabyte import.
    result = await import_image(nodes, writer, document, revision)
    if result:
        assert result["revision"] == revision and not result["queued"], result
        assert result["users"] == len(grants) + 1 and result["nodes"] == len(grants), result
        assert result["groups"] == 2048, result
    await at_revision(nodes, revision)
    event, = api(writer, f"audit?since={revision - 1}")["events"]
    assert len(event["ops"]) >= len(grants) and not event.get("ops_truncated")
    assert not result or len(event["ops"]) == result["ops"]
    assert set(grants) <= set(event["changed"]) and not event.get("subjects_truncated")
    writer.command("perms group overflow create", ok=False)
    assert api(writer, "revision")["revision"] == revision
    # Recover the multi-entry image from a durable checkpoint and confirm
    # that the first and last imported subjects still resolve.
    writer.stop()
    writer.start(source(writer, nodes, backend, False))
    await ready(writer)
    await at_revision(nodes, revision)
    assert api(writer, f"audit?since={revision - 1}")["events"] == [event]
    for node in nodes:
        for uid in (next(iter(grants)), next(reversed(grants))):
            await check_grant(node, uid, grants[uid])
        await check_grant(node, ID, "built.bot")
        profile = api(node, f"users/{ID}/compiled?rift%3Azone=north+shore&rift%3Azone=south")
        assert profile["meta"]["meta"]["full"] == "a" * 1024
        assert "full" not in api(node, f"users/{ID}/compiled?rift%3Azone=south")["meta"]["meta"]
    # Reconciliation must also fit multiple chunks and leave the large
    # runtime layer intact, even if encoding takes longer than one lease.
    # Reading the complete audit can itself take a lease on a busy host.
    await at_revision([writer], revision)
    writer.config.write_text(writer.config.read_text().replace("chat.read", "chat.rebased"))
    for last in (False, False, False, True):
        try:
            writer.command("reload")
            break
        except AssertionError as error:
            if last or b"requires a current cluster quorum" not in error.args[0][2]:
                raise
            await ready(writer)
            await asyncio.sleep(1)
    await at_revision(nodes, revision + 1)
    sample = next(iter(grants))
    for node in nodes:
        await check_grant(node, ID, "chat.rebased")
        await check_grant(node, sample, grants[sample])


async def history_catchup(nodes, backend):
    *voters, late = nodes
    live = {n.name: "voter" for n in voters}

    def member(node, bootstrap):
        return history_source(node, nodes, backend, learners=[late], bootstrap=bootstrap)

    def history(node):
        return api(node, "audit?since=0&limit=1000")

    for node in voters:
        node.start(member(node, True))
    leader = await converge(voters, live)
    first, other = (n for n in voters if n is not leader)
    leader.command("perms group spare create")
    changes = [node_change(f"earlier.{i}", subject={"group": "spare"}) for i in range(50)]
    api(leader, "apply", {"change": {"op": "batch", "changes": changes}})
    await at_revision(voters, 3)
    earlier = history(first)
    assert len(earlier["events"][-1]["ops"]) == len(changes)
    first.stop()
    # Hold the staging path with an unrelated file. A failed transfer must
    # preserve the valid prefix and the later commits, even across a restart.
    blocked = first.root / f"state-{first.name}" / "permissions.audit.1"
    blocked.write_bytes(b"occupied")
    for weight in range(1, 134):
        assert f"revision {weight + 3}." in leader.command(f"perms group spare setweight {weight}")
    rng = random.Random(27329)
    imported = {"groups": {f"g{n}": {"nodes": [
        {"key": "history." + rng.randbytes(102).hex()} for _ in range(1750)]} for n in range(2)}}
    before_import = leader.metrics()["rift_cluster_raft_applied"]
    reply = api(leader, "import", imported, timeout=30)
    await at_revision([leader, other], 137)
    await eventually(leader.metrics, lambda m: m["rift_cluster_raft_compacted"] > before_import)
    original = history(leader)
    assert len(original["events"][-1]["ops"]) == reply["ops"] == 3502
    assert len(original["events"]) == 136 and original["events"][:2] == earlier["events"]
    archive = leader.root / f"state-{leader.name}" / "permissions.audit"
    assert archive.stat().st_size > 2 * 128 * 1024
    # Both the returning voter and an empty learner install a checkpoint.
    # The compressed audit spans several pulls outside the Raft image.
    first.start(member(first, False))
    late.start(member(late, True))
    await at_revision([first, late], 137)
    partial = history(first)
    assert partial["history_pending"] and partial["events"][:2] == earlier["events"]
    changes = [node_change(f"new.{i}", subject={"group": "spare"}) for i in range(80)]
    api(leader, "apply", {"change": {"op": "batch", "changes": changes}})
    await at_revision(nodes, 138)
    complete = history(leader)
    assert complete["events"][:-1] == original["events"]
    first.stop()
    first.start(member(first, False))
    await at_revision([first], 138)
    partial = history(first)
    assert partial["history_pending"] and partial["events"][-1] == complete["events"][-1]
    assert blocked.read_bytes() == b"occupied"
    blocked.unlink()
    for node in (first, late):
        await eventually(lambda n=node: history(n) == complete, bool, timeout=30, interval=.25)
        node.stop()
        node.start(member(node, False))
        await at_revision([node], 138)
        assert history(node) == complete
    backup = first.root / "caught-up.rift"
    assert first.command("cluster backup caught-up.rift")["bytes"] == backup.stat().st_size
    for node in nodes:
        shutdown(node)
    # Both offline recovery and a portable backup must select the
    # published generation, even when the previous file still exists.
    recover(first, "recovered", "recovered", True)
    for group in ("recovered", "restored"):
        first.env["RIFT_CLUSTER_TOKEN"] = secrets.token_hex(24)
        fresh = history_source(first, [first], backend, storage="temporary", group=group, bootstrap=False)
        fresh = fresh.replace('storage_path = "temporary"', f'storage_path = "{group}"')
        first.config.write_text(fresh)
        if group == "restored":
            restore(first, backup, group, True)
        first.start(fresh)
        await converge([first], {first.name: "voter"})
        assert history(first) == complete
        shutdown(first)
    print("Passed checkpoint permission history, late learner, interrupted transfer, restarts and backup recovery.")


async def run(nodes, backend):
    for node in nodes:
        node.start(source(node, nodes, backend, True))
    for node in nodes:
        await ready(node)
        # This policy explicitly permits more groups than a legacy peer.
        await eventually(lambda: node.command("cluster")["state"]["features"], lambda mask: mask & 128)
    leader = await elect(nodes)
    await edits(nodes, leader)
    print("Passed identical concurrent promotions, conditional HTTP and authenticated bus writes.")
    await large_image(nodes, leader, backend)
    print("Passed 2048 groups, 17000 imported users and segmented permission snapshot recovery.")


def shared_rules(nodes):
    return deployment_source(nodes, 97).replace("configuration = true", "configuration = true, permissions = true").replace(
        "return {", "return {" + RULES, 1)


async def policy_order(nodes):
    # Build identical maps in opposite insertion orders. Fresh founders
    # must agree on both the evaluated configuration and the grant image.
    program = """
local groups, grants = {}, {}
local names = {"red", "blue", "green", "black", "yellow", "builder"}
for i = 1, #names do
    local name = names[rift.peer == "alpha" and i or #names + 1 - i]
    groups[name] = {permissions = {["test." .. name] = true}}
    grants["default." .. name] = true
end
groups.default = {permissions = grants}
return {
  permissions = {groups = groups, tracks = {ranks = {"default", "green", "builder"}}},
"""
    original = deployment_source(nodes, 97).replace("configuration = true", "configuration = true, permissions = true")
    original = original.replace("return {", program, 1)
    start(nodes, original)
    for node in nodes:
        await ready(node)
    await applied(nodes, original, 97)
    await at_revision(nodes, 1)
    leader = await elect(nodes)
    writer = next(n for n in nodes if n is not leader)
    different = original.replace('["test." .. name] = true', '["test." .. name] = rift.peer == "alpha"')
    assert "permissions" in str(edit(writer, different, 400))
    swapped = original.replace('"green", "builder"', 'rift.peer == "alpha" and "green" or "builder", '
                               'rift.peer == "alpha" and "builder" or "green"')
    assert "permissions" in str(edit(writer, swapped, 400))
    await applied(nodes, original, 97)
    await at_revision(nodes, 1)
    writer.command(f"perms user {ID} promote ranks")
    await at_revision(nodes, 2)
    for node in nodes:
        assert node.command(f"perms compiled {ID}")["primary_group"] == "green"
    print("Passed equal Lua maps, mismatched grant rejection and ordered tracks.")

    # Pin a former default explicitly. Even though a legacy peer would
    # encode both policies identically, the new policy is a real change.
    for node in nodes:
        await eventually(lambda: node.command("cluster")["state"]["features"], lambda mask: mask & 128)
    pinned = original.replace("permissions = {groups = groups", "permissions = {limits = {contexts = 32}, groups = groups")
    assert edit(writer, pinned)["applied"]
    await applied(nodes, pinned, 97)
    await at_revision(nodes, 3)
    pairs = " ".join(f"tag={i}" for i in range(33))
    grant = f"perms user {ID} permission set test.scope true {pairs}"
    writer.command(grant, ok=False)
    await at_revision(nodes, 3)
    assert edit(writer, original)["applied"]
    await applied(nodes, original, 97)
    await at_revision(nodes, 4)
    writer.command(grant)
    await at_revision(nodes, 5)
    for node in nodes:
        assert node.command(f"perms check {ID} test.scope {pairs}").endswith(" = true")
    print("Passed explicit legacy limits and restoring expanded defaults.")


async def deployment(nodes):
    initial = shared_rules(nodes)
    start(nodes, initial)
    for node in nodes:
        await ready(node)
    await applied(nodes, initial, 97)
    leader = await elect(nodes)
    editor = next(n for n in nodes if n is not leader)
    editor.command(f"perms user {ID} permission set durable.runtime")
    await at_revision(nodes, 2)
    updated = initial.replace("chat.read", "chat.changed").replace(
        "permissions = {\n    groups", 'permissions = {\n    report_contexts = { "region" }, limits = { user_nodes = 1 },\n    groups')
    assert edit(editor, updated)["applied"]
    await applied(nodes, updated, 97)
    await at_revision(nodes, 3)
    for node in nodes:
        assert node.command(f"perms check {ID} durable.runtime").endswith(" = true")
        assert node.command(f"perms check {ID} chat.changed").endswith(" = true")
        node.command(f"perms user {ID} permission set exceeds.limit", ok=False)
    # Leave a follower on the previous deployment and checkpoint. Its
    # local grants must not supersede the newer committed policy at boot.
    node = next(n for n in nodes if n is not editor and n is not leader)
    node.stop()
    for survivor in (leader, editor):
        await eventually(lambda: survivor.command("cluster"),
                         lambda c: c["state"]["ready"] and not next(
                             p for p in c["peers"] if p["name"] == node.name)["connected"])
    # The peer route can disappear before the two survivors have
    # renewed quorum with each other at the committed policy revision.
    await at_revision([leader, editor], 3)
    assert edit(editor, initial)["applied"]
    await applied([leader, editor], initial, 97)
    await at_revision([leader, editor], 4)
    assert node.config.read_text() == updated
    launch(node)
    await ready(node)
    await applied(nodes, initial, 97)
    await at_revision(nodes, 4)
    assert node.command(f"perms check {ID} chat.read").endswith(" = true")
    assert node.command(f"perms check {ID} durable.runtime").endswith(" = true")
    print("Passed replicated Lua grant replacement, lowered limits and rollback.")
    rolling = updated.replace("chat.changed", "chat.rolled").replace(
        f"game = {node.game},", f"game = {addresses(1)[0]},")
    assert edit(editor, rolling, 202)["pending_restart"]
    for member in nodes:
        report = await eventually(lambda: member.command("cluster configuration"), lambda c: c["pending_restart"])
        assert report["pending_permissions"] and not report["failed"], report
        assert member.command(f"perms check {ID} chat.read").endswith(" = true")
        assert member.command(f"perms check {ID} chat.rolled").endswith(" = undefined")
    # A rejected deployment must not release the reserved policy. This
    # edit parses on each host, then fails the shared-content comparison.
    relaxed = rolling.replace("user_nodes = 1", "user_nodes = 2")
    different = relaxed.replace('["chat.rolled"] = true', '["chat.rolled"] = rift.peer == "alpha"')
    editor.config.write_text(different)
    assert "permissions" in str(editor.command("reload", ok=False))
    editor.config.write_text(rolling)
    for member in nodes:
        member.command(f"perms user {ID} permission set second.runtime", ok=False)
    await at_revision(nodes, 4)
    # A superseding deployment replaces the reservation. Compatible
    # runtime writes must remain available before the first restart.
    editor.config.write_text(relaxed)
    result = editor.command("reload", ok=False)  # HTTP 202
    assert result["ok"] and result["pending_restart"], result
    for member in nodes:
        await eventually(lambda: member.command("cluster configuration"),
                         lambda c: c["pending_restart"] and c["revision"] == fingerprint(relaxed))
    editor.command(f"perms user {ID} permission set second.runtime")
    await at_revision(nodes, 5)
    leader = await elect(nodes)
    survivors = [member for member in nodes if member is not leader]
    leader.stop()
    successor = await elect(survivors, leader.name)
    await at_revision(survivors, 5)
    for member in survivors:
        member.command(f"perms user {ID} permission set exceeds.limit", ok=False)
    launch(leader)
    await ready(leader)
    waiting = await eventually(lambda: leader.command("cluster configuration"),
                               lambda c: c["installed"] == c["index"] and c["pending_permissions"])
    assert not waiting["ready"] and not waiting["failed"] and not waiting["pending_restart"], waiting
    leader.command(f"perms user {ID} permission set exceeds.limit", ok=False)
    for member in [n for n in survivors if n is not successor] + [successor]:
        member.stop()
        launch(member)
        await ready(member)
    await at_revision(nodes, 6)
    await applied(nodes, relaxed, 97)
    # The last peer to restart must be able to submit a new deployment
    # immediately after catch-up, without replaying the permission policy.
    next_source = relaxed.replace("max_players = 97", "max_players = 98")
    assert edit(successor, next_source)["applied"]
    await applied(nodes, next_source, 98)
    await at_revision(nodes, 6)
    for member in nodes:
        assert not member.command("cluster configuration")["pending_permissions"]
        assert member.command(f"perms check {ID} chat.rolled").endswith(" = true")
        assert member.command(f"perms check {ID} chat.read").endswith(" = undefined")
        assert member.command(f"perms check {ID} durable.runtime").endswith(" = true")
        assert member.command(f"perms check {ID} second.runtime").endswith(" = true")
        assert member.command(f"perms check {ID} exceeds.limit").endswith(" = undefined")
    print("Passed staged grant reservations, superseding deployments, leader change and rolling restart.")


async def seed(nodes, sql):
    node, = nodes
    node.env["RIFT_PEER"] = node.name
    target = shared_rules(nodes).replace('require("initial_" .. rift.peer)', "false")
    before = target.split("  cluster = {")[0] + "}\n"
    if sql:
        db = 'database = {backend="sqlite", file="standalone.db", permissions='
        target = target.replace("return {", "return {\n  " + db + "false},", 1)
        before = before.replace("return {", "return {\n  " + db + "true},", 1)
    else:
        before = before.replace("permissions = {\n    groups",
                                'permissions = {file="standalone.json",\n    groups')
    node.start(before)
    node.command(f"perms user {ID} permission set seed.runtime")
    node.command("perms group spare create")
    changes = [node_change(f"seed.batch.{i}", subject={"group": "spare"}) for i in range(150)]
    api(node, "apply", {"change": {"op": "batch", "changes": changes}})
    history = api(node, "audit?since=0&limit=1000")
    assert len(history["events"][-1]["ops"]) == len(changes)
    expected = node.command("perms")
    node.stop()
    node.config.write_text(target)
    args = ["cluster", "init", node.config]
    destination = node.root / ("state-" + node.name)
    if sql:
        old = node.root / "standalone.db"
        with closing(sqlite3.connect(old)) as db:
            data, = db.execute("SELECT payload FROM rift_state WHERE slot=2").fetchone()
            db.execute("UPDATE rift_state SET payload=? WHERE slot=2", (b"{}",))
            db.commit()
            invoke(node, *args, success=False)
            assert not destination.exists()
            db.execute("UPDATE rift_state SET payload=? WHERE slot=2", (data,))
            db.commit()
    else:
        old = node.root / "standalone.json"
        data = old.read_bytes()
        args.append("--permission-store")
        invoke(node, *args, "missing.json", success=False)
        bad = node.root / "invalid.json"
        bad.write_text("{}")
        invoke(node, *args, bad, success=False)
        assert not destination.exists()
        args.append(old)
        archive = node.root / "standalone.json.audit"
        original = archive.read_bytes()
        archive.write_bytes(original[:-1])
        invoke(node, *args, success=False)
        assert not destination.exists()
        archive.write_bytes(original)
    invoke(node, *args)
    assert (destination / "raft.state").stat().st_size
    if sql:
        with closing(sqlite3.connect(old)) as db:
            assert db.execute("SELECT payload FROM rift_state WHERE slot=2").fetchone() == (data,)
    else:
        assert old.read_bytes() == data
        old.unlink()
        archive.unlink()
    launch(node)
    await ready(node)
    await applied(nodes, target, 97)
    actual = node.command("perms")
    for field in ("revision", "changes", "groups", "tracks", "access", "users"):
        assert actual[field] == expected[field], (field, actual[field], expected[field])
    assert api(node, "audit?since=0&limit=1000") == history
    assert node.command(f"perms check {ID} seed.runtime").endswith(" = true")
    assert node.command(f"perms check {ID} chat.read").endswith(" = true")
    node.command(f"perms user {ID} permission set after.seed")
    if not sql:
        for weight in range(1, 134):
            node.command(f"perms group spare setweight {weight}")
    extended = api(node, "audit?since=0&limit=1000")
    assert extended["events"][:len(history["events"])] == history["events"]
    assert len(extended["events"]) == len(history["events"]) + (1 if sql else 134)
    node.stop()
    launch(node)
    await ready(node)
    assert api(node, "audit?since=0&limit=1000") == extended
    assert node.command(f"perms check {ID} after.seed").endswith(" = true")
    print(f"Passed {'SQLite' if sql else 'file'} permission migration, validation and restart.")


def main():
    binary = binary_argument()
    backend = Backend("lobby")
    try:
        with network(binary, ["alpha", "bravo", "charlie"]) as nodes:
            asyncio.run(asyncio.wait_for(run(nodes, backend), 120))
        with network(binary, ["alpha", "bravo", "charlie", "delta"]) as nodes:
            asyncio.run(asyncio.wait_for(history_catchup(nodes, backend), 120))
    finally:
        backend.close()
    with network(binary, ["alpha", "bravo"]) as nodes:
        asyncio.run(asyncio.wait_for(policy_order(nodes), 45))
    with network(binary, ["alpha", "bravo", "charlie"]) as nodes:
        asyncio.run(asyncio.wait_for(deployment(nodes), 90))
    for sql in (False, True):
        with network(binary, ["alpha"]) as nodes:
            asyncio.run(asyncio.wait_for(seed(nodes, sql), 60))


if __name__ == "__main__":
    main()
