"""Verify partition grace, claim fencing, rolling activation and shorter grants."""

import argparse
import asyncio
import selectors
import socket
import threading
import time
from contextlib import ExitStack, closing
from pathlib import Path

from bus_gyr import HOST, network
from cluster_configuration import applied, edit, source, start
from cluster_gyr import active_claims, eventually
from cluster_membership import config
from proxy import Backend, Player

GRACE = 512


class PeerLinks:
    """Pause only the directed QUIC routes. Game and operator traffic stays live."""

    def __init__(self, nodes):
        self.stopped = threading.Event()
        self.isolated = None
        self.origins = {}
        self.resources = ExitStack()
        self.selector = self.resources.enter_context(selectors.DefaultSelector())
        rows = []
        for src in nodes:
            routes = []
            for dest in nodes:
                if src is dest:
                    continue
                sock = self.resources.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
                sock.bind((HOST, 0))
                self.selector.register(sock, selectors.EVENT_READ, (src, dest))
                routes.append(f"{dest.name} = {sock.getsockname()[1]}")
            rows.append(f"{src.name} = {{{', '.join(routes)}}}")
        self.table = "local links = {" + ", ".join(rows) + "}"
        self.worker = threading.Thread(target=self.forward, daemon=True)
        self.worker.start()

    def forward(self):
        while not self.stopped.is_set():
            for key, _ in self.selector.select(.05):
                sock = key.fileobj
                try:
                    data, address = sock.recvfrom(65536)
                except (ConnectionRefusedError, ConnectionResetError):
                    # A datagram may arrive before the next peer starts.
                    continue
                src, dest = key.data
                if self.isolated in (src, dest):
                    continue
                target = (HOST, dest.peer)
                if address == target:
                    if sock in self.origins:
                        sock.sendto(data, self.origins[sock])
                else:
                    self.origins[sock] = address
                    sock.sendto(data, target)

    def close(self):
        self.stopped.set()
        self.worker.join()
        self.resources.close()

    def routes(self, text):
        return (self.table + "\n" + text).replace(".. node.peer end", ".. links[rift.peer][name] end")


async def activated(nodes, grace, hold):
    await eventually(lambda: [n.command("cluster") for n in nodes], lambda states: all(
        s["state"]["features"] & GRACE and not s["limits_pending"] and
        s["effective_partition_grace_ms"] == grace and s["owner_expiry_ms"] == hold
        for s in states))
    # Take a renewal after the new limits entry, before disconnecting a peer.
    await asyncio.sleep(.45)


def duplicate(node):
    with closing(Player(node.game, "Held", 767)) as other:
        assert other.kicked and b"already" in other.kicked, other.kicked


async def isolated(nodes, server, long):
    timeout, grace = (10000, 60000) if long else (2400, 6500)
    with closing(PeerLinks(nodes)) as links:
        text = links.routes(source(nodes, 123)).replace(":25566", f":{server.port}").replace(
            "configuration = true,", "configuration = true, claims = true, "
            f'peer_timeout_ms = {timeout}, partition_grace_ms = {grace}, partition_message = "Lost majority",')
        start(nodes, text)
        await applied(nodes, text, 123)
        await activated(nodes, grace, timeout * 3 // 4 + grace)
        leader = await active_claims(nodes, 0)
        owner, other = (n for n in nodes if n is not leader)
        majority = [leader, other]
        with closing(Player(owner.game, "Held", 767)) as player:
            assert not player.kicked
            await active_claims(nodes, 1)
            links.isolated = owner
            await asyncio.sleep(timeout / 2000 + .35)
            with closing(Player(owner.game, "New", 767)) as newcomer:
                assert newcomer.kicked and b"Lost majority" in newcomer.kicked, newcomer.kicked
            player.echo(b"still playing after logins close")
            duplicate(other)
            links.isolated = None
            await active_claims(nodes, 1)
            player.echo(b"rejoined before expiry")
            await asyncio.sleep(.45)

            links.isolated = owner
            began = time.monotonic()
            await asyncio.sleep(timeout / 1000 + .4)
            player.echo(b"alive past the old reclamation point")
            await active_claims(majority, 1)
            duplicate(leader)
            # Exercise the entire requested grace while keeping the fake
            # backend responsive over the full 60-second operator case.
            deadline = (timeout / 2 + grace) / 1000
            while (remaining := deadline - (time.monotonic() - began)) > 2:
                await asyncio.sleep(min(5, remaining - 2))
                player.echo(b"grace")
                duplicate(other)
            packet, data = player.client.receive()
            elapsed = time.monotonic() - began
            assert packet == player.ids["disconnect"] and b"Lost majority" in data, (packet, data)
            assert deadline - .8 < elapsed < deadline + 2, elapsed
            await active_claims(majority, 0)
            with closing(Player(other.game, "Held", 767)) as replacement:
                assert not replacement.kicked
                links.isolated = None
                await active_claims(nodes, 1)
                replacement.echo(b"old owner did not reclaim the replacement")
        await active_claims(nodes, 0)
        print(f"ok: {grace} ms grace, duplicate fenced, original disconnected in {elapsed:.2f}s", flush=True)


async def shrink(nodes, server):
    # A previous hold longer than an hour also exercises the upgraded
    # snapshot decoder. Only the grace changes, never the peer timeout.
    with closing(PeerLinks(nodes)) as links:
        text = links.routes(source(nodes, 123)).replace(":25566", f":{server.port}").replace(
            "configuration = true,", "configuration = true, claims = true, "
            "peer_timeout_ms = 2400, partition_grace_ms = 7200000,")
        start(nodes, text)
        await applied(nodes, text, 123)
        await activated(nodes, 7200000, 7201800)
        leader = await active_claims(nodes, 0)
        owner, next_leader = (n for n in nodes if n is not leader)
        live = [leader, next_leader]
        with closing(Player(owner.game, "Held", 767)) as held:
            assert not held.kicked
            await active_claims(nodes, 1)
            links.isolated = owner
            # Either voter can require the owner's validation while it still
            # considers that link connected.
            for node in live:
                await eventually(lambda: node.command("cluster"),
                                 lambda s: not next(p for p in s["peers"] if p["name"] == owner.name)["connected"])
            shorter = text.replace("partition_grace_ms = 7200000,", "")
            assert edit(leader, shorter)["applied"]
            await applied(live, shorter, 123)
            await activated(live, 600, 2400)
            at = leader.command("cluster")["limits_index"]
            for i in range(72):
                assert leader.command(f"cluster set grace row-{i}")["queued"]
            await eventually(leader.metrics, lambda m: m["rift_cluster_raft_compacted"] >= at)
            assert leader.command(f"cluster transfer-leader {next_leader.name}")["queued"]
            await eventually(lambda: next_leader.command("cluster"),
                             lambda s: s["state"]["ready"] and s["state"]["leader"] == next_leader.name)
            await asyncio.sleep(2.7)
            held.echo(b"earlier grant still applies")
            duplicate(next_leader)
            links.isolated = None
            await applied(nodes, shorter, 123)
            await active_claims(nodes, 1)
            held.echo(b"connected after shorter grant")
        await active_claims(nodes, 0)
        print("ok: old grace protected through a shorter policy, compaction, election and catch-up", flush=True)


async def rolling(nodes, server, fixture, shared):
    first, second, legacy = nodes
    release = legacy.binary
    requested = "peer_timeout_ms = 10000, partition_grace_ms = 60000,"

    def settings(n, initial):
        return config(n, nodes, server, learners=[legacy], bootstrap=initial).replace(
            "claims = true,", "claims = true, " + requested)

    legacy.binary = fixture
    if shared:
        text = source(nodes, 123).replace(":25566", f":{server.port}").replace(
            "configuration = true,", 'configuration = true, learners = {"legacy"}, claims = true, ' + requested)
        start(nodes, text)
        await applied(nodes, text, 123)
    else:
        for n in nodes:
            n.start(settings(n, True))
    await active_claims(nodes, 0)
    before = first.command("cluster")
    assert not before["state"]["features"] & GRACE
    assert before["partition_grace_ms"] == 60000
    assert before["effective_partition_grace_ms"] == 2500 and before["owner_expiry_ms"] == 10000
    anchors = [(n.root / f"state-{n.name}" / "raft.limits").read_bytes() for n in nodes]
    with closing(Player(first.game, "Held", 767)) as player:
        assert not player.kicked
        await active_claims(nodes, 1)
        legacy.stop()
        legacy.binary = release
        legacy.start(text if shared else settings(legacy, False))
        await activated(nodes, 60000, 67500)
        await active_claims(nodes, 1)
        assert first.command("cluster")["limits_index"] > before["limits_index"]
        assert anchors == [(n.root / f"state-{n.name}" / "raft.limits").read_bytes() for n in nodes]
        player.echo(b"claim survived the rolling upgrade")
        duplicate(second)
        if shared:
            # The numeric grace is identical when explicitly requested and
            # when omitted. Each edit must still commit a distinct policy.
            await applied(nodes, text, 123)
            omitted = text.replace("partition_grace_ms = 60000,", "")
            for cfg, grace, hold in ((omitted, 2500, 10000), (text, 60000, 67500)):
                assert edit(first, cfg)["applied"]
                await applied(nodes, cfg, 123)
                await activated(nodes, grace, hold)
                player.echo(b"live change")
                duplicate(second)
    mode = "shared" if shared else "independent"
    print(f"ok: protocol 6 gates {mode} grace, new policy keeps anchors and live claims", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--fixture", type=Path)
    parser.add_argument("--long", action="store_true", help="use 10s peer timeout and 60s grace")
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    with closing(Backend("lobby", session_seconds=150)) as server:
        if args.fixture:
            for shared in (False, True):
                with network(binary, ("alpha", "bravo", "legacy")) as nodes:
                    asyncio.run(rolling(nodes, server, args.fixture.resolve(strict=True), shared))
        with network(binary, ("alpha", "bravo", "charlie")) as nodes:
            asyncio.run(isolated(nodes, server, args.long))
        with network(binary, ("alpha", "bravo", "charlie")) as nodes:
            asyncio.run(shrink(nodes, server))
        assert not server.errors, server.errors


if __name__ == "__main__":
    main()
