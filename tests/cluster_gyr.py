#!/usr/bin/env python3
"""Exercise live QUIC federation and on-disk Raft with three real Rift processes.

    python -m pip install aioquic==1.2.0
    python tests/cluster_gyr.py --binary ./rift

No shared database, credentials, fixed ports or pre-existing server required.
"""
import asyncio
from contextlib import AsyncExitStack
import json
import re
import secrets
import subprocess
import time
import threading

from bus_gyr import (BIG, CLUSTER_MEMBERS, HOST, binary_argument, echo_config, high_slot_members,
                     network, publish, read_frame, request, service, subscribe, unpack_message)
from minecraft import ROOT, client_settings
from proxy import Backend, Player, offline


async def eventually(call, predicate, timeout=12, *, interval=.05):
    until = time.monotonic() + timeout
    value = None
    while time.monotonic() < until:
        value = call()
        if predicate(value):
            return value
        await asyncio.sleep(interval)
    raise AssertionError(f"condition not met, last value {value!r}")


def source(node, nodes, backend, bootstrap):
    peers = ", ".join(f'{other.name} = "{HOST}:{other.peer}"' for other in nodes if other is not node)
    store = f"state-{node.name}"
    (node.root / store).mkdir(exist_ok=True)
    cluster = f'''
  cluster = {{
    peer = "{node.name}", group = "test", listen = "{HOST}:{node.peer}",
    peers = {{ {peers} }},
    certificate = "{node.name}.pem", private_key = "{node.name}.key", ca = "ca.pem",
    storage_path = "{store}", bootstrap = {str(bootstrap).lower()},
  }},'''
    if node is nodes[-1]:
        return echo_config(node, "remote:", cluster=cluster, backend=backend.port)
    return node.source(cluster=cluster, backend=backend.port)


def directory_source(node, nodes, backend, bootstrap):
    node.env.setdefault("RIFT_LOBBY", secrets.token_hex(24))
    node.env.setdefault("RIFT_OTHER", secrets.token_hex(24))
    identity = """
      {name="server.lobby", preset="backend", token_env="RIFT_LOBBY"},
      {name="server.other", preset="backend", token_env="RIFT_OTHER"},
    """
    rules = """
    permissions = {
        report_contexts = {"region"},
        users = { ["%s"] = { permissions = {
            ["rift.perms.check"] = {value=true,contexts={region="spawn"}},
            ["rift.perms.group.create"] = {value=true,contexts={region="spawn"}},
            ["chat.read"] = true,
        }, meta = {
            ["rift.visible-to"] = {value="staff.see",contexts={region="spawn"}},
        }} },
    },
    """ % offline("PlayerA")
    cfg = source(node, nodes, backend, bootstrap).replace("principals = {", "principals = {" + identity)
    return cfg.replace("backends = {", rules + f'backends = {{ other = "{HOST}:{backend.port}",')


async def backend_actions(bravo, p, row, events):
    actor = row["uuid"]
    connection = {"connection_id": row["connection_id"]}
    check = {"line": f"check {actor} chat.read", "actor_uuid": actor}
    context = {"uuid": actor, "contexts": {"region": "Spawn"}}
    create = {"actor_uuid": actor, "change": {"op": "create_group", "name": "remotechange"}}
    async with bravo.client("RIFT_LOBBY") as client, bravo.client("RIFT_OTHER") as other:
        async def visibility(expected):
            notice = json.loads(unpack_message(await asyncio.wait_for(read_frame(events), 4))[2])
            assert notice["event"] == "visibility" and notice["visible_to"] == expected, notice
            until = time.monotonic() + 4
            while True:
                result = await service(client, "rift.network.player", connection)
                if result and result["visible_to"] == expected:
                    assert result["listed"] == (expected is None)
                    return
                assert time.monotonic() < until, result
                await asyncio.sleep(.025)

        assert not (await service(client, "rift.perms.command", check))["accepted"]
        await service(client, "rift.perms.apply", create, ok=False)
        await service(other, "rift.perms.context", context, ok=False)
        await service(other, "rift.perms.command", check, ok=False)
        await service(other, "rift.network.connect", dict(connection, server="lobby"), ok=False)
        await service(client, "rift.perms.context", dict(context, contexts={"bad": "value"}), ok=False)
        assert await service(client, "rift.perms.context", context)
        await visibility("staff.see")
        result = await service(client, "rift.perms.command", check)
        assert result["accepted"] and result["text"].endswith(" = true"), result
        assert (await service(client, "rift.perms.apply", create))["changed"]
        assert await service(client, "rift.perms.context", dict(context, contexts={}))
        await visibility(None)
        assert not (await service(client, "rift.perms.command", check))["accepted"]
        await publish(client, "rift.perms.context", json.dumps(context).encode())
        await visibility("staff.see")
        assert (await service(client, "rift.perms.command", check))["accepted"]
        assert await service(client, "rift.network.connect", dict(connection, server="other"))
        p.moved()
        assert p.where() == "lobby"
        notice = json.loads(unpack_message(await read_frame(events))[2])
        assert notice["event"] == "switch" and notice["server"] == "other" and notice["previous"] == "lobby"
        await visibility(None)
        await eventually(lambda: bravo.command("cluster players"), lambda x: x and x[0]["server"] == "other")
        await service(client, "rift.perms.context", context, ok=False)
        await service(client, "rift.perms.command", check, ok=False)
        await service(client, "rift.network.connect", dict(connection, server="lobby"), ok=False)
        assert not (await service(other, "rift.perms.command", check))["accepted"]



async def ready(node):
    return await eventually(lambda: node.command("cluster"),
                            lambda s: s["state"]["ready"] and all(p["connected"] for p in s["peers"]))


async def federation(nodes):
    async with AsyncExitStack() as stack:
        left, middle, right = [await stack.enter_async_context(node.client()) for node in nodes]
        for data in (b"round trip", b"with\0binary\xff"):
            assert unpack_message(await request(left, "game.echo", data))[2] == b"remote:plugin:" + data
        local, keep = await subscribe(middle, "game.local", local=True)
        a, ha = await subscribe(middle, "game.work.*", "shared")
        b, hb = await subscribe(right, "game.work.>", "shared")
        large, hl = await subscribe(middle, "game.large")
        # Wait until both peers' interest snapshots have arrived. This
        # independent test message cannot change the worker sequence.
        await eventually(lambda: nodes[0].command("bus publish game.large ready"),
                         lambda status: status["delivered"] == 1)
        assert unpack_message(await read_frame(large))[2] == b"ready"
        await publish(left, "game.large", BIG)
        assert unpack_message(await read_frame(large))[2] == BIG
        await publish(left, "game.local", b"must stay remote")
        await publish(middle, "game.local", b"local")
        assert unpack_message(await read_frame(local))[2] == b"local"
        for i in range(10):
            await publish(left, "game.work.unit", bytes([i]))
        results = []
        for _ in range(5):
            for reader in (a, b):
                results.append(unpack_message(await read_frame(reader))[2])
        assert sorted(results) == [bytes([i]) for i in range(10)], results
        for writer in (keep, ha, hb, hl):
            writer.write_eof()


async def directory(nodes):
    alpha, bravo, _ = nodes
    async with bravo.client() as client, bravo.client("RIFT_LOBBY") as backend:
        events, hold = await subscribe(client, "rift.events.players")
        compiled = f"rift.perms.update.{offline('PlayerA').hex}"
        pushes, updates = await subscribe(backend, compiled)
        await asyncio.sleep(.2)
        p = Player(alpha.game, "PlayerA", 767)
        try:
            assert p.kicked is None and p.where() == "lobby"
            subject, _, body = unpack_message(await read_frame(events))
            assert subject == b"rift.events.players" and json.loads(body)["name"] == "PlayerA"
            assert json.loads(body)["connection_id"] > 0 and json.loads(body)["visible_to"] is None
            event, _, snapshot = unpack_message(await asyncio.wait_for(read_frame(pushes), 3))
            assert event == compiled.encode() and json.loads(snapshot)["uuid"] == offline("PlayerA").hex
            p.client.send(10, client_settings(767).replace(b"en_us", b"fr_ca"))
            assert p.where() == "lobby"
            remote = await eventually(lambda: bravo.command("cluster players"), lambda x: len(x) == 1)
            assert remote[0]["name"] == "PlayerA" and remote[0]["server"] == "lobby", remote
            assert bravo.command("cluster")["players"] == 1
            assert bravo.command("cluster")["remote_players"] == 1
            assert bravo.command("cluster players 0 1") == remote
            assert bravo.command("cluster players 1") == []
            for args in ("0 0", "0 4097", "-1", "4294967296", "0 2 extra"):
                bravo.command("cluster players " + args, ok=False)
            for query, code, expected in (
                ("", 200, remote), ("?limit=1&offset=0", 200, remote), ("?offset=1", 200, []),
                ("?limit=0", 400, None), ("?limit=4097", 400, None), ("?offset=x", 400, None),
                ("?offset=1&offset=2", 400, None), ("?start=1", 400, None),
            ):
                conn = bravo.admin_client()
                try:
                    conn.request("GET", "/api/cluster/players" + query, headers={
                        "Authorization": "Bearer " + bravo.env["RIFT_ADMIN_TOKEN"], "Connection": "close"})
                    response = conn.getresponse()
                    body = response.read()
                    assert response.status == code, (query, response.status, body)
                    if code == 200:
                        assert json.loads(body) == expected
                finally:
                    conn.close()
            result = subprocess.run([bravo.binary, "admin", "--address", f"{HOST}:{bravo.admin}",
                                     "cluster", "players", "0", "1"], env=bravo.env, cwd=bravo.root,
                                    check=True, capture_output=True, timeout=5)
            assert json.loads(result.stdout) == remote
            duplicate = Player(bravo.game, "PlayerA", 767)
            try:
                assert duplicate.kicked is not None
            finally:
                duplicate.close()
            async with bravo.client("RIFT_TEST_SERVICE") as operator:
                page = {"command": "players", "args": ["0", "1"]}
                assert await service(operator, "rift.control.cluster", page) == remote
                assert await service(operator, "rift.control.cluster", dict(page, args=["1"])) == []
                await service(operator, "rift.control.cluster", dict(page, args=["-1"]), ok=False)
                assert await service(operator, "rift.players.list", {"offset": 1}) == []
                assert (await service(operator, "rift.control.status", {"offset": 1}))["connections"] == []
                compact = remote[0]["uuid"].replace("-", "")
                row = await service(operator, "rift.network.player", {"player": compact})
                assert row["name"] == "PlayerA" and row["peer"] == "alpha"
                assert await service(operator, "rift.players.message", {"target": compact, "text": "from-bus"})
                assert b"from-bus" in p.message()
                target = {"connection_id": row["connection_id"]}
                until = time.monotonic() + 4
                while (await service(operator, "rift.network.player", target))["locale"] != "fr_ca":
                    assert time.monotonic() < until
                    await asyncio.sleep(.025)
                assert await service(operator, "rift.players.action-bar-json", dict(target, text={"text":"Remote"}))
                bar = p.message()
                assert b"Remote" in bar and bar[-1] == 1
                assert await service(operator, "rift.players.broadcast", {"text":"scoped", "server":"LOBBY"}) == 1
                assert b"scoped" in p.message()
                assert (await service(operator, "rift.control.status"))["connections"][0]["connection_id"] == row["connection_id"]
                await backend_actions(bravo, p, row, events)
            assert bravo.command("cluster message PlayerA hello-across-peers")["queued"]
            assert b"hello-across-peers" in p.message()
            assert bravo.command(f"cluster kick {remote[0]['uuid']} goodbye")["queued"]
            packet, data = p.client.receive()
            assert packet == p.ids["disconnect"] and b"goodbye" in data
        finally:
            p.close()
        assert json.loads(unpack_message(await read_frame(events))[2])["event"] == "leave"
        await eventually(lambda: bravo.command("cluster players"), lambda x: not x)
        hold.write_eof()
        updates.write_eof()


async def replicated_state(nodes, backend):
    status = await ready(nodes[0])
    leader = next(n for n in nodes if n.name == status["state"]["leader"])
    followers = [n for n in nodes if n is not leader]
    assert followers[0].command("cluster maintenance on")["queued"]
    for node in nodes:
        await eventually(lambda: node.command("status"), lambda s: s["maintenance"])
    followers[0].command("reload")
    assert followers[0].command("status")["maintenance"]
    assert followers[1].command("cluster maintenance off")["queued"]
    assert followers[0].command("cluster set greeting hello World")["queued"]
    for node in nodes:
        await eventually(lambda: node.command("cluster get greeting"), lambda s: s["value"] == "hello World")
        await eventually(lambda: node.command("status"), lambda s: not s["maintenance"])
    leader.stop()
    status = await eventually(lambda: followers[0].command("cluster"),
                              lambda x: x["state"]["ready"] and x["state"]["leader"] != leader.name)
    writer = next(n for n in followers if n.name == status["state"]["leader"])
    # Force compaction while one peer is unreachable.
    for i in range(70):
        assert writer.command(f"cluster set greeting revision-{i}")["queued"]
        if i % 10 == 9:
            await eventually(lambda: writer.command("cluster get greeting"),
                             lambda s: s["value"] == f"revision-{i}")
    for node in followers:
        await eventually(lambda: node.command("cluster get greeting"), lambda s: s["value"] == "revision-69")
    lag = f'rift_cluster_replication_lag{{peer="{leader.name}"}}'
    link = f'rift_cluster_peer_up{{peer="{leader.name}",role="voter"}}'
    metrics = await eventually(writer.metrics, lambda m: m.get(lag, 0) > 0 and m.get(link) == 0)
    samples = metrics["rift_cluster_proposal_seconds_count"]
    assert samples > 0 and samples == metrics['rift_cluster_proposal_seconds_bucket{le="+Inf"}']
    assert metrics['rift_cluster_operations_total{kind="kv",outcome="ok"}'] > 0
    assert metrics["rift_cluster_commit_index"] >= metrics["rift_cluster_raft_applied"]
    assert metrics["rift_cluster_lease"] == 1
    leader.start(directory_source(leader, nodes, backend, False))
    await ready(leader)
    await eventually(lambda: leader.command("cluster get greeting"), lambda s: s["value"] == "revision-69")
    await eventually(writer.metrics, lambda m: m.get(lag) == 0 and m.get(link) == 1)
    assert leader.command("cluster delete greeting")["queued"]
    for node in nodes:
        await eventually(lambda: node.command("cluster get greeting"), lambda s: s["value"] is None)
        assert "greeting" not in node.command("cluster state")


async def test(nodes, backend):
    for node in nodes:
        cfg = directory_source(node, nodes, backend, True)
        node.check(cfg, True)
        node.check(cfg.replace('ca = "ca.pem"', 'ca = "missing.pem"'), False)
    first, second, isolated = nodes
    for node in (first, second):
        node.start(directory_source(node, nodes, backend, True))
    # A certificate signed by the correct CA alone is insufficient.
    correct = isolated.env["RIFT_CLUSTER_TOKEN"]
    isolated.env["RIFT_CLUSTER_TOKEN"] = secrets.token_hex(24)
    isolated.start(directory_source(isolated, nodes, backend, True))
    await eventually(lambda: first.command("cluster"), lambda s: s["state"]["leader"])
    assert not any(p["connected"] for p in isolated.command("cluster")["peers"])
    isolated.stop()
    isolated.env["RIFT_CLUSTER_TOKEN"] = correct
    isolated.start(directory_source(isolated, nodes, backend, False))
    for node in nodes:
        await ready(node)
    await federation(nodes)
    await directory(nodes)
    await replicated_state(nodes, backend)
    assert not backend.errors, backend.errors


def claim_source(node, nodes, backend, bootstrap):
    cfg = source(node, nodes, backend, bootstrap)
    return cfg.replace("storage_path =", "claims = true, storage_path =")


async def coordinated(nodes, section, **expected):
    # A follower can still report a recent quorum just after its leader
    # exited. Wait for the surviving members to commit in the same term
    # and agree on a live leader before issuing the next admission.
    live = {node.name for node in nodes}

    def converged(states):
        state = states[0]["state"]
        return state["leader"] in live and all(
            s["state"]["leader"] == state["leader"] and s["state"]["term"] == state["term"]
            and s["state"]["ready"] and s[section]["ready"]
            and all(s[section][key] == value for key, value in expected.items()) for s in states)

    states = await eventually(lambda: [node.command("cluster") for node in nodes], converged)
    return next(node for node in nodes if node.name == states[0]["state"]["leader"])


async def active_claims(nodes, expected):
    return await coordinated(nodes, "claims", active=expected)


async def claims(nodes, backend):
    # This deployment has no backend limits. Race three logins with different
    # offline UUIDs for one case-insensitive name, including all 16 characters.
    for node in nodes:
        cfg = claim_source(node, nodes, backend, True)
        node.start(cfg)
    await active_claims(nodes, 0)
    name = "AbcD0123_testXYZ"
    spellings = (name, name.lower(), name.upper())
    barrier = threading.Barrier(3)

    def arrive(i):
        barrier.wait(timeout=5)
        return Player(nodes[i].game, spellings[i], 767)

    arrivals = await asyncio.gather(*(asyncio.to_thread(arrive, i) for i in range(3)))
    try:
        winners = [i for i in range(3) if arrivals[i].kicked is None]
        assert len(winners) == 1, [p.kicked for p in arrivals]
        owner = nodes[winners[0]]
        others = [n for n in nodes if n is not owner]
        await active_claims(nodes, 1)
        assert others[0].metrics()["rift_cluster_claims_active"] == 1
        # The last character participates in the identity. Accepted sessions
        # need no queue ticket or capacity reservation to retain their claim.
        other = Player(others[0].game, name[:-1] + "9", 767)
        try:
            assert other.kicked is None
            await active_claims(nodes, 2)
        finally:
            other.close()
        await active_claims(nodes, 1)

        owner.process.kill()
        owner.process.wait(timeout=5)
        owner.process = None
        await eventually(lambda: others[0].command("cluster"),
                         lambda s: not all(p["connected"] for p in s["peers"]) and
                         s["players"] == 0 and s["state"]["leader"] != owner.name)
        await active_claims(others, 1)
        # With the live player directory empty, only the committed claim can
        # prevent another connection while the old process may be isolated.
        conflict = Player(others[0].game, name, 767)
        try:
            assert conflict.kicked and b"already" in conflict.kicked, conflict.kicked
        finally:
            conflict.close()
        # A previous store cannot be freshly bootstrapped or silently
        # reopened for another group. Both failures preserve its data.
        original = claim_source(owner, nodes, backend, False)
        for rejected in (claim_source(owner, nodes, backend, True),
                         original.replace('group = "test"', 'group = "other"')):
            owner.config.write_text(rejected)
            result = subprocess.run([owner.binary, "--config", owner.config], env=owner.env, cwd=owner.root,
                                    capture_output=True, timeout=7)
            assert result.returncode != 0 and b"cannot start state storage" in result.stderr, result.stderr
        owner.start(original)
        departing = await active_claims(nodes, 0)
        replacement = Player(departing.game, name, 767)
        try:
            assert replacement.kicked is None
            await active_claims(nodes, 1)
            # A normal drain commits the last departure before exiting.
            # The other two members can admit the name after the election
            # without waiting for the old owner to come back online.
            departing.command("shutdown")
        finally:
            replacement.close()
        code = await asyncio.to_thread(departing.process.wait, timeout=8)
        assert code == 0, (code, departing.log.read_text())
        departing.process = None
        survivors = [node for node in nodes if node is not departing]
        await active_claims(survivors, 0)
        fresh = Player(survivors[0].game, name, 767)
        try:
            assert fresh.kicked is None, fresh.kicked
            await active_claims(survivors, 1)
        finally:
            fresh.close()
        await active_claims(survivors, 0)
        alone, offline = survivors
        offline.stop()
        await eventually(lambda: alone.command("cluster"), lambda s: not s["claims"]["ready"])
        denied = Player(alone.game, name, 767)
        try:
            assert denied.kicked and b"cannot confirm" in denied.kicked, denied.kicked
        finally:
            denied.close()
        offline.start(claim_source(offline, nodes, backend, False))
        await active_claims(survivors, 0)
        recovered = Player(alone.game, name, 767)
        try:
            assert recovered.kicked is None, recovered.kicked
            await active_claims(survivors, 1)
        finally:
            recovered.close()
        await active_claims(survivors, 0)
    finally:
        for p in arrivals:
            p.close()


def queued_source(node, nodes, lobby, games, bootstrap):
    cfg = source(node, nodes, lobby, bootstrap)
    cfg = cfg.replace("storage_path =", "queues = true, permissions = true, claims = true, storage_path =")
    cfg = cfg.replace("backends = {", f'backends = {{ games = "{HOST}:{games.port}",')
    return cfg.replace("return {", """return {
  fallback = false,
  queue = {capacity = {lobby = 2, games = 1}, max_waiting = 3},""", 1)


async def queues_ready(nodes, reserved=0, waiting=0):
    return await coordinated(nodes, "queues", reserved=reserved, waiting=waiting)


async def shared_queues(nodes, lobby, games):
    for node in nodes:
        cfg = queued_source(node, nodes, lobby, games, True)
        node.check(cfg, True)
        node.start(cfg)
    await queues_ready(nodes)
    # Three simultaneous arrivals through different peers compete for two
    # spots, including the time spent waiting for the actual backend login.
    arrivals = await asyncio.gather(*(asyncio.to_thread(Player, n.game, "Race" + n.name, 767) for n in nodes))
    try:
        assert sum(p.kicked is None for p in arrivals) == 2, [p.kicked for p in arrivals]
        await queues_ready(nodes, 2)
    finally:
        for p in arrivals:
            p.close()
    await queues_ready(nodes)
    a, b, c = nodes
    clients = []
    try:
        holder = Player(a.game, "Holder", 767)
        clients.append(holder)
        assert holder.kicked is None
        holder.command("server games")
        holder.moved()
        assert holder.where() == "games"
        await queues_ready(nodes, 1)
        first = Player(b.game, "First", 767)
        second = Player(c.game, "Second", 767)
        clients.extend([first, second])
        assert first.kicked is None and second.kicked is None
        await queues_ready(nodes, 3)
        # One complete permission edit and the subsequent queue state must
        # survive in the same compaction image. A later high-priority ticket
        # overtakes an earlier normal-priority one after both have committed.
        leader = next(n for n in nodes if n.command("cluster")["state"]["leader"] == n.name)
        assert "Updated permissions at revision" in leader.command(f"perms user {offline('Second')} meta set queue_priority 8")
        for peer in nodes:
            await eventually(lambda: peer.command("perms"), lambda p: p["revision"] == 2)
        await queues_ready(nodes, 3)
        first.command("queue games")
        assert b"position 1" in first.message()
        await queues_ready(nodes, 3, 1)
        second.command("queue games")
        assert b"position 2" in second.message()
        # Ask the player's own proxy as soon as its committed count reaches
        # two. Waiting for the other members can hide a one-tick window where
        # the ticket is still considered pending and gets counted twice.
        await eventually(lambda: c.command("cluster"), lambda s: s["queues"]["waiting"] == 2,
                         timeout=5, interval=0)
        second.command("queue")
        immediate = second.message()
        assert b"position 1" in immediate, immediate
        await queues_ready(nodes, 3, 2)
        second.command("queue")
        assert b"position 1" in second.message()
        first.command("queue")
        assert b"position 2" in first.message()
        stats = a.metrics()
        assert stats["rift_cluster_queue_reserved"] == 3 and stats["rift_cluster_queue_waiting"] == 2
        assert stats["rift_cluster_raft_ready"] == 1 and stats["rift_cluster_peers_connected"] == 2
        first.command("queue leave")
        assert b"left" in first.message()
        await queues_ready(nodes, 3, 1)
        second.command("queue")
        assert b"position 1" in second.message()
        first.command("queue games")
        assert b"position 2" in first.message()
        await queues_ready(nodes, 3, 2)
        # A proxy vanishing cannot silently free an active player reservation.
        a.process.kill()
        a.process.wait(timeout=5)
        a.process = None
        await eventually(lambda: b.command("cluster"),
                         lambda s: s["state"]["leader"] != a.name and not all(p["connected"] for p in s["peers"]))
        await queues_ready([b, c], 3, 2)
        # Make recovery use a compacted image containing seats and tickets.
        writer = next(n for n in [b, c] if n.command("cluster")["state"]["leader"] == n.name)
        for i in range(66):
            writer.command(f"cluster set queue_test revision-{i}")
            if i % 10 == 9:
                await eventually(lambda: writer.command("cluster get queue_test"),
                                 lambda x: x["value"] == f"revision-{i}")
        await queues_ready([b, c], 3, 2)
        a.start(queued_source(a, nodes, lobby, games, False))
        await ready(a)
        assert a.command("perms")["revision"] == 2
        # Committing the replacement process's identity retires the old
        # owner's seats. Only the highest ranked ticket may now transfer.
        second.moved()
        assert second.where() == "games"
        await queues_ready(nodes, 2, 1)
        second.close()
        clients.remove(second)
        first.moved()
        assert first.where() == "games"
        await queues_ready(nodes, 1)
        # A partial rollout must keep the original limit on every proxy.
        index = a.command("cluster")["queue_index"]
        for node in nodes:
            node.config.write_text(queued_source(node, nodes, lobby, games, False).replace("games = 1", "games = 3"))
            node.command("reload")
            if node is a:
                assert a.command("cluster")["queue_pending"]
                extra = Player(a.game, "Extra", 767)
                clients.append(extra)
                assert extra.kicked is None
                extra.command("server games")
                assert b"full" in extra.message()
        for node in nodes:
            await eventually(lambda node=node: node.command("cluster"),
                             lambda s: s["queue_index"] > index and not s["queue_pending"])
        extra.command("server games")
        extra.moved()
        assert extra.where() == "games"
        await queues_ready(nodes, 2)
    finally:
        for p in clients:
            p.close()
    await queues_ready(nodes)
    assert not lobby.errors and not games.errors, (lobby.errors, games.errors)


async def last_owner_queue(nodes, lobby, games):
    """Keep the live voter at slot 255 and exercise rank changes across rotations."""
    node, = nodes
    members = high_slot_members(nodes)
    seats = CLUSTER_MEMBERS * 65535
    learners = ", ".join(json.dumps(m.name) for m in members[:-1])
    priorities = [(i * 13) % 7 - 3 for i in range(25)]
    users = ", ".join(f'["{offline(f"Queue{i}")}"] = {{meta = {{queue_priority = "{priority}"}}}}'
                      for i, priority in enumerate(priorities))
    cfg = queued_source(node, members, lobby, games, True)
    cfg = cfg.replace("storage_path =", f"learners = {{{learners}}}, storage_path =")
    cfg = cfg.replace("lobby = 2", "lobby = 32").replace("max_waiting = 3", f"max_waiting = {seats}")
    cfg = cfg.replace("fallback = false", f"permissions = {{users = {{{users}}}}}, fallback = false")
    node.start(cfg)
    await queues_ready(nodes)
    info = node.command("cluster")
    assert info["id"] == CLUSTER_MEMBERS and info["admission_slots"] == seats, info["id"]
    assert node.metrics()["rift_cluster_admission_slots"] == seats
    clients = []
    try:
        holder = Player(node.game, "Holder", 767)
        clients.append(holder)
        holder.command("server games")
        holder.moved()
        assert holder.where() == "games"
        for i in range(len(priorities)):
            p = Player(node.game, f"Queue{i}", 767)
            clients.append(p)
            assert not p.kicked, p.kicked
            p.command("queue games")
            assert b"position" in p.message()
        waiting = sorted(range(len(priorities)), key=lambda i: (-priorities[i], i))

        async def verify():
            await queues_ready(nodes, len(clients), len(waiting))
            for rank, i in enumerate(waiting, 1):
                p = clients[i + 1]
                p.command("queue")
                reply = p.message()
                match = re.search(rb"\bposition (\d+)\b", reply)
                assert match and int(match.group(1)) == rank, (rank, i, reply)

        await verify()
        # Delete interior entries and both ends, preserving FIFO among ties.
        for i in [waiting[0], waiting[-1], *waiting[2:-1:3]]:
            waiting.remove(i)
            p = clients[i + 1]
            p.command("queue leave")
            assert b"left" in p.message()
        await verify()
        holder.close()
        first = clients[waiting.pop(0) + 1]
        first.moved()
        assert first.where() == "games"
        await queues_ready(nodes, len(clients) - 1, len(waiting))
    finally:
        for p in clients:
            p.close()
    await active_claims(nodes, 0)
    await queues_ready(nodes)


def check_examples(nodes):
    examples = ROOT / "examples/cluster"
    module = nodes[0].root / "lua/local_cluster.lua"
    module.parent.mkdir()
    module.write_bytes((examples / "lua/local_cluster.lua").read_bytes())
    for node in nodes:
        state = node.root / f"state-{node.name}"
        state.mkdir()
        node.check((examples / f"{node.name}.lua").read_text(), True)
        assert not list(state.iterdir()), "checking a cluster must leave its state untouched"
    print("ok: all three shipped cluster configurations")


def main():
    binary = binary_argument()
    backend, games = Backend("lobby"), Backend("games")
    try:
        with network(binary, ["alpha", "bravo", "charlie"]) as nodes:
            check_examples(nodes)
            asyncio.run(asyncio.wait_for(test(nodes, backend), 90))
        with network(binary, ["alpha", "bravo", "charlie"]) as nodes:
            asyncio.run(asyncio.wait_for(shared_queues(nodes, backend, games), 90))
        with network(binary, ["alpha", "bravo", "charlie"]) as nodes:
            asyncio.run(asyncio.wait_for(claims(nodes, backend), 90))
        with network(binary, ["last"]) as nodes:
            asyncio.run(asyncio.wait_for(last_owner_queue(nodes, backend, games), 60))
    finally:
        backend.close()
        games.close()
    print("ok mutual TLS, broker federation, player directory, peer actions, Raft failover, identity claims, queue reservations and snapshot recovery")


if __name__ == "__main__":
    main()
