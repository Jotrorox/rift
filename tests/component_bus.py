#!/usr/bin/env python3
"""Exercise the WIT bus calls through a real component, broker and Raft group."""

import argparse
import asyncio
from pathlib import Path
import shutil
import time

from bus_gyr import (
    HOST, OK, ack, consumer, fetch, network, publish, read_frame, send_one,
    service, subscribe, unpack_message,
)
from cluster_gyr import eventually
from cluster_streams import converge, streams
from proxy import Backend, Player


BODY = b"\x00R\xffT"
ANSWER = b"\xff\x00OK"
GRANTS = 'allow = {"bus.subscribe", "bus.request", "bus.publish", "bus.stream-publish"}'


def source(node, nodes, lobby, bootstrap):
    cluster = ""
    storage = 'storage_path = "bus.bin"'
    if len(nodes) > 1:
        storage = "replicated_streams = true"
        peers = ", ".join(f'{n.name} = "{HOST}:{n.peer}"' for n in nodes if n is not node)
        (node.root / f"state-{node.name}").mkdir(exist_ok=True)
        cluster = f'''
  cluster = {{
    peer = "{node.name}", listen = "{HOST}:{node.peer}", peers = {{ {peers} }},
    certificate = "{node.name}.pem", private_key = "{node.name}.key", ca = "ca.pem",
    storage_path = "state-{node.name}", bootstrap = {str(bootstrap).lower()},
  }},'''
    rules = '''
    streams = {
        jobs = { subjects = {"game.job", "game.both"} },
        other = { subjects = {"game.both"} },
        small = { subjects = {"game.small"}, max_payload_bytes = 3 },
    },'''
    component = f'components = {{ bus{node.name} = {{ path = "bus.wasm", {GRANTS} }} }},'
    return node.source(cluster=cluster, callback=component, extra=storage + "," + rules, backend=lobby.port)


async def message(player, expected):
    actual = await asyncio.to_thread(player.message)
    assert expected.encode() in actual, (expected, actual[:200])


async def command(player, args, expected):
    player.command("buscheck " + args)
    await message(player, expected)


async def request(player, reader, args="echo"):
    player.command("buscheck " + args)
    subject, inbox, body = unpack_message(await read_frame(reader))
    assert subject == b"game.echo" and body == BODY and inbox.startswith(b"_INBOX."), (subject, inbox, body)
    return inbox.decode()


async def requests(node, player, peer):
    async with peer.client() as responder:
        reader, keep = await subscribe(responder, "game.echo")
        await eventually(lambda: node.command("bus publish game.echo ready"), lambda row: row["delivered"] == 1)
        assert unpack_message(await read_frame(reader))[2] == b"ready"
        count = node.command("bus")["subscriptions"]
        inbox = await request(player, reader)
        await publish(responder, inbox, ANSWER)
        await message(player, "reply OK")
        if node is peer:
            # A legal maximum timeout is bounded by the current hook.
            # Replies after the former 400 ms cutoff must still arrive.
            slow = await request(player, reader, "maximum")
            await asyncio.sleep(.5)
            await publish(responder, slow, ANSWER)
            await message(player, "reply OK")
            empty = await request(player, reader, "empty")
            await publish(responder, empty, b"")
            await message(player, "reply OK")
            stale = await request(player, reader, "deadline")
            await message(player, "timed out")
            fresh = await request(player, reader)
            assert fresh != stale
            await publish(responder, stale, b"late")
            await publish(responder, fresh, ANSWER)
            await message(player, "reply OK")
            target = await request(player, reader)
            await publish(responder, target, bytes(65536))
            await message(player, "reply exceeds")
            # A requested 5 s timeout must finish inside the 1 s hook budget.
            start = time.monotonic()
            await request(player, reader)
            await message(player, "timed out")
            assert time.monotonic() - start < 1.5
        await eventually(lambda: node.command("bus"), lambda row: row["subscriptions"] == count and not row["queued"])
        keep.close()


async def inspect_broker(node, seq):
    async with node.client() as reader:
        assert await send_one(reader, consumer()) == OK
        assert await fetch(reader) == [(seq, 1, BODY)]
        assert await send_one(reader, ack(seq)) == OK


async def local(nodes, lobby):
    node = nodes[0]
    cfg = source(node, nodes, lobby, False)
    node.check(cfg.replace(GRANTS, ""), False)
    node.check(cfg.replace(', "bus.request"', ""), False)
    node.check(cfg.replace(', "bus.publish"', ""), False)
    node.check(cfg.replace(', "bus.stream-publish"', ""), False)
    node.check(cfg, True)
    node.check(cfg.replace(GRANTS, "background=true, " + GRANTS), True)
    node.start(cfg)
    assert streams(node)["jobs"]["next"] == 1
    player = Player(node.game, "Tester", 767)
    try:
        for action, error in (
            ("invalid", "invalid bus subject"), ("reserved", "authenticated client"),
            ("long", "no responders"), ("overlong", "invalid bus subject"),
            ("zero", "1 through 60000"), ("too-long", "1 through 60000"), ("absent", "no responders"),
            ("self", "handled by this component"), ("missing", "no stream matches"),
            ("ambiguous", "multiple streams"), ("limit", "exceeds stream limit"),
            ("oversized", "payload exceeds the component frame"),
            ("network", "matching player import"),
        ):
            await command(player, action, error)
        await requests(node, player, node)
        await command(player, "put", "stored 1")
        await command(player, "report", "reported 1")
        async with node.client("RIFT_TEST_SERVICE") as user:
            rooms = await service(user, "rift.network.servers", {})
            assert rooms[0]["self_draining"] and rooms[0]["service_state"] == "ROUND", rooms
    finally:
        player.close()
    node.stop()
    node.start(cfg.replace('"bus.request"', '"bus.request", "players.get"'))
    await inspect_broker(node, 1)
    player = Player(node.game, "Tester", 767)
    try:
        await command(player, "network", "Tester")
        await command(player, "put", "stored 2")
        await inspect_broker(node, 2)
    finally:
        player.close()


async def replicated(nodes, lobby):
    # Persistent plugin initialization reads the replicated store before
    # binding administration. Start peers together so they can elect a leader.
    await asyncio.gather(*(asyncio.to_thread(node.start, source(node, nodes, lobby, True))
                           for node in nodes))
    leader = await converge(nodes)
    follower = next(n for n in nodes if n is not leader)
    player = Player(follower.game, "Tester", 767)
    try:
        await requests(follower, player, leader)
        await command(player, "put", "stored 1")
        await inspect_broker(leader, 1)
        for node in nodes:
            await eventually(lambda: streams(node)["jobs"],
                             lambda s: s["replicated"] and s["next"] == 2 and not s["pending"])
        for node in nodes:
            if node is not follower:
                node.stop()
        await eventually(lambda: streams(follower)["jobs"], lambda s: s["unavailable"])
        await command(player, "put", "stream leader unavailable")
        assert streams(follower)["jobs"]["next"] == 2
    finally:
        player.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--guest", type=Path, required=True)
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    guest = args.guest.resolve(strict=True)
    lobby = Backend("lobby")
    try:
        for test, names in ((local, ["alpha"]), (replicated, ["alpha", "bravo", "charlie"])):
            with network(binary, names) as nodes:
                shutil.copyfile(guest, nodes[0].root / "bus.wasm")
                try:
                    asyncio.run(asyncio.wait_for(test(nodes, lobby), 60))
                except BaseException:
                    for node in nodes:
                        if node.log.exists():
                            print(node.name, node.log.read_text()[-2048:])
                    raise
    finally:
        lobby.close()
    assert not lobby.errors, lobby.errors
    print("ok component bus grants, binary requests, timeout cleanup, local and replicated stream publication")


if __name__ == "__main__":
    main()
