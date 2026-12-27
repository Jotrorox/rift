#!/usr/bin/env python3
"""Exercise all 254 ordered remote routes on one live proxy.

The Gyr fixture uses the same QUIC library as Rift. The Python side issues
temporary credentials, builds an independent founding-roster fingerprint,
and checks the public cluster report throughout a rolling reconnection.
The default run also tests frame size boundaries and renewal of a live
claim through three leadership transfers with 252 offline learners.

    python tests/cluster_routes.py --binary build/rift --gyr gyr \
        --std build/.rift-std/std
"""
import argparse
import asyncio
from contextlib import closing
import hashlib
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

from bus_gyr import HOST, Proxy, addresses, high_slot_members, identities, network, string
from cluster_gyr import active_claims
from cluster_membership import config, converge, edit
from proxy import Backend, Player


PROJECT = """\
[project]
name = "routes"

[target]
host = "native"

[memory]
stacks = { peers = "256 MB" }

[deps]
quic = { lib = "quic" }

[std]
features = { net = ["tls"] }
"""


def membership(names):
    """Match a volatile default group with no witnesses or durable features."""
    voters = (1 << len(names)) - 1
    mask = b"".join(struct.pack(">Q", (voters >> (64 * i)) & ((1 << 64) - 1))
                    for i in range(4))
    body = (string("rift") + b"membership-v4" + bytes([255, len(names)])
            + mask + bytes(32) + b"".join(string(name) for name in names)
            + bytes(2) + struct.pack(">QQQ", 0, 10_000_000, 60_000_000)
            + bytes(4) + string(""))
    return hashlib.sha256(body).digest()


def build(root, node, peers, gyr, std):
    (root / "src").mkdir()
    shutil.copyfile(Path(__file__).parent / "fixtures" / "cluster-routes.gyr", root / "src" / "main.gyr")
    (root / "gyr.toml").write_text(PROJECT)
    (root / "ports").write_bytes(b"".join(struct.pack(">H", port) for port in peers.values()))
    (root / "target").write_text(f"{HOST}:{node.peer}")
    (root / "token").write_text(node.env["RIFT_CLUSTER_TOKEN"])
    (root / "membership").write_bytes(membership([node.name, *peers]))
    command = [gyr, "build", "--release", "--host", "native"]
    if sys.platform == "linux":
        command.extend(["--wake", "epoll"])
    if std:
        command.extend(["--std", std])
    subprocess.run([*command, "-o", "neighbors", "."], cwd=root, check=True)
    return root / "neighbors"


def source(node, peers, backend):
    roster = ", ".join(f'{name} = "{HOST}:{port}"' for name, port in peers.items())
    return f"""
return {{
  listeners = {{ public = "{HOST}:{node.game}" }},
  backends = {{ lobby = "{HOST}:{backend.port}" }},
  routes = {{ public = "lobby" }},
  admin = {{ listen = "{HOST}:{node.admin}" }},
  cluster = {{
    peer = "{node.name}", listen = "{HOST}:{node.peer}",
    certificate = "{node.name}.pem", private_key = "{node.name}.key", ca = "ca.pem",
    peers = {{ {roster} }},
  }}
}}
"""


def room_for_sockets(n):
    # The helper owns one listener and two generations of client sockets.
    try:
        import resource
    except ImportError:
        return
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    needed = 3 * n + 64
    if soft != resource.RLIM_INFINITY and soft < needed:
        resource.setrlimit(resource.RLIMIT_NOFILE, (needed, hard))


def exercise(root, args, count, backend):
    room_for_sockets(count)
    bus, cluster, *ports = addresses(count + 2, socket.SOCK_DGRAM)
    node = Proxy(args.binary.resolve(), root, "p1000", addresses(2), [bus, cluster])
    peers = {f"p{1001 + i}": port for i, port in enumerate(ports)}
    identities(root, [node.name, "routes"])
    command = build(root, node, peers, args.gyr, args.std)
    log = root / "routes.log"
    with log.open("wb") as stream:
        helper = subprocess.Popen([command], cwd=root, stdout=stream, stderr=stream)
    player = None
    try:
        until = time.monotonic() + 15
        while "ready\n" not in log.read_text():
            assert helper.poll() is None and time.monotonic() < until, log.read_text()
            time.sleep(.025)
        node.start(source(node, peers, backend))
        until = time.monotonic() + 60
        all_up = False
        stable = None
        while time.monotonic() < until:
            assert helper.poll() is None, (log.read_text(), node.log.read_text())
            rows = node.command("cluster")["peers"]
            assert [row["name"] for row in rows] == list(peers)
            up = sum(row["connected"] and row["inbound"] and row["outbound"] for row in rows)
            markers = set(log.read_text().splitlines())
            if not all_up and up == count and "authenticated" in markers:
                all_up = True
                player = Player(node.game, "RoutePlayer", 767)
                assert not player.kicked, player.kicked
                player.echo(b"full player directory")
            if player and "joined" in markers:
                player.close()
                player = None
            if "left" in markers and not (root / "observed").exists():
                (root / "observed").touch()
            if all_up:
                assert up == count, ([row for row in rows if not row["connected"]][:3], log.read_text())
            if "overlap" in markers and not (root / "introduce").exists():
                # All replacement TLS handshakes have finished. The first
                # generation remains live until application introductions.
                assert all_up and up == count
                assert "transferred" in markers, log.read_text()
                if count >= 32:
                    assert {"holding", "contended"} <= markers, log.read_text()
                (root / "introduce").touch()
            if all_up and "replaced" in markers:
                if stable is None:
                    stable = time.monotonic()
                if time.monotonic() - stable > 1:
                    assert all(row["connections"] == 1 for row in rows), "outbound route flapped"
                    if count == 1:
                        assert "limits" in markers
                        print("PASS 8 MiB payload accepted and 8 MiB + 1 byte rejected")
                    pressure = "32 simultaneous large messages" if up >= 32 else "a fragmented roster"
                    assert not backend.errors, backend.errors
                    print(f"PASS {up} inbound + {up} outbound routes, player join and leave, "
                          f"{2 * up} concurrent inbound connections during replacement and {pressure}")
                    return
            time.sleep(.1)
        raise AssertionError((up, [row for row in rows if not row["connected"]][:3],
                              log.read_text(), node.log.read_text()))
    finally:
        if player:
            player.close()
        helper.terminate()
        helper.wait(timeout=5)
        node.stop()


async def leader_renewal(nodes, backend):
    """A new leader must preempt a slow routine presence deadline."""
    dormant = high_slot_members(nodes)[:-len(nodes)]
    roles = {n.name: "voter" for n in nodes}
    for node in nodes:
        cfg = config(node, [*nodes, *dormant], backend, learners=dormant)
        node.start(cfg.replace("claims = true,", "claims = true, peer_timeout_ms = 2000, partition_grace_ms = 0,"))
    leader = await converge(nodes, roles)
    assert [n.command("cluster")["id"] for n in nodes] == [253, 254, 255]
    owner = next(n for n in nodes if n is not leader)
    with closing(Player(owner.game, "Remain", 767)) as player:
        assert not player.kicked, player.kicked
        await active_claims(nodes, 1)
        # Alternate leadership between the two non-owners. With the
        # shortest allowed timeout and no grace, the owner loses its
        # session after one second unless it renews with the new leader.
        for _ in range(3):
            target = next(n for n in nodes if n is not owner and n is not leader)
            await asyncio.sleep(.2)
            edit(leader, f"transfer-leader {target.name}")
            leader = await converge(nodes, roles, leader=target)
            await active_claims(nodes, 1)
            for _ in range(11):
                player.echo(b"renew")
                assert not owner.command("cluster")["partitioned"]
                await asyncio.sleep(.2)
            await active_claims(nodes, 1)
    await active_claims(nodes, 0)
    print("PASS slots 253-255, three leadership transfers with a live claim, 2 s timeout and zero grace")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--gyr", default="gyr")
    parser.add_argument("--std", type=Path)
    parser.add_argument("--peers", type=int, help="run only one route count, skipping the durable leadership test")
    options = parser.parse_args()
    if options.peers is not None and not 1 <= options.peers <= 254:
        parser.error("--peers must be between 1 and 254")
    options.gyr = shutil.which(options.gyr) or options.gyr
    if Path(options.gyr).exists():
        options.gyr = Path(options.gyr).resolve()
    if options.std:
        options.std = options.std.resolve()
    for size in ([options.peers] if options.peers else [1, 254]):
        with tempfile.TemporaryDirectory(prefix="rift-routes-") as directory:
            with closing(Backend("lobby", session_seconds=90)) as lobby:
                exercise(Path(directory), options, size, lobby)
    if options.peers is None:
        with closing(Backend("lobby", session_seconds=90)) as lobby:
            with network(options.binary.resolve(), ["alpha", "bravo", "charlie"]) as live:
                asyncio.run(asyncio.wait_for(leader_renewal(live, lobby), 90))
