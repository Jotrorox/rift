#!/usr/bin/env python3
"""Exercise a full Raft mesh, large checkpoint transfers and portable recovery.

Run separately from timing-sensitive suites. The default mesh runs 31 proxies
and two game fixtures locally. Budget N*(N-1) UDP source ports for N proxies.
"""

import argparse
import asyncio
import secrets
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bus_gyr import BIG, HOST, OK, ack, consumer, fetch, high_slot_members, network, send_one
from cluster_configuration import applied
from cluster_gyr import eventually, queues_ready
from cluster_membership import config, edit, marker, members, wait_value
from cluster_operations import restore
from cluster_streams import append, converge, streams
from managed_gyr import command
from proxy import Backend, Player, offline
from stress import resident


NAMES = ("jobs", "maps", "logs", "news")
RECORD = BIG + BIG
TIMEOUT = 180


def record(name, wave):
    prefix = f"{name}-{wave}-".encode()
    return prefix + RECORD[len(prefix):]


def source(nodes, lobby, games):
    rows = ", ".join(
        f'{n.name} = {{ game = {n.game}, admin = {n.admin}, peer = {n.peer}, bus = {n.bus} }}'
        for n in nodes)
    rules = ", ".join(f'{name} = {{ subjects = {{"game.>"}}, max_messages = 1 }}' for name in NAMES)
    return f'''local nodes = {{ {rows} }}
local me = nodes[rift.peer]
local peers = {{}}
local added = rift.peer == "delta"
for name, node in pairs(nodes) do
    if name ~= rift.peer and (added or name ~= "delta") then peers[name] = "{HOST}:" .. node.peer end
end
return {{
  listeners = {{ public = "{HOST}:" .. me.game }},
  backends = {{ lobby = "{HOST}:{lobby.port}", games = "{HOST}:{games.port}" }},
  routes = {{ public = "lobby" }},
  fallback = false,
  queue = {{ capacity = {{ lobby = 8, games = 1 }}, max_waiting = 8 }},
  limits = {{ max_players = 64 }},
  admin = {{ listen = "{HOST}:" .. me.admin }},
  cluster = {{
    peer = rift.peer, listen = "{HOST}:" .. me.peer, peers = peers,
    certificate = rift.peer .. ".pem", private_key = rift.peer .. ".key", ca = "ca.pem",
    join = added and {{ "delta" }} or nil,
    storage_path = "state-" .. rift.peer, bootstrap = require("initial_" .. rift.peer),
    configuration = true, permissions = true, queues = true, claims = true,
  }},
  messaging = {{
    listen = "{HOST}:" .. me.bus,
    certificate = rift.peer .. ".pem", private_key = rift.peer .. ".key",
    principals = {{
      {{name="plugin", token_env="RIFT_TEST_BUS", publish={{"game.>"}}, subscribe={{"game.>"}}}},
    }},
    replicated_streams = true,
    streams = {{ {rules} }},
  }},
}}
'''.ljust(262144)


def boot(node, cfg):
    node.env["RIFT_PEER"] = node.name
    (node.root / f"state-{node.name}").mkdir(exist_ok=True)
    module = node.root / "lua" / f"initial_{node.name}.lua"
    if not module.exists():
        module.write_text("return true")
    node.start(cfg)
    module.write_text("return false")


def report(label, nodes):
    rows = []
    for node in nodes:
        store = node.root / f"state-{node.name}"
        size = 0
        for path in store.glob("raft.*"):
            try:
                size += path.stat().st_size
            except FileNotFoundError:
                continue  # An older snapshot block was just collected.
        rows.append(f"{node.name} {resident(node.process.pid)} RSS, {size / 1048576:.2f} MiB on disk")
    print(f"{label} | " + " | ".join(rows), flush=True)


async def verify(nodes, cfg, seq, revision):
    await converge(nodes)
    await applied(nodes, cfg, 64)
    await queues_ready(nodes, reserved=2, waiting=1)
    for node in nodes:
        await eventually(lambda: node.command("perms"), lambda p: p["revision"] == revision)
        state = streams(node)
        assert not state.pop("rift.perms.changes")["replicated"]
        assert set(state) == set(NAMES)
        for name, row in state.items():
            assert row["messages"] == 1 and row["bytes"] == len(RECORD), row
            assert row["first"] == seq and row["next"] == seq + 1, row
            assert row["pending"] == (1 if name == "jobs" else 0), row
        assert node.command("cluster")["claims"]["active"] == 2
        assert node.command("cluster get probe")["value"] == "x" * 1024
        await eventually(lambda: node.command("bus"), lambda b: b["inflight_bytes"] == 0 and b["queue_bytes"] == 0)


async def run(nodes, lobby, games, rounds):
    initial, added = nodes[:3], nodes[3]
    cfg = source(nodes, lobby, games)
    (nodes[0].root / "lua").mkdir()
    for node in initial:
        boot(node, cfg)
    leader = await converge(initial)
    await applied(initial, cfg, 64)
    await queues_ready(initial)
    follower = next(node for node in initial if node is not leader)
    report("Empty", initial)
    clients = []
    try:
        holder = Player(leader.game, "Holder", 767)
        clients.append(holder)
        assert not holder.kicked, holder.kicked
        holder.command("server games")
        holder.moved()
        assert holder.where() == "games"
        waiting = Player(follower.game, "Waiting", 767)
        clients.append(waiting)
        assert not waiting.kicked, waiting.kicked
        for client in clients:
            client.client.deadline = time.monotonic() + TIMEOUT
        waiting.command("queue games")
        assert b"position 1" in waiting.message()
        await queues_ready(initial, reserved=2, waiting=1)
        assert leader.command("cluster set probe " + "x" * 1024)["queued"]
        for wave in range(1, rounds + 1):
            if wave > 1:
                added.stop()
            async with follower.client() as worker:
                reply = await send_one(worker, consumer())
                assert reply == OK, reply[:100]
                for name in NAMES:
                    assert await append(worker, record(name, wave), name) == wave
                    # Keep both backend fixtures live under sustained disk
                    # pressure and check the queue never admits a second seat.
                    assert holder.where() == "games"
                    assert waiting.where() == "lobby"
                records = await fetch(worker)
                assert records == [(wave, 1, record("jobs", wave))]
            # A permission image forces compaction after the last append.
            leader = await converge(initial)
            reply = leader.command(f"perms user {offline('Waiting')} meta set wave {wave}")
            assert f"Updated permissions at revision {1 + wave}." == reply, reply
            await verify(initial, cfg, wave, 1 + wave)
            if wave == 1:
                assert leader.command(f"cluster add delta {HOST}:{added.peer}")["queued"]
                await eventually(lambda: leader.command("cluster members"),
                                 lambda r: any(m["name"] == "delta" for m in r["members"]))
            boot(added, cfg)
            await verify(nodes, cfg, wave, 1 + wave)
            assert added.command("cluster")["role"] == "learner"
            async with added.client() as worker:
                assert await fetch(worker) == []
                reply = await send_one(worker, ack(wave))
                assert reply == OK, reply[:100]
            report(f"Round {wave}", nodes)
        holder.close()
        clients.remove(holder)
        waiting.moved()
        assert waiting.where() == "games"
        await queues_ready(nodes, reserved=1)
    finally:
        for client in clients:
            client.close()
    await queues_ready(nodes)
    report("Drained", nodes)


def check_hosts(nodes, text):
    # Exercise every host range and all 254 distinct controller bits. A
    # narrow controller mask would alias at least two of these grants.
    node = nodes[0]
    (node.root / "seed").mkdir()
    ranges = ",".join(
        f"{{peer='{n.name}',address='{HOST}',port_range={{{21000 + i},{21000 + i}}}}}"
        for i, n in enumerate(nodes))
    grants = ",".join(f"'{n.name}'" for n in nodes[1:])
    group = ("templates={game={directory='seed'}}, service_groups={arena={hosts={" + ranges +
             "}, directory='servers/{name}', template='game', " + command() + ", instances=0}},")
    hosted = text.replace("return {", "return {" + group, 1).replace(
        "cluster = {", "cluster = { services = {groups={arena={controllers={" + grants + "}}}},")
    node.check(hosted, True)
    duplicate = grants.replace(f"'{nodes[-2].name}'", f"'{nodes[-1].name}'")
    node.check(hosted.replace(grants, duplicate), False)


async def mesh(nodes, backend):
    """Run a complete voting mesh and validate maximum configuration sizes."""
    count = len(nodes)
    voters = list(range(1, count + 1))
    sources = [config(node, nodes, backend) for node in nodes]
    seed = nodes[0]
    roster = [seed, *high_slot_members([seed])[:-1]]
    for i, peer in enumerate(roster[1:], 2):
        peer.name = f"peer{i:03}"
    full = config(seed, roster, backend)
    seed.check(full, True)
    seed.check(full.replace("peers = { ", 'peers = { overflow = "127.0.0.1:1", '), False)
    check_hosts(roster, full)
    # Bring listeners up in parallel. Waiting on every local admin port
    # before launching the next process makes early voters spend most of
    # the startup window repeatedly dialing peers that have yet to start.
    loop = asyncio.get_running_loop()
    with ThreadPoolExecutor(max_workers=8) as pool:
        await asyncio.gather(*(loop.run_in_executor(pool, node.start, text)
                               for node, text in zip(nodes, sources, strict=True)))

    def observe(node):
        data = node.command("cluster")
        state = data["state"]
        connected = sum(row["connected"] for row in data["peers"])
        assert state["voters"] == voters, (node.name, state["voters"])
        ready = state["ready"] and data["claims"]["ready"] and not state["changing"]
        return node.name, state["leader"], state["term"], connected, ready

    def summary():
        # Sample members close together so an election does not make
        # the first observations stale by the end of a large sweep.
        with ThreadPoolExecutor(max_workers=8) as pool:
            return list(pool.map(observe, nodes))

    def ready(rows):
        return rows[0][1] and all(row[1:3] == rows[0][1:3] and row[3:] == (count - 1, True)
                                  for row in rows)

    rows = await eventually(summary, ready, timeout=60, interval=.25)
    leader = next(node for node in nodes if node.name == rows[0][1])
    assert leader.command("cluster")["admission_slots"] == 255 * 32768
    assert nodes[-1].command("cluster")["slot"] == count
    await eventually(lambda: members(leader), lambda r: all(p["lag"] == 0 for p in r.values()))
    if leader is not nodes[-1]:
        edit(leader, "transfer-leader " + nodes[-1].name)
        await eventually(summary, lambda r: ready(r) and r[0][1] == nodes[-1].name, timeout=30, interval=.25)
    marker(nodes[0], "highest")
    await wait_value(nodes, "highest")
    player = Player(nodes[-1].game, "LastSlot", 767)
    try:
        assert not player.kicked, player.kicked
        await eventually(lambda: nodes[0].command("cluster players"),
                         lambda rows: any(p["name"] == "LastSlot" and p["peer"] == nodes[-1].name for p in rows))
        denied = Player(nodes[0].game, "lastslot", 767)
        try:
            assert denied.kicked and b"already" in denied.kicked, denied.kicked
        finally:
            denied.close()
        player.echo(b"full mesh")
    finally:
        player.close()
    await eventually(summary, ready, interval=.25)
    report(f"{count} voters, {count * (count - 1)} directed routes", [nodes[0], nodes[-1]])
    print("ok full mesh, highest voter bit, leadership transfer, cross-peer player directory and duplicate denial")


async def journal(nodes, backend, mib):
    """Fill and wrap the retention ring, catch up a follower, then lose all source disks."""
    live, target = nodes[:3], nodes[3]

    def settings(node, peers, **options):
        return config(node, peers, backend, **options).replace(
            "jobs = { subjects", f"jobs = {{ max_bytes = {mib * 1048576}, subjects")

    # Each record occupies exactly 1 MiB including the subject and the
    # journal's fixed accounting cost. The last append evicts only record 1.
    def payload(i):
        return record("jobs", i)[:-40]

    for node in live:
        node.start(settings(node, live))
    leader = await converge(live)
    lagging = next(n for n in live if n is not leader)
    lagging.stop()
    # Keep a complete application's other sections beside the journal.
    # At maximum retention the archive must cross the 256 MiB boundary.
    for i in range(8):
        assert leader.command(f"cluster set extra{i} " + "x" * 1024)["queued"]
    await eventually(lambda: leader.command("cluster get extra7"), lambda r: r["value"] == "x" * 1024)
    orphan = leader.root / f"state-{leader.name}" / ("raft.blob." + "f" * 64)
    async with leader.client() as sender:
        for i in range(1, mib + 2):
            assert await append(sender, payload(i)) == i
            if mib >= 16 and i == 8:
                # An offline voter may have an older snapshot waiting in
                # its mailbox. It must not pin unrelated blocks forever.
                orphan.write_bytes(b"interrupted snapshot")
        assert await send_one(sender, consumer(pending=1)) == OK
        assert await fetch(sender) == [(2, 1, payload(2))]
    assert not orphan.exists()
    lagging.start(settings(lagging, live, bootstrap=False))
    # Keep real heartbeat and election timings while allowing a full
    # 256-block snapshot to traverse the encrypted link one block at a time.
    await eventually(lambda: lagging.command("cluster")["state"], lambda state: state["ready"],
                     timeout=max(30, mib), interval=.25)
    await converge(live)
    await eventually(lambda: streams(lagging)["jobs"],
                     lambda s: s["pending"] == 1 and s["first"] == 2 and s["messages"] == mib,
                     timeout=60, interval=.2)
    assert list((lagging.root / f"state-{lagging.name}").glob("raft.blob.*"))
    report(f"{mib} MiB journal", [leader, lagging])
    archive = lagging.root / "portable.rift"
    result = lagging.command(f"cluster backup {archive}")
    assert result["ok"] and result["bytes"] == archive.stat().st_size
    assert result["bytes"] > mib * 1048576
    for node in live:
        node.stop()
        shutil.rmtree(node.root / f"state-{node.name}")

    target.env["RIFT_CLUSTER_TOKEN"] = secrets.token_hex(24)
    text = settings(target, [target], bootstrap=False, group="restored")
    dest = target.root / f"state-{target.name}"
    dest.rmdir()
    target.config.write_text(text)
    restore(target, archive, dest, "restored", True)
    archive.unlink()
    target.start(text)
    await converge([target])
    assert target.command("cluster get extra7")["value"] == "x" * 1024
    async with target.client() as client:
        for i in range(2, mib + 2):
            assert await fetch(client) == [(i, 2 if i == 2 else 1, payload(i))]
            assert await send_one(client, ack(i)) == OK
        assert await fetch(client) == []
    target.stop()
    target.start(text)
    await converge([target])
    async with target.client() as client:
        assert await fetch(client) == []
        assert await append(client, b"continued") == mib + 2
        assert await fetch(client) == [(mib + 2, 1, b"continued")]
    report("Restored and restarted", [target])
    print("ok full journal, snapshot catch-up, follower backup, independent bootstrap, payloads and cursors")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--mesh-size", type=int, default=31, help="3 to 255 voting proxies")
    parser.add_argument("--journal-mib", type=int, default=64, help="retained data, 8 to 256 MiB")
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    if not 3 <= args.mesh_size <= 255 or not 8 <= args.journal_mib <= 256:
        parser.error("expect --mesh-size 3 through 255 and --journal-mib 8 through 256")
    binary = args.binary.resolve(strict=True)
    lobby, games = Backend("lobby", session_seconds=TIMEOUT), Backend("games", session_seconds=TIMEOUT)
    try:
        with network(binary, ["alpha", "bravo", "charlie", "delta"]) as nodes:
            try:
                asyncio.run(asyncio.wait_for(run(nodes, lobby, games, args.rounds), TIMEOUT))
            except BaseException:
                for node in nodes:
                    if node.log.exists():
                        print(node.name, node.log.read_text()[-2048:])
                raise
        with network(binary, [f"peer{i:03}" for i in range(1, args.mesh_size + 1)]) as nodes:
            try:
                asyncio.run(asyncio.wait_for(mesh(nodes, lobby), TIMEOUT))
            finally:
                # Signal all members together so a teardown does not spend
                # one election interval transferring each departing leader.
                for node in nodes:
                    if node.process is not None and node.process.poll() is None:
                        node.process.terminate()
        with network(binary, ["alpha", "bravo", "charlie", "fresh"]) as nodes:
            asyncio.run(asyncio.wait_for(journal(nodes, lobby, args.journal_mib), 1200))
    finally:
        lobby.close()
        games.close()
    assert not lobby.errors and not games.errors, (lobby.errors, games.errors)
    print("ok shared configuration, permission bank, live admissions and learner catch-up")


if __name__ == "__main__":
    main()
