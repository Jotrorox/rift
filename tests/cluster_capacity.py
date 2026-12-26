#!/usr/bin/env python3
"""Exercise large Raft checkpoints and report memory across replica restarts.

Run separately from timing-sensitive suites. This starts four proxies and
two loopback game fixtures. All state, trust material and listeners are local.
"""

import argparse
import asyncio
from pathlib import Path
import time

from bus_gyr import BIG, HOST, OK, ack, consumer, fetch, network, send_one
from cluster_configuration import applied
from cluster_gyr import eventually, queues_ready
from cluster_streams import append, converge, streams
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
    rules = ", ".join(f'{name} = {{ subjects = {{"game.>"}} }}' for name in NAMES)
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
        size = (node.root / f"state-{node.name}" / "raft.state").stat().st_size
        rows.append(f"{node.name} {resident(node.process.pid)} RSS, {size / 1048576:.2f} MiB on disk")
    print(f"{label} | " + " | ".join(rows), flush=True)


async def verify(nodes, cfg, seq, revision):
    await converge(nodes)
    await applied(nodes, cfg, 64)
    await queues_ready(nodes, reserved=2, waiting=1)
    for node in nodes:
        await eventually(lambda: node.command("perms"), lambda p: p["revision"] == revision)
        state = streams(node)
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
            assert "Queued" in reply, reply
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    lobby, games = Backend("lobby", session_seconds=TIMEOUT), Backend("games", session_seconds=TIMEOUT)
    try:
        with network(args.binary.resolve(strict=True), ["alpha", "bravo", "charlie", "delta"]) as nodes:
            try:
                asyncio.run(asyncio.wait_for(run(nodes, lobby, games, args.rounds), TIMEOUT))
            except BaseException:
                for node in nodes:
                    if node.log.exists():
                        print(node.name, node.log.read_text()[-2048:])
                raise
    finally:
        lobby.close()
        games.close()
    assert not lobby.errors and not games.errors, (lobby.errors, games.errors)
    print("ok full journals, shared configuration, permission bank, live admissions and learner catch-up")


if __name__ == "__main__":
    main()
