#!/usr/bin/env python3
"""Verify replicated journals, offsets and failover through real QUIC clients."""

import asyncio
from contextlib import AsyncExitStack
import struct
import subprocess

from bus_gyr import (
    BIG, HOST, OK, ack, binary_argument, consumer, failure, fetch, frame, network,
    publish, read_frame, send_one, store, string, unpack_message,
)
from cluster_gyr import eventually


def source(node, nodes, bootstrap, *, listen=True, retained=True):
    peers = ", ".join(f'{other.name} = "{HOST}:{other.peer}"' for other in nodes if other is not node)
    directory = f"state-{node.name}"
    (node.root / directory).mkdir(exist_ok=True)
    cluster = f'''
  cluster = {{
    peer = "{node.name}", group = "durable", listen = "{HOST}:{node.peer}",
    peers = {{ {peers} }},
    certificate = "{node.name}.pem", private_key = "{node.name}.key", ca = "ca.pem",
    storage_path = "{directory}", bootstrap = {str(bootstrap).lower()},
  }},'''
    # Definitions are a set, independent of Lua iteration and declaration order.
    names = ["jobs", "news", "maps", "logs"]
    subjects = ['"game.>"', '"other.>"']
    if node is nodes[1]:
        names.reverse()
        subjects.reverse()
    rules = ", ".join(f'{name} = {{ subjects = {{{", ".join(subjects)}}} }}' for name in names)
    extra = "replicated_streams = true,"
    if retained:
        extra += f' streams = {{ {rules} }},'
    cfg = node.source(cluster=cluster, extra=extra)
    if node is nodes[-1]:
        # A principal cannot inherit rights from the same name on another peer.
        cfg = cfg.replace('subscribe={"game.*", "rift.network.>"}', 'subscribe={"game.somewhere"}')
    if not listen:
        cfg = cfg[:cfg.index("messaging = {")] + "messaging = { " + extra + " }," + cluster + "\n}"
    return cfg


def streams(node):
    return {entry["name"]: entry for entry in node.command("bus streams")}


async def converge(nodes):
    live = {n.name for n in nodes}

    def agree(rows):
        leader = rows[0]["state"]["leader"]
        term = rows[0]["state"]["term"]
        return leader in live and all(
            status["state"]["leader"] == leader and status["state"]["term"] == term
            and status["state"]["ready"]
            and all(peer["connected"] for peer in status["peers"] if peer["name"] in live)
            for status in rows)

    rows = await eventually(lambda: [n.command("cluster") for n in nodes], agree, timeout=20)
    return next(n for n in nodes if n.name == rows[0]["state"]["leader"])


async def committed(nodes, **fields):
    for node in nodes:
        info = await eventually(lambda: streams(node)["jobs"],
                                lambda row: all(row[key] == value for key, value in fields.items()))
        assert info["persistent"] and info["replicated"] and not info["unavailable"], info


async def append(client, value, stream="jobs"):
    reply = await send_one(client, store("game.job", value, stream))
    assert len(reply) == 17 and reply[0] == 11, reply[:100]
    seq, timestamp = struct.unpack_from(">QQ", reply, 1)
    assert timestamp > 1_000_000_000_000
    return seq


async def operations(nodes, leader):
    first, second = [node for node in nodes if node is not leader]
    alpha, _, charlie = nodes
    async with AsyncExitStack() as stack:
        left, right, primary = [await stack.enter_async_context(n.client()) for n in (first, second, leader)]
        viewer, restricted = [await stack.enter_async_context(n.client("RIFT_TEST_VIEW")) for n in (alpha, charlie)]
        failure(await send_one(left, store("game.job", b"", name="missing")), 2)
        failure(await send_one(viewer, store("game.job", b"private")), 1)
        failure(await send_one(viewer, consumer(pattern="game.>")), 1)
        failure(await send_one(right, consumer(wait=0)), 2)
        failure(await send_one(primary, consumer(pending=65537)), 2)
        assert await send_one(left, consumer()) == OK
        assert await send_one(right, consumer()) == OK
        failure(await send_one(right, consumer(wait=999)), 2)
        assert await fetch(primary) == []
        await publish(right, "game.job", b"live only")
        assert await append(left, b"one\x00") == 1
        assert await append(right, b"two") == 2
        # Both followers contend for the same durable work. Each record can
        # only be handed out once until its acknowledgement deadline.
        results = await asyncio.gather(fetch(left, limit=1), fetch(right, limit=1))
        assert sorted(results) == [[(1, 1, b"one\x00")], [(2, 1, b"two")]], results
        assert await fetch(primary) == []
        assert await send_one(primary, ack(2)) == OK
        failure(await send_one(left, ack(2)), 2)
        failure(await send_one(viewer, ack(1)), 2)
        assert await send_one(viewer, consumer(wait=80, pending=1)) == OK
        assert await fetch(viewer) == [(1, 1, b"one\x00")]
        failure(await send_one(restricted, frame(13, string("jobs"), string("worker"), struct.pack(">I", 1))), 1)
        failure(await send_one(restricted, ack(1)), 1)
        delete = frame(16, string("jobs"), string("worker"))
        failure(await send_one(restricted, delete), 1)
        await asyncio.sleep(.1)
        assert await fetch(viewer) == [(1, 2, b"one\x00")]
        assert await send_one(viewer, delete) == OK
        assert await append(primary, b"three") == 3
        assert await fetch(left) == [(3, 1, b"three")]
    await committed(nodes, consumers=1, pending=2, first=1, next=4)
    for node in nodes:
        assert node.metrics()["rift_bus_streams_replicated"] == 1
        state = (node.root / f"state-{node.name}" / "raft.state").read_bytes()
        assert node.env["RIFT_TEST_BUS"].encode() not in state


async def failover(nodes, leader):
    survivors = [node for node in nodes if node is not leader]
    leader.process.kill()
    leader.process.wait(timeout=5)
    leader.process = None
    primary = await converge(survivors)
    secondary = next(n for n in survivors if n is not primary)
    async with secondary.client() as follower, primary.client() as writer:
        # A late acknowledgement from before the election is still valid.
        assert await send_one(follower, ack(3)) == OK
        assert await fetch(follower) == [(1, 2, b"one\x00")]
        assert await fetch(writer) == []
        assert await send_one(writer, ack(1)) == OK
        assert await append(follower, b"four") == 4
        assert await fetch(writer) == [(4, 1, b"four")]
        # Grow the compacted image beyond the former one-MiB Raft frame.
        # The largest public payload must fit with the added peer metadata.
        for stream in ("news", "maps", "logs"):
            assert await append(follower, BIG + BIG, stream) == 1
        await eventually(lambda: primary.metrics(), lambda m: m["rift_cluster_raft_compacted"] > 0)

    # Rejoin the lagging voter without a public listener. It must install
    # every stream plus the pending delivery, even if it missed the commands.
    term = primary.command("cluster")["state"]["term"]
    leader.start(source(leader, nodes, False, listen=False))
    assert await converge(nodes) is primary
    assert primary.command("cluster")["state"]["term"] == term
    await committed(nodes, consumers=1, pending=1, next=5)
    for node in nodes:
        state = streams(node)
        assert all(state[name]["bytes"] == len(BIG) * 2 for name in ("news", "maps", "logs")), state
    async with secondary.client() as client:
        assert await fetch(client) == []  # Replaying a snapshot must preserve the live deadline.
    # Isolate a serving broker. A cold, isolated voter keeps its public
    # listener closed until it has contacted an active majority.
    leader.stop()
    primary.stop()
    await eventually(lambda: streams(secondary)["jobs"], lambda row: row["unavailable"])
    assert secondary.metrics()["rift_bus_streams_unavailable"] == 1
    async with secondary.client() as client:
        assert "unavailable" in failure(await send_one(client, store("game.job", b"lost")), 2)
        assert "unavailable" in failure(await send_one(client, ack(4)), 2)


async def restart(nodes):
    for node in nodes:
        node.stop()
    first = nodes[0]
    wrong = source(first, nodes, False).replace('jobs = { subjects', 'jobs = { max_messages = 16, subjects')
    first.config.write_text(wrong)
    bad = subprocess.run([first.binary, "--config", first.config], cwd=first.root, env=first.env,
                         timeout=5, capture_output=True)
    assert bad.returncode != 0, bad.stderr
    # One restored node can report its state but cannot accept mutations.
    first.start(source(first, nodes, False))
    assert streams(first)["jobs"]["unavailable"]
    assert first.metrics()["rift_bus_streams_unavailable"] == 1
    for node in nodes[1:]:
        node.start(source(node, nodes, False))
    primary = await converge(nodes)
    follower = next(n for n in nodes if n is not primary)
    async with follower.client() as client, primary.client() as writer:
        assert await fetch(client) == [(4, 2, b"four")]
        assert await send_one(writer, ack(4)) == OK
        assert await fetch(writer) == []
        # A non-leader also returns a complete maximum-size delivery.
        assert await send_one(client, consumer().replace(string("jobs"), string("news"))) == OK
        reader, handle = await client.create_stream()
        handle.write(frame(13, string("news"), string("worker"), struct.pack(">I", 1)))
        handle.write_eof()
        body = await read_frame(reader)
        assert body[0] == 14 and unpack_message(b"\x07" + body[21:]) == (b"game.job", b"", BIG + BIG)
        assert await read_frame(reader) == OK
        # Several operations can share one connection without crossing replies.
        seq = await asyncio.gather(*(append(client if i % 2 else writer, bytes([i])) for i in range(16)))
        assert sorted(seq) == list(range(5, 21)), seq
        assert await send_one(writer, frame(16, string("jobs"), string("worker"))) == OK
    await committed(nodes, consumers=0, pending=0, next=21)


async def mixed_streams(nodes, durable):
    grants = ", ".join(['"fixture.%d"' % i for i in range(1023)] + ['"game.>"'])
    for node in nodes:
        cfg = source(node, nodes, True).replace("replicated_streams = true,", "")
        if durable:
            cfg = cfg.replace("jobs = { subjects", 'jobs = { storage_path = "jobs.bin", subjects')
        cfg = cfg.replace('subscribe={"game.>", "rift.events.>"}', 'subscribe={' + grants + '}')
        node.start(cfg)
    leader = await converge(nodes)
    followers = [n for n in nodes if n is not leader]
    async with leader.client() as primary, followers[0].client() as writer, followers[1].client() as reader:
        assert await append(writer, b"temporary", "maps") == 1
        assert await send_one(reader, consumer(stream="maps", pending=65536)) == OK
        assert await fetch(reader, stream="maps", limit=256) == [(1, 1, b"temporary")]
        assert await fetch(primary, stream="maps") == []
        assert await fetch(writer, stream="maps") == []
        assert not streams(leader)["maps"]["persistent"]
        assert streams(leader)["maps"]["pending"] == 1
        for node in followers:
            assert streams(node)["maps"]["messages"] == 0
        if durable:
            assert await append(writer, b"committed") == 1
            assert await send_one(reader, consumer(pending=65536)) == OK
            assert await fetch(primary, limit=256) == [(1, 1, b"committed")]
            await committed(nodes, pending=1, next=2)
    leader.stop()
    await converge(followers)
    async with followers[0].client() as writer, followers[1].client() as reader:
        assert await append(writer, b"fresh", "maps") == 1
        assert await send_one(reader, consumer(stream="maps", pending=1)) == OK
        assert await fetch(reader, stream="maps") == [(1, 1, b"fresh")]
        if durable:
            assert await fetch(reader) == [(1, 2, b"committed")]
            assert await send_one(writer, ack(1)) == OK
            assert not (leader.root / "jobs.bin").exists()


async def test(nodes):
    first = nodes[0]
    first.check(first.source(extra='replicated_streams = true, streams = { jobs = { subjects = {"game.>"} } },'),
                False)
    cfg = source(first, nodes, True)
    first.check(cfg.replace("replicated_streams = true", 'replicated_streams = "true"'), False)
    first.check(cfg.replace("replicated_streams = true", 'replicated_streams = true, storage_path = "bus.bin"'), False)
    first.check(source(first, nodes, True, retained=False), False)
    for node in nodes:
        node.check(source(node, nodes, True), True)
        node.start(source(node, nodes, True))
    leader = await converge(nodes)
    await operations(nodes, leader)
    await failover(nodes, leader)
    await restart(nodes)


def main():
    binary = binary_argument()
    with network(binary, ["alpha", "bravo", "charlie"]) as nodes:
        try:
            asyncio.run(asyncio.wait_for(test(nodes), 100))
        except BaseException:
            for node in nodes:
                if node.log.exists():
                    print(f"--- {node.name} ---\n{node.log.read_text()[-2000:]}")
            raise
    for durable in (False, True):
        with network(binary, ["alpha", "bravo", "charlie"]) as nodes:
            asyncio.run(asyncio.wait_for(mixed_streams(nodes, durable), 60))
    print("ok shared memory streams, mixed storage, wide ACLs and election reset")
    print("ok replicated stream ACLs, concurrent pulls, offsets, failover, snapshot catch-up and restart")


if __name__ == "__main__":
    main()
