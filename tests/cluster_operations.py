"""Exercise rolling restarts, fenced admission leases, portable exports and permanent identities."""

import asyncio
import io
import json
import os
import secrets
import signal
import subprocess
import time
from types import SimpleNamespace

from bus_gyr import (
    BIG,
    HOST,
    OK,
    ack,
    binary_argument,
    consumer,
    fetch,
    high_slot_members,
    network,
    read_frame,
    send_one,
    store,
    subscribe,
    unpack_message,
)
from cluster_gyr import active_claims, eventually, queued_source, queues_ready
from cluster_membership import (
    closed_ports,
    config,
    converge,
    crash,
    edit,
    marker,
    members,
    recover,
    wait_value,
)
from minecraft import Client, PROTOCOLS, login_start, read_varint
from network_gyr import world
from proxy import Backend, Player, offline


def setup(node, nodes, backend, *, bootstrap=True):
    return config(node, nodes, backend, bootstrap=bootstrap).replace(
        "claims = true,", f'public_address = "{HOST}:{node.game}", max_players = 2,')


async def capacity(nodes, backend):
    original = setup(nodes[0], nodes, backend)
    for invalid in ("max_players = 0", "max_players = 100000001", "max_players = 1.5",
                    "peer_timeout_ms = 1999", "partition_grace_ms = -1", 'partition_message = " "'):
        nodes[0].check(original.replace("max_players = 2", invalid), False)
    nodes[0].check(original.replace(f'public_address = "{HOST}:{nodes[0].game}"', 'public_address = "bad"'), False)
    for node in nodes:
        node.start(setup(node, nodes, backend))
    leader = await active_claims(nodes, 0)
    assert leader.command("cluster")["max_players"] == 2
    assert leader.metrics()["rift_cluster_max_players"] == 2
    assert "Updated permissions at revision" in leader.command(f"perms user {offline('Staff')} permission set rift.max-players.bypass")
    for node in nodes:
        await eventually(lambda n=node: n.command("perms"), lambda p: p["revision"] == 2)
    arrivals = await asyncio.gather(*(asyncio.to_thread(Player, n.game, "Race" + n.name, 767) for n in nodes))
    try:
        assert sum(p.kicked is None for p in arrivals) == 2, [p.kicked for p in arrivals]
        assert b"full" in next(p.kicked for p in arrivals if p.kicked)
        await active_claims(nodes, 2)
        staff = Player(nodes[-1].game, "Staff", 767)
        arrivals.append(staff)
        assert not staff.kicked, staff.kicked
        await active_claims(nodes, 3)
        staff.echo(b"not counted twice")
        duplicate = Player(nodes[0].game, "sTAFF", 767)
        arrivals.append(duplicate)
        assert duplicate.kicked and b"already" in duplicate.kicked, duplicate.kicked
    finally:
        for p in arrivals:
            p.close()
    await active_claims(nodes, 0)
    print("ok: concurrent global admission limit, permission bypass and duplicate protection")


async def control_capacity(nodes, backend):
    seed, fresh = nodes
    names = ["lobby", *(f"b{i}" for i in range(1, 512))]
    routes = ", ".join(f'{name} = "{HOST}:{backend.port}"' for name in names[1:])

    def source(node, **kwargs):
        return config(node, [node], backend, **kwargs).replace("backends = {", f"backends = {{ {routes},", 1)

    async def commit(commands):
        for i in range(0, len(commands), 32):
            batch = commands[i:i + 32]
            for command, _ in batch:
                assert seed.command("cluster " + command)["queued"]
            await eventually(lambda: seed.command("cluster get " + batch[-1][1]), lambda r: r["value"] == "on")

    seed.start(source(seed))
    await converge([seed], {seed.name: "voter"})
    await commit([(f"set key{i} on", f"key{i}") for i in range(128)])
    seed.command("cluster set overflow on", ok=False)
    await commit([(f"cordon {name}", f"control.cordon.{name}") for name in names])
    await commit([("maintenance on", "control.maintenance")])
    state = seed.command("cluster state")
    assert len(state) == 128 + 512 + 1 and set(state.values()) == {"on"}
    archive = seed.root / "controls.rift"
    seed.command(f"cluster backup {archive}")
    seed.stop()

    # Exercise both portable decoding and the new cluster's first checkpoint.
    restored = source(fresh, group="rebuilt", bootstrap=False, storage="temporary").replace(
        'storage_path = "temporary"', 'storage_path = "restored"')
    fresh.config.write_text(restored)
    restore(fresh, archive, fresh.root / "restored", "rebuilt", True)
    fresh.start(restored)
    await converge([fresh], {fresh.name: "voter"})
    assert fresh.command("cluster state") == state
    status = fresh.command("status")
    assert status["maintenance"] and len(status["backends"]) == 512
    assert all(row["operator_draining"] for row in status["backends"])
    fresh.command("cluster uncordon b511")
    await eventually(lambda: fresh.command("cluster get control.cordon.b511"), lambda r: r["value"] == "off")
    print("ok: 128 shared values, 512 drains and maintenance survive portable recovery")


async def highest_target(nodes, lobby):
    # Backend numbers in a replicated admission are one-based. Keep the
    # highest backend distinct from "no target" even on the last proxy.
    seed, middle, remote = nodes
    games = Backend("games")
    clients, sources = [], []
    roles = {n.name: "voter" for n in nodes}
    voters = [1, 128, 255]
    try:
        routes = ", ".join(f'b{i} = "{HOST}:{games.port}"' for i in range(511))
        caps = ", ".join(f"b{i} = 1" for i in range(511))
        dormant = high_slot_members(nodes)[:-len(nodes)]
        for i, peer in zip((i for i in range(2, 255) if i != 128), dormant, strict=True):
            peer.name = f"peer{i:03}".ljust(64, "_")
        # Cross all four 64-bit words, including both sides of word boundaries.
        witness_ids = {64, 65, 127, 129, 192, 193, 254}
        witnesses = [n for n in dormant if int(n.name[4:7]) in witness_ids]
        hook = """
rift.on("event", function(e)
    if e.subject == "rift.events.cluster" and #e.payload_json > 16000 then
        print("wide-membership-" .. #e.payload_json)
    end
end)
"""
        for node in nodes:
            src = config(node, [*nodes, *dormant], lobby, learners=dormant, witnesses=witnesses)
            src = src.replace("claims = true", f'public_address = "{HOST}:{node.game}", claims = true')
            sources.append(hook + src.replace("backends = {", f"backends = {{ {routes}, ").replace(
                "return {", "return { fallback = false, queue = { capacity = { lobby = 3, " + caps +
                " }, max_waiting = 5 },", 1))
            node.start(sources[-1])
        leader = await converge(nodes, roles)
        assert [node.command("cluster")["id"] for node in nodes] == voters
        state = seed.command("cluster")["state"]
        assert state["voters"] == voters and not state["outgoing_voters"]
        assert seed.metrics()["rift_cluster_raft_learners"] == 252
        rows = members(seed)
        assert {r["id"] for r in rows.values() if r["witness"]} == witness_ids
        leader.command(f"cluster add extra {HOST}:1", ok=False)
        if leader is not remote:
            edit(leader, f"transfer-leader {remote.name}")
            await converge(nodes, roles, leader=remote)
        targets = [e["name"] for e in seed.command("status")["backends"]]
        assert len(targets) == 512
        destination = targets[-1]
        assert destination != "lobby"
        holder = Player(seed.game, "Holder", 767)
        clients.append(holder)
        waiter = Player(remote.game, "Waiter", 767)
        clients.append(waiter)
        await queues_ready(nodes, 2)
        holder.command(f"server {destination}")
        holder.moved()
        assert holder.where() == "games"
        waiter.command(f"queue {destination}")
        assert b"position" in waiter.message()
        await queues_ready(nodes, 2, 1)
        holder.close()
        clients.remove(holder)
        waiter.moved()
        assert waiter.where() == "games"
        await queues_ready(nodes, 1)
    finally:
        for p in clients:
            p.close()
        games.close()
    await active_claims(nodes, 0)
    edit(remote, f"demote {middle.name} --force")
    roles[middle.name] = "learner"
    await converge(nodes, roles, leader=remote)
    assert middle.command("cluster")["state"]["voters"] == [1, 255]
    edit(remote, f"promote {middle.name}")
    roles[middle.name] = "voter"
    await converge(nodes, roles, leader=remote)
    async with seed.client() as client:
        reader, writer = await subscribe(client, "rift.events.cluster")
        edit(remote, f"remove {dormant[-1].name}")
        while True:
            subject, _, body = unpack_message(await read_frame(reader))
            assert subject == b"rift.events.cluster"
            change = json.loads(body)
            if change["event"] == "membership" and len(change["learners"]) == 251:
                break
        assert len(body) > 16000
        assert change["voters"] == [node.name for node in nodes]
        assert change["learners"] == [node.name for node in dormant[:-1]]
        await eventually(seed.log.read_text, lambda log: f"wide-membership-{len(body)}" in log)
        writer.write_eof()
    marker(remote, "high-voter")
    await wait_value(nodes, "high-voter")
    crash(remote)
    next_leader = await converge(nodes[:2], {n.name: "voter" for n in nodes[:2]})
    marker(next_leader, "after-loss")
    await wait_value(nodes[:2], "after-loss")
    remote.start(sources[-1].replace("bootstrap = true", "bootstrap = false"))
    await converge(nodes, roles)
    await wait_value(nodes, "after-loss")
    rows = members(remote)
    assert rows[dormant[-1].name]["role"] == "removed" and rows[dormant[-1].name]["witness"]
    # Nonleader advertisements can be older in a large mesh. Draining
    # must immediately ask again before redirecting the first player.
    await eventually(lambda: remote.command("cluster"),
                     lambda s: sum(p["accepts_transfers"] for p in s["peers"]) == 2)
    remaining = Player(remote.game, "HighRoll", 767)
    try:
        remaining.echo(b"last member")
        middle.command("maintenance on")
        remote.process.terminate()
        assert transfer_target(remaining.client) == seed.game
        assert remote.process.wait(timeout=10) == 0
    finally:
        remaining.close()
        middle.command("maintenance off")
    remote.stop()
    await active_claims(nodes[:2], 0)
    print("ok: voters 1, 128 and 255, 252 learners, 512th backend, Lua and bus events, failover and handoff")


async def expiry(nodes, lobby):
    games = Backend("games")

    def options(n, initial):
        return queued_source(n, nodes, lobby, games, initial).replace(
            "queues = true,", 'peer_timeout_ms = 2600, partition_message = "Lost majority", queues = true,')

    for node in nodes:
        node.start(options(node, True))
    leader = await queues_ready(nodes)
    limits = leader.command("cluster")
    assert limits["partition_grace_ms"] == 60000 and limits["effective_partition_grace_ms"] == 650
    assert limits["owner_expiry_ms"] == 2600
    paused, other = (n for n in nodes if n is not leader)
    holder = Player(leader.game, "Holder", 767)
    holder.command("server games")
    holder.moved()
    waiting = Player(paused.game, "Waiting", 767)
    waiting.command("queue games")
    assert b"position" in waiting.message()
    await queues_ready(nodes, 2, 1)
    next_up = Player(other.game, "NextUp", 767)
    next_up.command("queue games")
    assert b"position" in next_up.message()
    await queues_ready(nodes, 3, 2)
    clients = [holder, waiting, next_up]
    stopped = False
    try:
        os.kill(paused.process.pid, signal.SIGSTOP)
        stopped = True
        started = time.monotonic()
        await asyncio.sleep(.6)
        assert leader.command("cluster")["claims"]["active"] == 3
        await queues_ready([leader, other], 2, 1)
        assert time.monotonic() - started > 1.5
        await active_claims([leader, other], 2)
        assert leader.metrics()["rift_cluster_expirations_total"] >= 1
        holder.close()
        clients.remove(holder)
        next_up.moved()
        assert next_up.where() == "games"
        await queues_ready([leader, other], 1)
        takeover = Player(other.game, "Waiting", 767)
        clients.append(takeover)
        assert not takeover.kicked, takeover.kicked
        os.kill(paused.process.pid, signal.SIGCONT)
        stopped = False
        packet, data = waiting.client.receive()
        assert packet == waiting.ids["disconnect"] and b"Lost majority" in data, (packet, data)
        await active_claims(nodes, 2)
        takeover.echo(b"survived the old owner reconnecting")
        # Kill a live owner with a committed reservation. Expiry must also
        # work without the old process returning to register its new epoch.
        crash(other)
        await queues_ready([leader, paused])
        await active_claims([leader, paused], 0)
        retry = Player(paused.game, "Waiting", 767)
        clients.append(retry)
        assert not retry.kicked, retry.kicked
        other.start(options(other, False))
        await active_claims(nodes, 1)
        await queues_ready(nodes, 1)
        # A running minority must fence its own clients and cannot export
        # a stale snapshot. A new majority then reopens admission.
        retry.echo(b"before quorum loss")
        crash(leader)
        crash(other)
        packet, data = retry.client.receive()
        assert packet == retry.ids["disconnect"] and b"Lost majority" in data, (packet, data)
        assert paused.metrics()["rift_cluster_partitioned"] == 1
        denied = Player(paused.game, "Isolated", 767)
        clients.append(denied)
        assert denied.kicked and b"Lost majority" in denied.kicked, denied.kicked
        dest = paused.root / "isolated.rift"
        paused.command(f"cluster backup {dest}", ok=False)
        assert not dest.exists()
        for n in (leader, other):
            n.start(options(n, False))
        await active_claims(nodes, 0)
        returned = Player(paused.game, "Waiting", 767)
        clients.append(returned)
        assert not returned.kicked, returned.kicked
        returned.echo(b"after quorum recovery")
    finally:
        if stopped:
            os.kill(paused.process.pid, signal.SIGCONT)
        for p in clients:
            p.close()
        games.close()
    print("ok: paused and dead owners, lease fencing, queue and claim expiry, automatic recovery")


def transfer_target(client, expected=0x73):
    packet, data = client.receive()
    assert packet == expected, (packet, data)
    body = io.BytesIO(data)
    host = body.read(read_varint(body)).decode()
    port = read_varint(body)
    assert host == HOST and not body.read()
    return port


def reconnect(port, name):
    with Client(port, 3, 767) as c:
        c.send(0, login_start(name, offline(name), 767))
        packet, body = c.receive()
        if packet == 3:
            c.threshold = read_varint(io.BytesIO(body))
            packet, body = c.receive()
        assert packet == 2, (packet, body)
        c.send(3)
        while c.receive()[0] != 3:
            pass
        c.send(3)
        assert c.receive() == (PROTOCOLS[767]["join"], world(767, 42)[0])
        c.send(0x7E)
        assert c.receive() == (0x7E, b"lobby")


async def rolling(nodes, backend):
    def options(n, initial):
        return setup(n, nodes, backend, bootstrap=initial).replace("max_players = 2", "max_players = 5")

    for n in nodes:
        n.start(options(n, True))
    leader = await active_claims(nodes, 0)
    survivors = [n for n in nodes if n is not leader]
    await eventually(lambda: leader.command("cluster"), lambda s: all(p["accepts_transfers"] for p in s["peers"]))
    players = [Player(leader.game, name, 767) for name in ("One", "Two")]
    players.append(Player(leader.game, "Legacy", 765))
    try:
        for p in players:
            p.echo(b"ready to drain")
        await active_claims(nodes, 3)
        edit(survivors[0], f"leave {leader.name}")
        first, second = [transfer_target(p.client) for p in players[:2]]
        assert {first, second} == {n.game for n in survivors}, (first, second)
        packet, body = players[2].client.receive()
        assert packet == players[2].ids["disconnect"] and b"restarting" in body
        reconnect(first, "One")
        assert leader.process.wait(timeout=10) == 0
    finally:
        for p in players:
            p.close()
    leader.stop()
    await active_claims(survivors, 0)
    leader.start(options(leader, False))
    await active_claims(nodes, 0)
    await eventually(lambda: leader.command("cluster"), lambda s: all(p["accepts_transfers"] for p in s["peers"]))
    modern = Player(leader.game, "Signal", 767)
    try:
        modern.echo(b"in play")
        # Leave one client waiting to acknowledge Finish Configuration.
        # Its Transfer id differs from that of a client already in play.
        with Client(leader.game, 2, 767) as joining:
            joining.send(0, login_start("Joining", offline("Joining"), 767))
            packet, body = joining.receive()
            if packet == 3:
                joining.threshold = read_varint(io.BytesIO(body))
                packet, body = joining.receive()
            assert packet == 2, (packet, body)
            joining.send(3)
            while joining.receive()[0] != 3:
                pass
            leader.process.terminate()
            actual = transfer_target(modern.client), transfer_target(joining, 0x0B)
            assert set(actual) == {n.game for n in survivors}, actual
            assert leader.process.wait(timeout=10) == 0
    finally:
        modern.close()
    leader.stop()
    await active_claims(survivors, 0)
    short_drain = options(leader, False).replace("cluster = {", "shutdown_timeout_ms = 1600, cluster = {")
    leader.start(short_drain)
    await active_claims(nodes, 0)
    await eventually(lambda: leader.command("cluster"), lambda s: all(p["accepts_transfers"] for p in s["peers"]))
    remaining = Player(leader.game, "Remaining", 767)
    try:
        remaining.echo(b"one survivor")
        # A stale pre-drain advertisement is not permission to redirect.
        # A connected peer in maintenance cannot block the healthy one.
        survivors[0].command("maintenance on")
        leader.process.terminate()
        assert transfer_target(remaining.client) == survivors[1].game
        assert leader.process.wait(timeout=10) == 0
    finally:
        remaining.close()
        survivors[0].command("maintenance off")
    leader.stop()
    await active_claims(survivors, 0)
    leader.start(short_drain)
    await active_claims(nodes, 0)
    stranded = Player(leader.game, "Stranded", 767)
    try:
        stranded.echo(b"no available targets")
        for n in survivors:
            n.command("maintenance on")
        leader.process.terminate()
        packet, body = stranded.client.receive()
        assert packet == stranded.ids["disconnect"] and b"restarting" in body, (packet, body)
        assert leader.process.wait(timeout=10) == 0
    finally:
        stranded.close()
    print("ok: peer leave and SIGTERM transfer eligible clients, redirect login and preserve voter identity")


def restore(node, archive, dest, group, success):
    result = subprocess.run([node.binary, "cluster", "restore", node.config, archive, dest, group],
                            cwd=node.root, env=node.env, capture_output=True, timeout=20, check=False)
    assert (result.returncode == 0) == success, (result.stdout, result.stderr)
    assert node.env["RIFT_CLUSTER_TOKEN"].encode() not in result.stdout + result.stderr


async def portable(nodes, backend):
    seed, second, third, target = nodes
    live = [seed, second, third]
    for node in live:
        node.start(setup(node, live, backend))
    leader = await active_claims(live, 0)
    follower = next(n for n in live if n is not leader)
    marker(leader, "portable")
    # Force a multi-block export and an external checkpoint on restore.
    blocks = [BIG + BIG[:-1] + bytes([i]) for i in range(5)]
    async with leader.client() as c:
        assert (await send_one(c, store("game.job", b"archive")))[0] == 11
        assert await send_one(c, consumer(pending=1)) == OK
        assert await fetch(c) == [(1, 1, b"archive")]
        for payload in blocks:
            assert (await send_one(c, store("game.job", payload)))[0] == 11
    assert "Updated permissions at revision" in leader.command(f"perms user {offline('Backup')} permission set test.restored")
    await eventually(lambda: leader.command("perms"), lambda p: p["revision"] == 2)
    p = Player(leader.game, "Backup", 767)
    archive = seed.root / "portable.rift"
    try:
        assert not p.kicked
        result = await asyncio.to_thread(
            subprocess.run, [follower.binary, "admin", "--address", f"{HOST}:{follower.admin}",
                             "cluster", "backup", archive.name], cwd=seed.root, env=follower.env,
            capture_output=True, check=True, timeout=20)
        info = json.loads(result.stdout)
        assert info["ok"] and info["applied"] > 0 and info["bytes"] == archive.stat().st_size
        assert info["bytes"] > 5 * 1024 * 1024
        assert archive.stat().st_mode & 0o777 == 0o600
        data = archive.read_bytes()
        assert follower.env["RIFT_CLUSTER_TOKEN"].encode() not in data
        follower.command(f"cluster backup {archive}", ok=False)
        assert archive.read_bytes() == data
        link = seed.root / "existing-link"
        link.symlink_to("missing-target")
        follower.command(f"cluster backup {link}", ok=False)
        assert link.is_symlink() and not link.exists()
        marker(leader, "after-export")
        await wait_value(live, "after-export")
    finally:
        p.close()
    for node in live:
        node.stop()
    # Restore with a new peer name, token, storage path and singleton
    # roster. No surviving disks, old credentials or live leases are used.
    target.env["RIFT_CLUSTER_TOKEN"] = secrets.token_hex(24)
    fresh = config(target, [target], backend, storage="temporary", group="new", bootstrap=False)
    fresh = fresh.replace('storage_path = "temporary"', 'storage_path = "restored"')
    target.config.write_text(fresh)
    dest = target.root / "restored"
    corrupt = target.root / "broken.rift"
    corrupt.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    restore(target, corrupt, dest, "new", False)
    corrupt.write_bytes(data[:64])
    restore(target, corrupt, dest, "new", False)
    restore(target, archive, dest, "membership", False)
    target.config.write_text(fresh.replace('subjects = {"game.>"}', 'subjects = {"other.>"}'))
    restore(target, archive, dest, "new", False)
    target.config.write_text(fresh.replace("permissions = true", "permissions = false"))
    restore(target, archive, dest, "new", False)
    assert not dest.exists()
    target.config.write_text(fresh)
    restore(target, archive, dest, "new", True)
    assert list(dest.glob("raft.blob.*"))
    restore(target, archive, dest, "new", False)
    target.start(fresh)
    await converge([target], {target.name: "voter"})
    await wait_value([target], "portable")
    assert target.command("perms")["revision"] == 2
    assert target.command("cluster")["claims"]["active"] == 0
    assert list(members(target)) == [target.name]
    async with target.client() as c:
        assert await fetch(c) == [(1, 2, b"archive")]
        assert await send_one(c, ack(1)) == OK
        for i, payload in enumerate(blocks, 2):
            assert await fetch(c) == [(i, 1, payload)]
            assert await send_one(c, ack(i)) == OK
    restored = Player(target.game, "Backup", 767)
    assert not restored.kicked
    restored.close()
    target.stop()
    target.start(fresh)
    await active_claims([target], 0)
    await wait_value([target], "portable")
    print("ok: live follower export, no overwrite, corruption checks, independent bootstrap, durable data")


async def reuse_address(nodes, backend, former, founding):
    seed, old, new = nodes[:3]
    new.peer = old.peer
    edit(seed, f"add {new.name} {HOST}:{new.peer}")
    rows = await eventually(lambda: members(seed), lambda r: new.name in r)
    assert rows[old.name]["role"] == "removed" and rows[old.name]["slot"] == (1 if founding else 2)
    assert rows[new.name]["id"] == rows[new.name]["slot"] == 3
    old.start(former.replace("bootstrap = true", "bootstrap = false"))
    await asyncio.sleep(.65)
    closed_ports(old)
    assert not old.command("cluster")["state"]["ready"]
    old.stop()
    src = config(new, [old, seed] if founding else [seed], backend,
                 additions=[new] if founding else [old, new], retired=[old])
    new.start(src)
    roles = {seed.name: "voter", new.name: "learner"}
    await converge([seed, new], roles)
    await wait_value([new], "before-churn")
    edit(seed, f"promote {new.name}")
    roles[new.name] = "voter"
    await converge([seed, new], roles)
    return src, roles


async def fill_checkpoint(seed):
    async with seed.client() as client:
        for i in range(5):
            payload = BIG + BIG[:-1] + bytes([i])
            assert (await send_one(client, store("game.job", payload)))[0] == 11


async def retired_voter(nodes, backend):
    # The first occupant voted at birth. A joining replacement must still
    # start as a non-voter until it has installed the post-retirement log.
    seed, old, new = nodes
    original = config(seed, [old, seed], backend)
    former = config(old, [old, seed], backend)
    old.start(former)
    seed.start(original)
    roles = {old.name: "voter", seed.name: "voter"}
    current = await converge([old, seed], roles)
    if current is old:
        edit(old, f"transfer-leader {seed.name}")
        await converge([old, seed], roles, leader=seed)
    marker(seed, "before-churn")
    await wait_value([old, seed], "before-churn")
    edit(seed, f"demote {old.name} --force")
    roles[old.name] = "learner"
    await converge([old, seed], roles)
    old.stop()
    edit(seed, f"remove {old.name}")
    await eventually(lambda: members(seed), lambda r: r[old.name]["role"] == "removed")
    # Force a lagging replacement to install a large checkpoint before
    # becoming a voter, with the old voter permanently fenced.
    await fill_checkpoint(seed)
    src, roles = await reuse_address(nodes, backend, former, True)
    assert list((new.root / f"state-{new.name}").glob("raft.blob.*"))
    async with new.client() as client:
        assert await send_one(client, consumer(pending=1)) == OK
        assert await fetch(client) == [(1, 1, BIG + BIG[:-1] + b"\0")]
    new.stop()
    seed.stop()
    seed.start(original.replace("bootstrap = true", "bootstrap = false"))
    new.start(src.replace("bootstrap = true", "bootstrap = false"))
    await converge([seed, new], roles)
    await wait_value([seed, new], "before-churn")
    print("ok: retired founding voter, stale store refused, replacement promoted and restarted")


async def churn(nodes, backend):
    seed, old, new, last = nodes
    original = config(seed, [seed], backend)
    seed.start(original)
    await converge([seed], {seed.name: "voter"})
    # Polling the roster or status must not append an audit entry that
    # changes the log position a learner is required to match.
    before = seed.command("cluster")["state"]["applied"]
    seed.command("status")
    seed.command("cluster members")
    seed.command("cluster get missing")
    await asyncio.sleep(.2)
    assert seed.command("cluster")["state"]["applied"] == before
    marker(seed, "before-churn")
    async with seed.client() as client:
        reader, writer = await subscribe(client, "rift.events.cluster")

        async def change():
            subject, _, body = unpack_message(await read_frame(reader))
            assert subject == b"rift.events.cluster"
            return json.loads(body)

        edit(seed, f"add {old.name} {HOST}:{old.peer}")
        assert await change() == {"event": "peer_added", "name": old.name, "incarnation": 2}
        assert await change() == {"event": "membership", "voters": [seed.name], "learners": [old.name]}
        await eventually(lambda: members(seed), lambda r: old.name in r)
        former = config(old, [seed], backend, additions=[old])
        old.start(former)
        await converge([seed, old], {seed.name: "voter", old.name: "learner"})
        joined = await change()
        assert joined["event"] == "peer_joined" and joined["name"] == old.name and joined["incarnation"] > 0
        old.stop()
        edit(seed, f"remove {old.name}")
        assert await change() == {"event": "peer_removed", "name": old.name}
        assert await change() == {"event": "membership", "voters": [seed.name], "learners": []}
        await eventually(lambda: members(seed), lambda r: r[old.name]["role"] == "removed")
        writer.write_eof()
    src, roles = await reuse_address(nodes, backend, former, False)
    edit(seed, f"demote {new.name} --force")
    roles[new.name] = "learner"
    await converge([seed, new], roles)
    seed.command("reload")
    new.stop()
    seed.stop()
    seed.start(original.replace("bootstrap = true", "bootstrap = false"))
    await converge([seed], {seed.name: "voter"})
    new.start(src.replace("bootstrap = true", "bootstrap = false"))
    await converge([seed, new], roles)
    new.stop()
    await eventually(lambda: seed.command("cluster"),
                     lambda s: all(not p["inbound"] and not p["outbound"] for p in s["peers"]))
    current = new.name
    last.peer = old.peer
    aliases = [SimpleNamespace(name=f"learner{i}", peer=old.peer) for i in range(4, 255)]
    for serial, replacement in enumerate(aliases, 4):
        edit(seed, f"replace {current} {replacement.name} --fenced")
        await eventually(lambda: seed.command("cluster members"),
                         lambda r, expected=serial: r["allocations"] == expected, interval=.01)
        current = replacement.name
    # The final allocation forces a checkpoint that cannot fit inline.
    await fill_checkpoint(seed)
    edit(seed, f"replace {current} {last.name} --fenced")
    current = last.name
    await eventually(lambda: seed.command("cluster members"), lambda r: r["allocations"] == 255)
    seed.command(f"cluster replace {current} extra --fenced", ok=False)
    assert seed.metrics()["rift_cluster_allocations_left"] == 0
    seed.stop()
    rejoin = original.replace("bootstrap = true", "bootstrap = false")
    seed.start(rejoin)
    await converge([seed], {seed.name: "voter"})
    rows = members(seed)
    retired = [old, new, *aliases]
    assert len(rows) == 255 and rows[current]["id"] == rows[current]["slot"] == 255
    assert all(rows[node.name]["role"] == "removed" for node in retired)
    await wait_value([seed], "before-churn")
    src = config(last, [seed], backend, additions=[*retired, last], retired=retired)
    last.start(src)
    roles = {seed.name: "voter", last.name: "learner"}
    await converge([seed, last], roles)
    await wait_value([last], "before-churn")
    assert list((last.root / f"state-{last.name}").glob("raft.blob.*"))
    edit(seed, f"promote {last.name}")
    roles[last.name] = "voter"
    await converge([seed, last], roles)
    assert last.command("cluster")["state"]["voters"] == [1, 255]
    edit(seed, f"transfer-leader {last.name}")
    await converge([seed, last], roles, leader=last)
    marker(last, "highest")
    await wait_value([seed, last], "highest")
    last.stop()
    seed.stop()
    seed.start(rejoin)
    last.start(src.replace("bootstrap = true", "bootstrap = false"))
    leader = await converge([seed, last], roles)
    await wait_value([seed, last], "highest")
    rows = members(last)
    assert len(rows) == 255 and all(rows[n.name]["role"] == "removed" for n in retired)
    leader.command(f"cluster add extra {HOST}:1", ok=False)
    if leader is not seed:
        edit(leader, f"transfer-leader {seed.name}")
        await converge([seed, last], roles, leader=seed)
    # A follower at ID 255 must be able to submit a read barrier and
    # export without carrying 253 retired identities into the new group.
    archive = last.root / "high.rift"
    result = last.command(f"cluster backup {archive}")
    assert result["ok"] and result["bytes"] == archive.stat().st_size > 5 * 1024 * 1024
    last.stop()
    seed.stop()
    recover(last, "survivor", "survivor", True)
    for node, group in ((last, "survivor"), (old, "restored")):
        node.env["RIFT_CLUSTER_TOKEN"] = secrets.token_hex(24)
        fresh = config(node, [node], backend, group=group, storage=group, bootstrap=False)
        if group == "restored":
            dest = node.root / group
            dest.rmdir()
            node.config.write_text(fresh)
            restore(node, archive, dest, group, True)
        node.start(fresh)
        await converge([node], {node.name: "voter"})
        await wait_value([node], "highest")
        assert node.command("cluster")["state"]["voters"] == [1]
        assert list(members(node)) == [node.name]
        async with node.client() as client:
            assert await send_one(client, consumer(pending=1)) == OK
            for i in range(5):
                assert await fetch(client) == [(i + 1, 1, BIG + BIG[:-1] + bytes([i]))]
                assert await send_one(client, ack(i + 1)) == OK
        node.stop()
    print("ok: 255 permanent identities, high-ID promotion, transfer, restart, backup and survivor recovery")


def main():
    binary = binary_argument()
    backend = Backend("lobby", session_seconds=150)
    try:
        for run, names in ((capacity, ("alpha", "bravo", "charlie")),
                           (control_capacity, ("seed", "fresh")),
                           (highest_target, ("peer001", "peer128", "peer255")),
                           (expiry, ("alpha", "bravo", "charlie")),
                           (rolling, ("alpha", "bravo", "charlie")),
                           (portable, ("alpha", "bravo", "charlie", "fresh")),
                           (retired_voter, ("seed", "old", "new")),
                           (churn, ("seed", "old", "new", "last"))):
            with network(binary, names) as nodes:
                try:
                    asyncio.run(asyncio.wait_for(run(nodes, backend), 150))
                except BaseException:
                    for n in nodes:
                        if n.log.exists():
                            print(n.name, n.log.read_text()[-1600:])
                    raise
    finally:
        backend.close()


if __name__ == "__main__":
    main()
