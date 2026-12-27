#!/usr/bin/env python3
"""Exercise full login waves, concurrent packet isolation and identity reuse on loopback."""

import argparse
import asyncio
import errno
from contextlib import AsyncExitStack
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile

from bench import (FINISHED, PROBE, ROOT, fixture_server, handshake, login_name, login_start,
                   login_success, metrics, packet, positive_int, process_sample, proxy_for, read_frame)


def resident(pid):
    if sys.platform == "darwin":
        rss = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)])
        return f"{int(rss) / 1024:.1f} MiB"
    sample = process_sample(pid)
    return f"{sample['rss_mib']:.1f} MiB" if sample else "unavailable"


async def close(writer):
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass


async def echo(reader, writer):
    try:
        await read_frame(reader)
        name = login_name(await read_frame(reader))
        writer.write(login_success(name))
        await writer.drain()
        while True:
            data = await read_frame(reader)
            if data == b"\x7f" + PROBE:
                writer.write(FINISHED)
                await writer.drain()
                return
            writer.write(packet(data))
            await writer.drain()
    except (asyncio.IncompleteReadError, OSError):
        pass
    finally:
        await close(writer)


async def connect(port, index, slots, source, alternate):
    sock = socket.socket()
    sock.setblocking(False)
    try:
        if source:
            # A local service may already own a port in a large test wave.
            # Skip only occupied ports, leaving every other error visible.
            for candidate in range(source + index, 65536):
                try:
                    sock.bind(("127.0.0.1", candidate))
                    break
                except OSError as exc:
                    if exc.errno != errno.EADDRINUSE or candidate == 65535:
                        raise
        await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", port))
        reader, writer = await asyncio.open_connection(sock=sock)
    except BaseException:
        sock.close()
        raise
    slots[index] = reader, writer
    name = f"Player{index:05}"
    writer.write((handshake(port, host="v6.test") if alternate else handshake(port)) + login_start(name))
    await writer.drain()
    response = await read_frame(reader)
    if packet(response) != login_success(name):
        raise AssertionError(f"unexpected login response for {name}: {response[:120]!r}")


async def probe(index, client, wave, tick):
    reader, writer = client
    # Each reply identifies the player, the re-used slot and the current round.
    data = b"\x7f" + struct.pack(">III", index, wave, tick)
    writer.write(packet(data))
    await writer.drain()
    if await read_frame(reader) != data:
        raise AssertionError(f"packet mismatch for player {index}, wave {wave}, tick {tick}")


async def finish(client):
    reader, writer = client
    writer.write(packet(b"\x7f" + PROBE))
    await writer.drain()
    if packet(await read_frame(reader)) != FINISHED or await reader.read(1):
        raise AssertionError("incorrect terminal packet or trailing bytes")
    await close(writer)


def check(values, online, total, rejected):
    expected = {"rift_connections_active": online, "rift_players_reserved": online,
                "rift_players_active": online, "rift_logins_total": total,
                "rift_login_duration_seconds_count": total,
                'rift_login_duration_seconds_bucket{le="+Inf"}': total,
                "rift_connections_completed_total": total - online + rejected, "rift_players_queued": 0,
                "rift_connections_rejected_total": rejected, "rift_login_failures_total": 0,
                "rift_backend_failures_total": 0, "rift_plugin_failures_total": 0}
    mismatch = {k: (values.get(k), n) for k, n in expected.items() if values.get(k) != n}
    if mismatch:
        raise AssertionError(f"unexpected counts (actual, expected): {mismatch}")


async def overflow(port):
    # The next admission must fail without affecting any existing streams.
    async with asyncio.timeout(5):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            if await reader.read(1):
                raise AssertionError("traffic received on an excess connection")
        except ConnectionResetError:
            pass
        finally:
            await close(writer)


async def wave(args, pid, port, monitor, number):
    n = args.players
    slots = [None] * n
    try:
        for start in range(0, n, args.batch):
            async with asyncio.timeout(15), asyncio.TaskGroup() as group:
                for i in range(start, min(start + args.batch, n)):
                    group.create_task(connect(port, i, slots, args.source_port, args.dual and i % 2))
        await overflow(port)
        check(metrics(monitor), n, n * number, number)
        print(f"wave {number} connected {n} players, proxy RSS {resident(pid)}", flush=True)
        for tick in range(args.rounds):
            async with asyncio.timeout(30), asyncio.TaskGroup() as group:
                for i, client in enumerate(slots):
                    group.create_task(probe(i, client, number, tick))
        async with asyncio.timeout(30), asyncio.TaskGroup() as group:
            for client in slots:
                group.create_task(finish(client))
        async with asyncio.timeout(10):
            while (values := metrics(monitor))["rift_connections_active"]:
                await asyncio.sleep(.01)
        check(values, 0, n * number, number)
        print(f"wave {number} drained all players, proxy RSS {resident(pid)}", flush=True)
    except BaseException:
        connected = sum(client is not None for client in slots)
        print(f"wave {number} interrupted after opening {connected} of {n} sockets", file=sys.stderr)
        try:
            values = metrics(monitor)
            print({k: v for k, v in values.items() if k.startswith(
                ("rift_connections_", "rift_players_", "rift_logins_", "rift_backend_failures"))},
                file=sys.stderr, flush=True)
        except OSError:
            pass
        for client in slots:
            if client:
                client[1].transport.abort()
        # Let both fixture endpoints respond to EOF before waiting for Rift to exit.
        await asyncio.gather(*(close(client[1]) for client in slots if client))
        raise


async def run(args):
    async with AsyncExitStack() as stack:
        server = await stack.enter_async_context(await fixture_server(echo))
        alternate = None
        if args.dual:
            second = await stack.enter_async_context(await asyncio.start_server(echo, "::1", 0, backlog=4096))
            alternate = second.sockets[0].getsockname()[1]
        backend = server.sockets[0].getsockname()[1]
        with tempfile.TemporaryDirectory(prefix="rift-stress-") as work:
            with proxy_for(args.binary.resolve(strict=True), Path(work), "rift", backend, 0, args.players, alternate=alternate) as proxy:
                pid, port, monitor, log, _ = proxy
                try:
                    print(f"initial proxy RSS {resident(pid)}", flush=True)
                    for number in range(1, args.waves + 1):
                        await wave(args, pid, port, monitor, number)
                except BaseException:
                    print(log.read_text()[-2000:], file=sys.stderr)
                    raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / ("rift.exe" if os.name == "nt" else "rift"))
    parser.add_argument("--players", type=positive_int, default=1024)
    parser.add_argument("--waves", type=positive_int, default=2)
    parser.add_argument("--batch", type=positive_int, default=64)
    parser.add_argument("--rounds", type=positive_int, default=3)
    parser.add_argument("--dual", action="store_true", help="split backend connections between IPv4 and IPv6")
    parser.add_argument("--source-port", type=positive_int, default=None,
                        help="bind client sockets starting here, skipping occupied ports")
    args = parser.parse_args()
    if args.players > 16384:
        parser.error("--players must be at most 16384")
    if args.source_port and (args.source_port < 1024 or args.source_port + args.players > 65536):
        parser.error("client source ports must stay in the range 1024..65535")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
