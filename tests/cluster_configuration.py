#!/usr/bin/env python3
"""Exercise shared Lua deployments through real Raft, HTTP and file reloads."""
import asyncio
import hashlib
import json
import secrets
import shutil
import socket
import subprocess
import threading
import time
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path

from bus_gyr import HOST, binary_argument, network
from cluster_gyr import active_claims, eventually, queues_ready, ready
from cluster_membership import config as local_source
from cluster_membership import crash, marker, wait_value
from proxy import Backend, Player


def fingerprint(text):
    return hashlib.sha256(text.encode()).hexdigest()


def source(nodes, limit):
    rows = ", ".join(f'{n.name} = {{ game = {n.game}, admin = {n.admin}, peer = {n.peer} }}' for n in nodes)
    return f'''local nodes = {{ {rows} }}
local me = nodes[rift.peer]
local peers = {{}}
for name, node in pairs(nodes) do
    if name ~= rift.peer then peers[name] = "{HOST}:" .. node.peer end
end
return {{
  authentication = {{allow_offline_hooks = true}},
  listeners = {{ public = "{HOST}:" .. me.game }},
  backends = {{ lobby = "{HOST}:25566" }},
  routes = {{ public = "lobby" }},
  limits = {{ max_players = {limit} }},
  admin = {{ listen = "{HOST}:" .. me.admin }},
  cluster = {{
    peer = rift.peer, listen = "{HOST}:" .. me.peer, peers = peers,
    certificate = rift.peer .. ".pem", private_key = rift.peer .. ".key", ca = "ca.pem",
    storage_path = "state-" .. rift.peer, bootstrap = require("initial_" .. rift.peer),
    configuration = true,
  }},
}}
'''


def edit(node, source, expected=200, *, rollback=False, revision=None):
    original = revision or fingerprint(node.config.read_text())
    client = node.admin_client()
    client.timeout = 16
    client.sock.settimeout(16)
    try:
        client.request("POST" if rollback else "PUT", "/api/config/rollback" if rollback else "/api/config",
                       source.encode(), {"Authorization": "Bearer " + node.env["RIFT_ADMIN_TOKEN"],
                                         "Content-Type": "text/plain", "If-Match": '"' + original + '"'})
        reply = client.getresponse()
        data = json.loads(reply.read())
        assert reply.status == expected, (node.name, data, reply.status, node.log.read_text())
        return data
    finally:
        client.close()


async def applied(nodes, text, limit):
    revisions = set()
    for node in nodes:
        report = await eventually(lambda: node.command("cluster configuration"),
                                  lambda c: c["ready"] and c["revision"] == fingerprint(text))
        assert not report["conflict"] and not report["failed"], report
        assert report["index"] == report["installed"] and report["index"] > 0
        assert report["local"] == report["revision"] and node.config.read_text() == text
        assert node.command("status")["max_players"] == limit
        assert node.metrics()["rift_cluster_configuration_ready"] == 1
        revisions.add(report["index"])
    assert len(revisions) == 1, revisions


def start(nodes, original):
    modules = nodes[0].root / "lua"
    modules.mkdir()
    for n in nodes:
        n.env["RIFT_PEER"] = n.name
        (n.root / ("state-" + n.name)).mkdir()
        init = modules / f"initial_{n.name}.lua"
        init.write_text("return true")
        n.check(original.replace("configuration = true", 'configuration = "on"'), False)
        n.check(original.replace("peer = rift.peer,", 'peer = "different",'), False)
        n.start(original)
        init.write_text("return false")


async def effective(nodes, maximum, timeout, grace):
    states = await eventually(lambda: [n.command("cluster") for n in nodes], lambda states: all(
        s["state"]["ready"] and s["claims"]["ready"] and s["limits_index"] > 0 and
        (s["max_players"], s["peer_timeout_ms"], s["partition_grace_ms"]) == (maximum, timeout, grace)
        for s in states))
    assert len({s["limits_index"] for s in states}) == 1
    for node in nodes:
        assert node.metrics()["rift_cluster_max_players"] == maximum
    return states


async def queue_layout(nodes, limit):
    states = await eventually(lambda: [n.command("cluster") for n in nodes], lambda states: all(
        s["state"]["ready"] and s["queues"]["ready"] and s["queue_index"] > 0 and
        not s["queue_pending"] and s["max_waiting"] == limit for s in states))
    assert len({s["queue_index"] for s in states}) == 1
    return states[0]["queue_index"]


async def readiness(node, reason):
    status = await eventually(lambda: node.command("status"), lambda s: s["admission"] == reason)
    expected = reason == "open"
    assert status["ready"] == expected
    with closing(HTTPConnection(status["services"]["status"], timeout=5)) as client:
        client.request("GET", "/ready")
        response = client.getresponse()
        assert response.status == (200 if expected else 503)
        assert json.loads(response.read()) == {"ready": expected}


async def live_queue_edits(nodes):
    with closing(Backend("lobby")) as lobby, closing(Backend("games")) as games:
        rooms = f'lobby = "{HOST}:{lobby.port}", games = "{HOST}:{games.port}"'
        original = source(nodes, 123).replace(f'lobby = "{HOST}:25566"', rooms)
        original = original.replace("configuration = true,", "configuration = true, queues = true,")
        original = original.replace("return {", "return { fallback = false, queue = {capacity = {games = 1}, max_waiting = 2},", 1)
        start(nodes, original)
        leader = await queues_ready(nodes)
        writer, stale = (n for n in nodes if n is not leader)
        initial = await queue_layout(nodes, 2)
        mismatch = original.replace("games = 1", "games = rift.peer == 'alpha' and 2 or 1")
        assert "queue" in str(edit(writer, mismatch, 400))
        assert await queue_layout(nodes, 2) == initial
        with closing(Player(leader.game, "Holder", 767)) as holder, closing(Player(writer.game, "First", 767)) as first, \
                closing(Player(leader.game, "Second", 767)) as second:
            holder.command("server games")
            holder.moved()
            first.command("queue games")
            assert b"position 1" in first.message()
            await queues_ready(nodes, 1, 1)
            second.command("queue games")
            assert b"position 2" in second.message()
            await queues_ready(nodes, 1, 2)

            # The line is exactly full. Cancelling and immediately joining
            # again in the same TCP write must forfeit the old position.
            def position(player):
                player.command("queue")
                return player.message()

            for head, next_up in ((first, second), (second, first)):
                head.client.send_batch([(head.ids["command"], head.command_body(cmd))
                                        for cmd in ("queue leave", "queue games")])
                assert b"left the queue" in head.message()
                assert b"position 2" in head.message()
                await eventually(lambda: position(next_up), lambda text: b"position 1" in text)
                await eventually(lambda: position(head), lambda text: b"position 2" in text)
                await queues_ready(nodes, 1, 2)

            # A limit below the current queue size stops new tickets. It
            # never evicts either waiter, even across a compacted replay.
            stale.stop()
            live = [leader, writer]
            for n in live:
                await eventually(lambda n=n: n.command("cluster"), lambda s: s["state"]["ready"] and
                                 not next(p for p in s["peers"] if p["name"] == stale.name)["connected"])
            await queues_ready(live, 1, 2)
            edited = original.replace(rooms, f'spare = "{HOST}:25579", ' + ", ".join(reversed(rooms.split(", "))))
            edited = edited.replace("max_waiting = 2", "max_waiting = 1")
            assert edit(writer, edited)["applied"]
            await applied(live, edited, 123)
            index = await queue_layout(live, 1)
            with closing(Player(writer.game, "TooLate", 767)) as extra:
                assert extra.kicked is None
                extra.command("queue games")
                assert b"full" in extra.message()
            await queues_ready(live, 1, 2)
            for i in range(72):
                marker(writer, f"queue-{i}")
                if i % 8 == 7:
                    await wait_value(live, f"queue-{i}")
            await eventually(lambda: writer.metrics(), lambda m: m["rift_cluster_raft_compacted"] >= index)
            stale.start(original)
            await applied(nodes, edited, 123)
            await queues_ready(nodes, 1, 2)
            second.command("queue")
            assert b"position 2" in second.message()

            expanded = edited.replace("games = 1", "games = 2")
            assert edit(stale, expanded)["applied"]
            await applied(nodes, expanded, 123)
            first.moved()
            assert first.where() == holder.where() == "games"
            await queues_ready(nodes, 2, 1)

            # Removing a live destination cancels its line. Re-adding
            # that name must still count both of its existing players.
            removed = expanded.replace(f'games = "{HOST}:{games.port}", ', "").replace("games = 2", "")
            assert edit(writer, removed)["applied"]
            await applied(nodes, removed, 123)
            notice = second.message()
            assert b"expired" in notice or b"could not accept" in notice
            await queues_ready(nodes)
            holder.echo(b"retired backend")
            first.echo(b"also connected")
            assert edit(writer, expanded)["applied"]
            await applied(nodes, expanded, 123)
            await queues_ready(nodes, 2, 0)
            second.command("server games")
            assert b"full" in second.message()
            second.command("queue games")
            assert b"position 1" in second.message()
            await queues_ready(nodes, 2, 1)
            first.close()
            second.moved()
            assert second.where() == "games"
        await queues_ready(nodes)
        print("ok: admissions, ranked tickets and retired names survive shared queue edits and compaction")


async def overlapping_moves(nodes):
    """A pending login for another destination does not consume a ticket or gain priority."""
    started, release = threading.Event(), threading.Event()

    class Delayed(Backend):
        def session(self, sock):
            started.set()
            release.wait(15)
            super().session(sock)

    with closing(Backend("lobby")) as lobby, closing(Backend("games")) as games, closing(Delayed("other")) as other:
        other.refuse = "Try later"
        rooms = f'lobby = "{HOST}:{lobby.port}", games = "{HOST}:{games.port}", other = "{HOST}:{other.port}"'
        cfg = source(nodes, 123).replace(f'lobby = "{HOST}:25566"', rooms)
        cfg = cfg.replace("configuration = true,", "configuration = true, queues = true,")
        cfg = cfg.replace("limits = {", "limits = {connect_timeout_ms = 20000,")
        cfg = cfg.replace("return {", "return { fallback = false, queue = {capacity = {other = 1, games = 1}, max_waiting = 3},", 1)
        start(nodes, cfg)
        leader = await queues_ready(nodes)
        writer, waiting = (n for n in nodes if n is not leader)
        initial = await queue_layout(nodes, 3)
        with closing(Player(leader.game, "Holder", 767)) as holder, closing(Player(writer.game, "First", 767)) as first, \
                closing(Player(waiting.game, "Second", 767)) as second:
            holder.command("server games")
            holder.moved()
            first.command("queue games")
            assert b"position 1" in first.message()
            await queues_ready(nodes, 1, 1)
            second.command("server other")
            try:
                assert started.wait(4)
                second.command("queue games")
                assert b"position 2" in second.message()
                await queues_ready(nodes, 2, 2)
                # Exercise the in-flight reservation across a live layout
                # change. Only reservations for games can hold its head.
                edited = cfg.replace("max_waiting = 3", "max_waiting = 4")
                assert edit(writer, edited)["applied"]
                await applied(nodes, edited, 123)
                assert await queue_layout(nodes, 4) > initial
                for rank, player in enumerate((first, second), 1):
                    player.command("queue")
                    assert f"position {rank}".encode() in player.message()
            finally:
                release.set()
            assert b"Try later" in second.message()
            await queues_ready(nodes, 1, 2)
            holder.close()
            first.moved()
            assert first.where() == "games"
            first.close()
            second.moved()
            assert second.where() == "games"

            # Removing the capacity while a queued login is outstanding
            # also closes the replicated line. Releasing that reservation
            # must not recreate a ticket that the player cannot cancel.
            started.clear()
            release.clear()
            second.command("queue other")
            assert b"position 1" in second.message()
            try:
                assert started.wait(4)
                await queues_ready(nodes, 2, 1)
                unlimited = edited.replace("other = 1, games = 1", "games = 1")
                assert edit(writer, unlimited)["applied"]
                await applied(nodes, unlimited, 123)
                notice = second.message()
                assert b"expired" in notice or b"could not accept" in notice
                second.command("queue")
                assert b"Use /queue" in second.message()
            finally:
                release.set()
            other.refuse = None
            assert edit(writer, edited)["applied"]
            await applied(nodes, edited, 123)
            await queues_ready(nodes, 1, 0)
            with closing(Player(writer.game, "Next", 767)) as next_player:
                next_player.command("server other")
                next_player.moved()
                assert next_player.where() == "other"
        await queues_ready(nodes)
        print("ok: pending logins preserve shared arrival order and release withdrawn tickets across live changes")


async def network_limits(nodes):
    with closing(Backend("lobby")) as backend:
        entries = [f's{i} = "{HOST}:{22001 + i}", ' for i in range(60)]
        spares = "".join(entries)
        original = source(nodes, 123).replace(":25566", f":{backend.port}").replace(
            "configuration = true,", "configuration = true, queues = true, claims = true, max_players = 2, "
            "peer_timeout_ms = 20000, partition_grace_ms = 60000,").replace("backends = { ", "backends = { " + spares)
        original = original.replace("return {", f'return {{ status = {{ listen = "{HOST}:0" }},', 1)
        start(nodes, original)
        leader = await active_claims(nodes, 0)
        await applied(nodes, original, 123)
        writer, stale = (n for n in nodes if n is not leader)
        marker(writer, "unchanged")
        await wait_value(nodes, "unchanged")
        anchors = [(n.root / f"state-{n.name}" / "raft.limits").read_bytes() for n in nodes]
        layouts = [(n.root / f"state-{n.name}" / "raft.queues").read_bytes() for n in nodes]

        # These values stay shared even though they no longer distinguish
        # peer connections. A change to the claims schema is still invalid.
        bad = original.replace("max_players = 2,", 'max_players = rift.peer == "alpha" and 3 or 2,')
        assert "cluster" in str(edit(writer, bad, 400))
        edit(writer, original.replace("claims = true, max_players = 2,", "claims = false,"), 400)
        # A retired local slot can disappear on restart. The committed
        # dictionary is independent of every peer's in-memory slot order.
        initial = await queue_layout(nodes, 1024)
        removed = original.replace(entries[0], "")
        assert edit(writer, removed)["applied"]
        await applied(nodes, removed, 123)
        assert await queue_layout(nodes, 1024) > initial
        reordered = original.replace(spares, "".join(reversed(entries)))
        assert edit(leader, reordered)["applied"]
        await applied(nodes, reordered, 123)
        readded = await queue_layout(nodes, 1024)
        stale.stop()
        stale.start(reordered)
        await applied(nodes, reordered, 123)
        assert edit(writer, original)["applied"]
        await applied(nodes, original, 123)
        assert await queue_layout(nodes, 1024) == readded
        with closing(Player(leader.game, "First", 767)) as first, closing(Player(writer.game, "Second", 767)) as second:
            await active_claims(nodes, 2)
            # Both players arrived before the backend had a queue limit.
            # Lowering the cap must count those existing seats immediately.
            capped = original.replace("max_players = 2,", "max_players = 4,").replace(
                "return {", "return { fallback = false, queue = {capacity = {lobby = 1}, max_waiting = 7},", 1)
            assert edit(writer, capped)["applied"]
            await applied(nodes, capped, 123)
            assert await queue_layout(nodes, 7) > readded
            with closing(Player(stale.game, "Excess", 767)) as denied:
                assert denied.kicked and b"full" in denied.kicked
            await active_claims(nodes, 2)
            first.echo(b"old unmetered session")
            second.echo(b"still registered")
            lower = original.replace("max_players = 2,", "max_players = 1,")
            assert edit(writer, lower)["applied"]
            await applied(nodes, lower, 123)
            await effective(nodes, 1, 20000, 60000)
            await readiness(stale, "cluster_player_limit")
            first.echo(b"still admitted")
            second.echo(b"still admitted")
            with closing(Player(stale.game, "Third", 767)) as denied:
                assert denied.kicked and b"full" in denied.kicked
            uncapped = original.replace("max_players = 2, ", "")
            assert edit(writer, uncapped)["applied"]
            await applied(nodes, uncapped, 123)
            await effective(nodes, 0, 20000, 60000)
            await readiness(stale, "open")
            with closing(Player(stale.game, "Third", 767)) as admitted:
                assert not admitted.kicked
            assert edit(leader, fingerprint(original), rollback=True)["applied"]
            await applied(nodes, original, 123)
            await effective(nodes, 2, 20000, 60000)
        await active_claims(nodes, 0)

        # A disconnected owner can still be serving under its old grant.
        # Shortening the timeout and electing another leader must not
        # release its name after only the new two-second timeout.
        with closing(Player(stale.game, "Isolated", 767)):
            await active_claims(nodes, 1)
            crash(stale)
            live = [leader, writer]
            for n in live:
                await eventually(lambda n=n: n.command("cluster"), lambda s: s["state"]["ready"] and
                                 not next(p for p in s["peers"] if p["name"] == stale.name)["connected"])
            short = original.replace("peer_timeout_ms = 20000", "peer_timeout_ms = 2000")
            assert edit(writer, short)["applied"]
            await applied(live, short, 123)
            await effective(live, 2, 2000, 60000)
            assert leader.command("cluster transfer-leader " + writer.name)["queued"]
            await eventually(lambda: writer.command("cluster"), lambda s: s["state"]["ready"] and
                             s["state"]["leader"] == writer.name)
            await asyncio.sleep(2.3)
            await active_claims(live, 1)
            with closing(Player(writer.game, "Isolated", 767)) as duplicate:
                assert duplicate.kicked and b"already" in duplicate.kicked

        final = short.replace("partition_grace_ms = 60000", "partition_grace_ms = 0")
        assert edit(writer, final)["applied"]
        await applied(live, final, 123)
        # Force the old peer to get both network policy and seats from a
        # compacted image. Its local file and private copy are still old.
        before = writer.command("cluster")["limits_index"]
        for i in range(72):
            assert writer.command(f"cluster set compact value-{i}")["queued"]
            if i % 8 == 7:
                await eventually(lambda: leader.command("cluster get compact"), lambda s, i=i: s["value"] == f"value-{i}")
        await eventually(lambda: writer.metrics(), lambda m: m["rift_cluster_raft_compacted"] >= before)
        stale.start(original)
        await applied(nodes, final, 123)
        await active_claims(nodes, 0)
        await effective(nodes, 2, 2000, 0)

        # A combined edit stages the host-specific change. Every replica
        # already uses the new cap for subsequent Raft admissions.
        staged = final.replace("max_players = 2,", f'max_players = 1, public_address = "{HOST}:25565",')
        assert edit(writer, staged, 202)["pending_restart"]
        for n in nodes:
            await eventually(lambda n=n: n.command("cluster configuration"), lambda c: c["pending_restart"])
        await effective(nodes, 1, 2000, 0)
        for i, n in enumerate(nodes):
            n.stop()
            if i == 0:
                # The first member restarts while the other two keep
                # serving their old interpreters.
                await active_claims(nodes[1:], 0)
            n.start(n.config.read_text())
            await applied([n], staged, 123)
            await effective(nodes, 1, 2000, 0)
            if i == 0:
                with closing(Player(n.game, "New", 767)) as admitted, closing(Player(nodes[1].game, "Old", 767)) as denied:
                    assert not admitted.kicked and denied.kicked and b"full" in denied.kicked
                await active_claims(nodes, 0)
        await wait_value(nodes, "unchanged")
        assert anchors == [(n.root / f"state-{n.name}" / "raft.limits").read_bytes() for n in nodes]
        assert layouts == [(n.root / f"state-{n.name}" / "raft.queues").read_bytes() for n in nodes]
        print("ok: live network limits, protected old leases, snapshot catch-up and rolling restarts")

        # Portable recovery has a fresh policy and no live owner epochs.
        # The old source is retained for review, never used to set limits.
        archive = writer.root / "backup.rift"
        assert writer.command(f"cluster backup {archive}")["ok"]
        for n in nodes:
            n.stop()
        writer.env["RIFT_CLUSTER_TOKEN"] = secrets.token_hex(24)
        fresh = source([writer], 123).replace('storage_path = "state-" .. rift.peer',
                                             'storage_path = "restored", group = "recovered"').replace(
            "configuration = true,", "configuration = true, claims = true, max_players = 5, "
            "peer_timeout_ms = 3000, partition_grace_ms = 123,")
        writer.config.write_text(fresh)
        dest = writer.root / "restored"
        await asyncio.to_thread(subprocess.run, [writer.binary, "cluster", "restore", writer.config, archive, dest, "recovered"],
                                cwd=writer.root, env=writer.env, check=True, capture_output=True, timeout=30)
        assert (dest / "deployed.lua").read_text() == staged
        writer.start(fresh)
        await effective([writer], 5, 3000, 123)
        await wait_value([writer], "unchanged")
        print("ok: portable recovery keeps the target policy and the original source for review")


async def initial_limits(nodes):
    with closing(Backend("lobby")) as backend:
        def candidate(n, cap):
            file = local_source(n, nodes, backend).replace(
                "claims = true,", f"max_players = {cap}, peer_timeout_ms = {cap * 3000}, partition_grace_ms = {cap * 100},")
            return file.replace("return {", f'return {{ status = {{ listen = "{HOST}:0" }},', 1)

        # Elect a leader before a policy can win, then give the third
        # voter the follower's entire tuple. The leader must adopt it.
        first, second, last = nodes
        first.start(candidate(first, 1))
        second.start(candidate(second, 2))
        states = await eventually(lambda: [n.command("cluster") for n in (first, second)],
                                  lambda rows: all(s["state"]["ready"] for s in rows) and
                                  rows[0]["state"]["leader"] == rows[1]["state"]["leader"])
        assert all(s["limits_index"] == 0 and not s["claims"]["ready"] for s in states)
        leader = next(n for n in (first, second) if n.name == states[0]["state"]["leader"])
        await readiness(leader, "cluster_sync")
        majority = 2 if leader is first else 1
        last.start(candidate(last, majority))
        states = await effective(nodes, majority, majority * 3000, majority * 100)
        assert [s["limits_pending"] for s in states] == [n is leader for n in nodes]
        await readiness(leader, "open")
        with closing(Player(leader.game, "First", 767)) as admitted:
            assert not admitted.kicked
            await active_claims(nodes, 1)
        await active_claims(nodes, 0)
        print("ok: a first-boot voter majority can establish network limits without the leader's vote")


async def independent_limits(nodes):
    with closing(Backend("lobby")) as backend:
        def candidate(n, bootstrap, maximum):
            file = local_source(n, nodes, backend, bootstrap=bootstrap).replace(
                "claims = true,", f"max_players = {maximum}, peer_timeout_ms = {maximum * 3000}, "
                f"partition_grace_ms = {maximum * 100},")
            return file.replace("return {", "return {\n  queue = {capacity = {lobby = 4}},", 1)

        for n in nodes:
            n.start(candidate(n, True, 2))
        await effective(nodes, 2, 6000, 200)
        marker(nodes[0], "separate")
        await wait_value(nodes, "separate")
        for i, n in enumerate(nodes):
            n.stop()
            n.start(candidate(n, False, 1))
            if i < 2:
                states = await effective(nodes, 2, 6000, 200)
                assert [s["limits_pending"] for s in states] == [j <= i for j in range(3)]
        states = await effective(nodes, 1, 3000, 100)
        assert all(not s["limits_pending"] for s in states)
        with closing(Player(nodes[0].game, "One", 767)) as one, closing(Player(nodes[1].game, "Two", 767)) as two:
            assert not one.kicked and two.kicked and b"full" in two.kicked
        await active_claims(nodes, 0)
        # An explicit claims flag preserves the schema when dropping
        # the cap that previously enabled claims implicitly.
        node = nodes[0]
        for keep in (False, True):
            source = candidate(node, False, 1).replace("max_players = 1,", "claims = true," if keep else "")
            node.config.write_text(source)
            # Voters agree on limits before the restarted peers have redialed
            # every link, which a strict check rightly reports.
            end = time.monotonic() + 15
            while True:
                result = await asyncio.to_thread(subprocess.run, [node.binary, "check", "--strict", node.config],
                                                 env=node.env, cwd=node.root, check=False, capture_output=True, timeout=10)
                if not keep or b"is unreachable" not in result.stderr or time.monotonic() >= end:
                    break
                await asyncio.sleep(0.2)
            if keep:
                assert result.returncode == 0, (result.stdout, result.stderr)
            else:
                assert result.returncode != 0 and b"changing cluster" in result.stderr, result.stderr
        for n in nodes:
            n.config.write_text(candidate(n, False, 1).replace("max_players = 1,", "claims = true,"))
            n.command("reload")
        await effective(nodes, 0, 3000, 100)
        for n in nodes:
            n.config.write_text(candidate(n, False, 2))
            n.command("reload")
        await effective(nodes, 2, 6000, 200)
        await wait_value(nodes, "separate")
        before = await queue_layout(nodes, 1024)
        # A restart with one changed file is a proposal. A quorum alone
        # cannot switch the policy while another voter still disagrees.
        def reduced(n):
            return candidate(n, False, 2).replace("lobby = 4", "lobby = 1").replace(
                "queue = {", "queue = {max_waiting = 3, ")

        node.stop()
        node.start(reduced(node))
        await active_claims(nodes, 0)
        assert node.command("cluster")["queue_pending"]
        assert node.command("cluster")["queue_index"] == before
        with closing(Player(node.game, "First", 767)) as first, closing(Player(nodes[1].game, "Next", 767)) as second:
            assert not first.kicked and not second.kicked
        await active_claims(nodes, 0)
        for n in nodes[1:]:
            n.config.write_text(reduced(n))
            n.command("reload")
        assert await queue_layout(nodes, 3) > before
        with closing(Player(nodes[1].game, "First", 767)) as first, closing(Player(node.game, "Next", 767)) as second:
            assert not first.kicked and second.kicked and b"full" in second.kicked
        await active_claims(nodes, 0)
        node.stop()
        good = reduced(node)
        queue_anchor = node.root / f"state-{node.name}" / "raft.queues"
        initial = queue_anchor.read_bytes()
        try:
            queue_anchor.write_bytes(initial[:-1])
            node.check(good, False)
            queue_anchor.write_bytes(initial[:-1] + bytes([initial[-1] ^ 1]))
            result = await asyncio.to_thread(subprocess.run, [node.binary, "--config", node.config], env=node.env,
                                             cwd=node.root, check=False, capture_output=True, timeout=10)
            assert result.returncode != 0 and b"cannot start state storage" in result.stderr, result.stderr
        finally:
            queue_anchor.write_bytes(initial)
        # A truncated anchor is malformed. A valid but altered one must
        # fail the original Raft identity check before any log replay.
        anchor = node.root / f"state-{node.name}" / "raft.limits"
        original = anchor.read_bytes()
        try:
            anchor.write_bytes(original[:-1])
            node.check(good, False)
            anchor.write_bytes(bytes([original[0] ^ 1]) + original[1:])
            result = await asyncio.to_thread(subprocess.run, [node.binary, "--config", node.config], env=node.env,
                                             cwd=node.root, check=False, capture_output=True, timeout=10)
            assert result.returncode != 0 and b"cannot start state storage" in result.stderr, result.stderr
        finally:
            anchor.write_bytes(original)
        node.start(good)
        await effective(nodes, 2, 6000, 200)
        await wait_value(nodes, "separate")
        print("ok: independently edited voters agree on one admission policy across restarts and reloads")


async def run(nodes):
    original = source(nodes, 123)
    start(nodes, original)
    state = await ready(nodes[0])
    await applied(nodes, original, 123)
    leader = next(n for n in nodes if n.name == state["state"]["leader"])
    left, right = [n for n in nodes if n is not leader]

    # Rejection on only one remote peer must not change any active VM.
    broken = source(nodes, f'(rift.peer == "{right.name}" and 0 or 321)')
    edit(left, broken, 400)
    await applied(nodes, original, 123)
    first = source(nodes, 321)
    assert edit(left, first)["applied"]
    await applied(nodes, first, 321)
    for observer in nodes:
        expected = {f'rift_cluster_config_{key}{{peer="{peer.name}"}}': value for peer in nodes
                    for key, value in (("in_sync", 1), ("shared_mismatch", 0), ("reload_failed", 0))}
        await eventually(observer.metrics, lambda m: expected.items() <= m.items())
    edit(leader, original, 412, revision=fingerprint(original))
    for n in nodes:
        assert n.command("history")["revisions"][0]["revision"] == fingerprint(original)
    assert edit(right, fingerprint(original), rollback=True)["applied"]
    await applied(nodes, original, 123)
    print("ok: remote preflight, follower save, stale editor and rollback")

    # A hand edit blocks a different deployment. Reloading that file
    # explicitly proposes its contents to the other proxies.
    right.config.write_text(source(nodes, 654))
    edit(left, first, 400)
    # Even a matching HTTP file digest does not authorize replacing an
    # unpublished edit on the submitting peer. Check the log as well as disk.
    edit(right, first, 400)
    await applied([leader, left], original, 123)
    assert right.command("cluster configuration")["revision"] == fingerprint(original)
    assert right.config.read_text() == source(nodes, 654)
    right.command("reload")
    await applied(nodes, source(nodes, 654), 654)
    leader.stop()
    for survivor in (left, right):
        await eventually(lambda: survivor.command("cluster"),
                         lambda c: c["state"]["ready"] and c["state"]["leader"] != leader.name and
                         not next(p for p in c["peers"] if p["name"] == leader.name)["connected"])
    large = source(nodes, 77).ljust(262144)
    assert edit(left, large)["applied"]
    await applied([left, right], large, 77)
    for i in range(70):
        left.command(f"cluster set revision step-{i}")
        if i % 8 == 7 or i == 69:
            await eventually(lambda: right.command("cluster get revision"), lambda c: c["value"] == f"step-{i}")
    leader.start(leader.config.read_text())
    await ready(leader)
    await applied(nodes, large, 77)
    print("ok: hand edits, new leader, 256 KiB source and catch-up from checkpoint")

    leader.stop()
    manual = source(nodes, 82)
    leader.start(manual)
    await ready(leader)
    await eventually(lambda: leader.command("cluster configuration"),
                     lambda c: c["conflict"] and c["failed"] and not c["ready"])
    assert leader.config.read_text() == manual
    leader.command("config adopt " + fingerprint(manual), ok=False)
    leader.command("config adopt " + fingerprint(large))
    await applied(nodes, large, 77)
    assert leader.command("history")["revisions"][0]["revision"] == fingerprint(manual)
    left.stop()
    right.stop()
    await eventually(lambda: leader.command("cluster"), lambda c: not c["state"]["ready"])
    edit(leader, first, 400)
    assert leader.config.read_text() == large
    print("ok: unknown source preserved, explicit adoption archives it and no minority writes")


async def partial_mesh(nodes):
    # During startup both followers can receive commits from the leader
    # before their own link comes up. Hold that topology throughout this
    # test by pointing the two follower routes at an unresponsive socket.
    hub, writer, validator = nodes
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as blocked:
        blocked.bind((HOST, 0))
        address = f"{HOST}:{blocked.getsockname()[1]}"

        def candidate(limit):
            routes = f'''if rift.peer == "bravo" then peers.charlie = "{address}" end
if rift.peer == "charlie" then peers.bravo = "{address}" end
return {{'''
            return (source(nodes, limit)
                    .replace("return {", routes, 1)
                    .replace("configuration = true,", 'configuration = true, learners = {"bravo", "charlie"},'))

        original = candidate(123)
        start(nodes, original)
        await ready(hub)
        await applied(nodes, original, 123)
        # Elect the hub first, then exercise the normal three-voter group.
        for n in (writer, validator):
            await eventually(lambda: hub.command("cluster members")["members"],
                             lambda rows: all(row.get("lag") == 0 for row in rows))
            assert hub.command("cluster promote " + n.name)["queued"]
            await eventually(lambda: hub.command("cluster"),
                             lambda c: not c["state"]["changing"] and
                             next(p for p in c["peers"] if p["name"] == n.name)["voter"])
        for n in nodes:
            await eventually(lambda: n.command("cluster"),
                             lambda s: s["state"]["ready"] and s["state"]["voters"] == [1, 2, 3])
        assert not next(p for p in writer.command("cluster")["peers"] if p["name"] == validator.name)["connected"]

        broken = candidate('(rift.peer == "charlie" and 0 or 321)')
        refused = edit(writer, broken, 400)
        assert validator.name in refused["error"], refused
        assert "max_players" in validator.log.read_text()
        await applied(nodes, original, 123)
        valid = candidate(321)
        assert edit(writer, valid)["applied"]
        await applied(nodes, valid, 321)

        validator.stop()
        await eventually(lambda: hub.command("cluster"), lambda c: c["state"]["ready"] and
                         not next(p for p in c["peers"] if p["name"] == validator.name)["connected"])
        offline = candidate(456)
        assert edit(writer, offline)["applied"]
        await applied([hub, writer], offline, 456)
        validator.start(validator.config.read_text())
        await applied(nodes, offline, 456)
        print("ok: follower edit preflights through the leader, disconnected voter catches up")


async def component_catchup(nodes):
    """A returning peer may learn of a deployment before its first worker starts."""
    root = nodes[0].root
    shutil.copyfile(Path(__file__).resolve().parents[1] / "components/tests/guard.wasm", root / "guard.wasm")
    modules = root / "lua"
    modules.mkdir()
    for node in nodes:
        node.env["RIFT_PEER"] = node.name
        (root / ("state-" + node.name)).mkdir()
        (modules / f"initial_{node.name}.lua").write_text("return true")

    def candidate(limit):
        setup = """
local store = require("rift.store")
rift.command("probe", {console = true, run = function(p)
  if p.args == "tick" then store.increment("example", "visits", 1) end
  return "visits/" .. (store.get("example", "visits") or "0")
end})
return {
  database = { backend = "sqlite", permissions = false, file = "db-" .. rift.peer .. ".sqlite3" },
  storage = { database = true },
  components = { guard = {path = "guard.wasm"} },
"""
        return source(nodes, limit).replace("return {", setup, 1)

    original = candidate(123)
    await asyncio.gather(*(asyncio.to_thread(n.start, original) for n in nodes))
    for n in nodes:
        (modules / f"initial_{n.name}.lua").write_text("return false")
    state = await ready(nodes[0])
    await applied(nodes, original, 123)
    leader = next(n for n in nodes if n.name == state["state"]["leader"])
    survivors = [n for n in nodes if n is not leader]
    assert leader.command("plugins run probe tick") == "visits/1"
    leader.stop()
    for n in survivors:
        await eventually(lambda: n.command("cluster"),
                         lambda s: s["state"]["ready"] and s["state"]["leader"] != leader.name and
                         not next(p for p in s["peers"] if p["name"] == leader.name)["connected"])
    update = candidate(72)
    assert edit(survivors[0], update)["applied"]
    await applied(survivors, update, 72)
    assert survivors[1].command("plugins run probe tick") == "visits/2"
    leader.start(original)
    await ready(leader)
    await applied(nodes, update, 72)
    # A stuck reload can report the new source as installed while both
    # interpreters still believe they own startup. Exercise both callbacks
    # immediately, then require another deployment from the returning peer.
    assert leader.command("plugins run probe show") == "visits/2"
    assert leader.command("plugins run greet online") == "online"
    latest = candidate(95)
    assert edit(leader, latest)["applied"]
    await applied(nodes, latest, 95)
    for n in nodes:
        assert n.command("plugins run probe show") == "visits/2"
    print("ok: SQLite mirrors, Wasm and Lua callbacks and redeployment after a leader missed an edit")


if __name__ == "__main__":
    binary = binary_argument()
    for case in (run, partial_mesh, component_catchup, network_limits, live_queue_edits, overlapping_moves,
                 initial_limits, independent_limits):
        with network(binary, ["alpha", "bravo", "charlie"]) as proxies:
            try:
                asyncio.run(case(proxies))
            except BaseException:
                for proxy in proxies:
                    if proxy.log.exists():
                        print(proxy.name, proxy.log.read_text()[-2048:])
                raise
