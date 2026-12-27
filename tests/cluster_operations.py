"""Exercise rolling restarts, fenced admission leases, portable exports and slot churn."""

import asyncio
import io
import json
import os
import secrets
import signal
import socket
import subprocess
import time
from types import SimpleNamespace

from bus_gyr import (
    BIG,
    HOST,
    OK,
    ack,
    addresses,
    binary_argument,
    consumer,
    fetch,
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
    wait_value,
)
from minecraft import Client, login_start, read_varint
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
    assert "Queued" in leader.command(f"perms user {offline('Staff')} permission set rift.max-players.bypass")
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


async def highest_target(nodes, lobby):
    # Backend numbers in a replicated admission are one-based. Keep the
    # highest backend distinct from "no target" even on the last proxy.
    seed, remote = nodes
    games = Backend("games")
    clients = []
    try:
        routes = ", ".join(f'b{i} = "{HOST}:{games.port}"' for i in range(255))
        caps = ", ".join(f"b{i} = 1" for i in range(255))
        used = {port for n in nodes for port in (n.bus, n.peer)}
        ports = [p for p in addresses(29 + len(used), socket.SOCK_DGRAM) if p not in used][:29]
        dormant = [SimpleNamespace(name=f"learner{i}", peer=port) for i, port in enumerate(ports)]
        for node in nodes:
            src = config(node, [*nodes, *dormant], lobby, learners=dormant)
            node.start(src.replace("backends = {", f"backends = {{ {routes}, ").replace(
                "return {", "return { fallback = false, queue = { capacity = { lobby = 3, " + caps +
                " }, max_waiting = 5 },", 1))
        await converge(nodes, {n.name: "voter" for n in nodes})
        assert seed.command("cluster")["slot"] == 1 and remote.command("cluster")["slot"] == 31
        targets = [e["name"] for e in seed.command("status")["backends"]]
        assert len(targets) == 256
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
    print("ok: the 256th backend retains reservations and queue positions across proxies 1 and 31")


async def expiry(nodes, lobby):
    games = Backend("games")

    def options(n, initial):
        return queued_source(n, nodes, lobby, games, initial).replace(
            "queues = true,", 'peer_timeout_ms = 2600, partition_message = "Lost majority", queues = true,')

    for node in nodes:
        node.start(options(node, True))
    leader = await queues_ready(nodes)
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
    assert "Queued" in leader.command(f"perms user {offline('Backup')} permission set test.restored")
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


async def recycle(nodes, backend, former, slot):
    seed, old, new = nodes
    capacity = seed.command("cluster members")["slots"]
    assert capacity == 31
    ports = addresses(capacity - 2, socket.SOCK_DGRAM)
    for i, port in enumerate(ports, 3):
        edit(seed, f"add slot{i} {HOST}:{port}")
        await eventually(lambda: members(seed), lambda r, expected=i: len(r) == expected)
    new.peer = old.peer
    edit(seed, f"add {new.name} {HOST}:{new.peer}")
    rows = await eventually(lambda: members(seed), lambda r: new.name in r)
    assert rows[old.name]["slot"] == rows[new.name]["slot"] == slot and rows[new.name]["id"] == capacity + 1
    old.start(former.replace("bootstrap = true", "bootstrap = false"))
    await asyncio.sleep(.65)
    closed_ports(old)
    assert not old.command("cluster")["state"]["ready"]
    old.stop()
    aliases = [f"slot{i}" for i in range(3, capacity + 1)]
    routes = ", ".join(f'{name} = "{HOST}:{port}"' for name, port in zip(aliases, ports, strict=True))
    order = [new.name, seed.name] if slot == 1 else [seed.name, new.name]
    slots = ", ".join(f'"{name}"' for name in [*order, *aliases])
    founders = '"old", "seed"' if slot == 1 else '"seed"'
    src = config(new, [seed], backend, additions=[new])
    src = src.replace("peers = { ", f"peers = {{ {routes}, ").replace(
        'join = {"new"}', f'founders = {{{founders}}}, slots = {{{slots}}}')
    new.start(src)
    roles = {seed.name: "voter", new.name: "learner"}
    await converge([seed, new], roles)
    await wait_value([new], "before-churn")
    edit(seed, f"promote {new.name}")
    roles[new.name] = "voter"
    await converge([seed, new], roles)
    return src, roles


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
    edit(seed, f"demote {old.name}")
    roles[old.name] = "learner"
    await converge([old, seed], roles)
    old.stop()
    edit(seed, f"remove {old.name}")
    await eventually(lambda: members(seed), lambda r: r[old.name]["role"] == "removed")
    # Keep compaction active while the remaining slots fill. A reclaimed
    # voter slot must wait for an image containing the new allocation.
    async with seed.client() as client:
        for i in range(5):
            payload = BIG + BIG[:-1] + bytes([i])
            assert (await send_one(client, store("game.job", payload)))[0] == 11
    src, roles = await recycle(nodes, backend, former, 1)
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
    seed, old, new = nodes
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
    src, roles = await recycle(nodes, backend, former, 2)
    edit(seed, f"demote {new.name}")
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
    current = "slot3"
    for serial in range(seed.command("cluster members")["allocations"] + 1, 256):
        name = f"learner{serial}"
        edit(seed, f"replace {current} {name} --fenced")
        await eventually(lambda: seed.command("cluster members"),
                         lambda r, expected=serial: r["allocations"] == expected, interval=.01)
        current = name
    seed.command(f"cluster replace {current} extra --fenced", ok=False)
    assert seed.metrics()["rift_cluster_allocations_left"] == 0
    seed.stop()
    seed.start(original.replace("bootstrap = true", "bootstrap = false"))
    await converge([seed], {seed.name: "voter"})
    rows = members(seed)
    assert len(rows) == 255 and rows[current]["id"] == 255 and rows[current]["slot"] == 3
    assert rows["old"]["role"] == "removed"
    await wait_value([seed], "before-churn")
    print("ok: 255 durable logical identities, fenced slot reuse, voter promotion and restart")


def main():
    binary = binary_argument()
    backend = Backend("lobby", session_seconds=150)
    try:
        for run, names in ((capacity, ("alpha", "bravo", "charlie")),
                           (highest_target, ("alpha", "zulu")),
                           (expiry, ("alpha", "bravo", "charlie")),
                           (rolling, ("alpha", "bravo", "charlie")),
                           (portable, ("alpha", "bravo", "charlie", "fresh")),
                           (retired_voter, ("seed", "old", "new")),
                           (churn, ("seed", "old", "new"))):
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
