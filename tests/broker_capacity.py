#!/usr/bin/env python3
"""Exercise concurrent QUIC sessions, unfinished requests and live subscriptions."""

import argparse
import asyncio
from contextlib import AsyncExitStack
from pathlib import Path

from bus_gyr import (
    OK, failure, frame, network, publish, read_frame, send_one, string,
    subscribe, unpack_message,
)


async def wait_metric(node, key, expected):
    async with asyncio.timeout(10):
        while node.metrics()["rift_bus_" + key] != expected:
            await asyncio.sleep(.025)


async def subscriptions(node, clients, limit):
    pattern = "game." + "a" * 1019
    reply = "_INBOX." + "b" * 1017
    held = []
    # A full-capacity client owns tens of thousands of live Python
    # streams. Allow the broker's normal frame deadline for these runs,
    # including client pauses during collection of that object graph.
    deadline = 30 if limit >= 4096 else 5
    # Keep one connection free for requests at the cap. A SUBSCRIBE must
    # release its frame reservation immediately after registration.
    for start in range(0, limit, 32):
        try:
            held.extend(await asyncio.gather(*(
                subscribe(clients[i // 128], pattern if i + 1 == limit else f"game.item{i}",
                          timeout=deadline)
                for i in range(start, min(start + 32, limit))
            )))
        except (AssertionError, ConnectionError, TimeoutError, asyncio.IncompleteReadError) as error:
            current = node.metrics()
            raise AssertionError(
                f"subscribers after {start}: {current['rift_bus_subscriptions']} registered "
                f"on {current['rift_bus_connections_active']} active connections"
            ) from error
        if limit >= 4096 and len(held) % 4096 == 0:
            print(f"holding {len(held):,} simultaneous subscriptions", flush=True)
    await wait_metric(node, "subscriptions", limit)
    await wait_metric(node, "inflight_bytes", 0)
    publisher = clients[-1]
    too_many = await send_one(publisher, frame(6, string("game.extra"), string("")))
    assert "capacity" in failure(too_many, 2)
    for op in (6, 5):
        body = await send_one(publisher, frame(op, string(pattern + "a"), string("")))
        assert "invalid" in failure(body, 2)
    await publish(publisher, pattern, b"last", reply)
    assert unpack_message(await read_frame(held[-1][0])) == (pattern.encode(), reply.encode(), b"last")
    # Extra client data cancels a registered subscription. The server
    # should release just that slot and allow a new, unrelated subject.
    first, writer = held[0]
    writer.write(b"x")
    writer.write_eof()
    assert await asyncio.wait_for(first.read(), 10) == b""
    await wait_metric(node, "subscriptions", limit - 1)
    reader, replacement = await subscribe(publisher, "game.extra", "eu/" + "q" * 125)
    await publish(publisher, "game.extra", b"reused")
    assert unpack_message(await read_frame(reader)) == (b"game.extra", b"", b"reused")
    await wait_metric(node, "subscriptions", limit)
    replacement.write_eof()
    # A sending FIN leaves a subscription live. Abandoning the reply half
    # must release its slot even when nobody publishes to that subject.
    await publish(publisher, "game.extra", b"after fin")
    assert unpack_message(await read_frame(reader)) == (b"game.extra", b"", b"after fin")
    publisher._quic.stop_stream(replacement.get_extra_info("stream_id"), 0)
    publisher.transmit()
    await wait_metric(node, "subscriptions", limit - 1)
    for i, (_, writer) in enumerate(held[1:], 1):
        writer.write_eof()
        if i % 1024 == 0:
            await asyncio.sleep(0)


async def fill(node, count, limit, pending_clients):
    clients, contexts = [], []

    async def connect():
        context = node.client(idle_timeout=60)
        client = await context.__aenter__()
        contexts.append(context)
        clients.append(client)

    async def keep_alive():
        # A slow test runner can spend longer than the broker's idle
        # timeout on a thousand TLS handshakes. Keep existing sessions live.
        while True:
            await asyncio.sleep(15)
            for start in range(0, len(clients), 10):
                await asyncio.gather(*(client.ping() for client in clients[start:start + 10]))

    heartbeat = asyncio.create_task(keep_alive())
    try:
        # Keep the entire batch open. Limit simultaneous TLS handshakes so a
        # burst of UDP packets cannot fill a small host receive buffer.
        for start in range(0, count, 10):
            async with asyncio.TaskGroup() as group:
                for _ in range(start, min(start + 10, count)):
                    group.create_task(connect())
        before = node.metrics()
        assert before["rift_bus_connections_active"] == count, before
        payload = frame(5, string("game.capacity"), string(""), b"x")
        pending = []
        for start in range(0, pending_clients, 8):
            for client in clients[start:min(pending_clients, start + 8)]:
                for _ in range(128):
                    reader, writer = await client.create_stream()
                    writer.write(payload[:-1])
                    pending.append((reader, writer))
            # Seeing every reserved body rules out a client-side stream backlog.
            await asyncio.sleep(0)
            await wait_metric(node, "inflight_bytes", (len(payload) - 4) * len(pending))
            if len(pending) % 8192 == 0:
                print(f"holding {len(pending):,} simultaneous unfinished requests", flush=True)
        # Complete in bounded batches to avoid a single large packet burst.
        for start in range(0, len(pending), 1024):
            batch = pending[start:start + 1024]
            for _, writer in batch:
                writer.write(payload[-1:])
                writer.write_eof()
            assert await asyncio.gather(*(read_frame(r) for r, _ in batch)) == [OK] * len(batch)
        await wait_metric(node, "inflight_bytes", 0)
        for start in range(0, count, 16):
            await asyncio.gather(*(publish(c, "game.capacity", b"x") for c in clients[start:start + 16]))
        metrics = node.metrics()
        assert metrics["rift_bus_connections_active"] == count
        # Internal broker events can also be published while the test runs.
        assert metrics["rift_bus_published_total"] - before["rift_bus_published_total"] >= count + len(pending), metrics
        pending.clear()
        await subscriptions(node, clients, limit)
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
        # Send close datagrams in bounded groups, as for the handshakes.
        # A UDP receive queue can otherwise discard the end of the burst.
        for start in range(0, len(contexts), 32):
            await asyncio.gather(*(c.__aexit__(None, None, None) for c in contexts[start:start + 32]))
    await wait_metric(node, "connections_active", 0)
    await wait_metric(node, "subscriptions", 0)


async def federated(nodes):
    # The final subscription only exists beyond a 512 KiB cluster frame.
    # Receiving it proves the complete interest update was installed.
    from cluster_gyr import eventually
    from managed_peers import membership

    left, right = nodes
    for node in nodes:
        node.start(node.source(cluster=membership(node, nodes, "")))
    async with left.client() as publisher, AsyncExitStack() as stack:
        held = []
        last = ""
        for _ in range(5):
            client = await stack.enter_async_context(right.client(idle_timeout=30))
            patterns = [f"game.{i:04d}." + "x" * 1014 for i in range(len(held), len(held) + 104)]
            held.extend(await asyncio.gather(*(subscribe(client, pat) for pat in patterns)))
            last = patterns[-1]
        marker, sender = await subscribe(client, "game.marker", "workers/" + "q" * 120)
        await eventually(lambda: left.command("bus publish game.marker ready"),
                         lambda row: row["delivered"] == 1)
        assert unpack_message(await read_frame(marker))[2] == b"ready"
        await publish(publisher, last, b"segmented")
        assert unpack_message(await read_frame(held[-1][0])) == (last.encode(), b"", b"segmented")
        sender.write_eof()
        for _, writer in held:
            writer.write_eof()
    await wait_metric(right, "subscriptions", 0)
    await eventually(lambda: left.command("bus publish game.marker cleared"),
                     lambda row: row["delivered"] == 0)
    assert left.command("cluster")["peers"][0]["connected"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--connections", type=int, default=130)
    parser.add_argument("--pending-clients", type=int, default=1,
                        help="clients that each hold 128 unfinished requests at the same time")
    parser.add_argument("--subscriptions", type=int, help="live slots to hold (default up to 513)")
    args = parser.parse_args()
    if not 1 <= args.connections <= 1024:
        parser.error("--connections must be in 1..1024")
    if not 1 <= args.pending_clients <= args.connections:
        parser.error("--pending-clients must be between 1 and --connections")
    available = min(65536, args.connections * 128 - 2)
    limit = min(513, available) if args.subscriptions is None else args.subscriptions
    if not 1 <= limit <= available:
        parser.error(f"--subscriptions must be in 1..{available} with the selected connection count")
    with network(args.binary.resolve(), ["one"]) as (node,):
        node.check(node.source(extra="max_connections=1025,"), False)
        node.check(node.source(extra="max_streams_per_connection=129,"), False)
        node.check(node.source(extra="max_connections=1024, max_streams_per_connection=128,"), True)
        node.check(node.source(extra="max_subscriptions=65537,"), False)
        node.check(node.source(extra="subscription_capacity=1025,"), False)
        node.check(node.source(extra="max_subject_bytes=1025,"), False)
        extra = f"max_subscriptions={limit},"

        if args.connections > 256:
            extra += "max_connections_per_principal=1024, max_connections_per_address=1024,"
        if args.pending_clients > 1:
            extra += "io_timeout_ms=120000,"
        node.start(node.source(extra=extra).replace(
            'subscribe={"game.>", "rift.events.>"}',
            'subscribe={"game.>", "_INBOX.>", "rift.events.>"}',
        ))
        asyncio.run(fill(node, args.connections, limit, args.pending_clients))
    print(f"ok: {args.connections} authenticated broker clients, "
          f"{args.pending_clients * 128} concurrent request streams and {limit} live subscriptions")
    with network(args.binary.resolve(), ["left", "right"]) as nodes:
        asyncio.run(federated(nodes))
    print("ok: split interest snapshot, remote 1024-byte subject and empty update")


if __name__ == "__main__":
    main()
