#!/usr/bin/env python3
"""Exercise SQL recovery on an empty, disposable loopback database.

Set RIFT_TEST_POSTGRES_URL or RIFT_TEST_MARIADB_URL as in database_gyr.py.
Use --postgres and/or --mariadb. For TLS set RIFT_TEST_DATABASE_CA as
needed. COMMIT fault tests require explicit plaintext loopback URLs.
"""
import argparse
import asyncio
import base64
import http.client
import json
import os
import select
import signal
import socket
import sqlite3
import subprocess
import threading
from contextlib import closing, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote, urlsplit

from database_gyr import controller, copy, process, wait_ready, wait_standby
from managed_gyr import await_condition, free_range


class Relay:
    """Forward a single controller's SQL connection and inject transport loss."""

    def __init__(self, backend, url, directory=None):
        parts = urlsplit(url)
        assert parts.hostname in ("localhost", "127.0.0.1"), "use an isolated loopback database"
        self.pg = backend == "postgres"
        self.plain = parts.query == ("sslmode=disable" if self.pg else "require_ssl=false")
        self.target = ("127.0.0.1", parts.port or (5432 if self.pg else 3306))
        authority = parts.netloc.rsplit("@", 1)[0]
        if directory is not None:
            assert self.plain
            address = directory / (f".s.PGSQL.{self.target[1]}" if self.pg else "maria.sock")
            self.listener = socket.socket(socket.AF_UNIX)
            self.listener.bind(str(address))
            self.listener.listen()
            path = quote(str(directory if self.pg else address), safe="")
            query = f"host={path}&port={self.target[1]}&target_session_attrs=read-write" if self.pg else f"socket={path}"
            self.url = parts._replace(netloc=f"{authority}@", query=query).geturl()
        else:
            self.listener = socket.create_server(("127.0.0.1", 0))
            self.url = parts._replace(netloc=f"{authority}@{parts.hostname}:{self.listener.getsockname()[1]}").geturl()
        self.listener.settimeout(.1)
        self.stopped = threading.Event()
        self.offline = threading.Event()
        self.fault = None
        self.orphan = None
        self.commits = 0
        self.connections = 0
        self.refused = 0
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def close(self):
        self.stopped.set()
        self.thread.join(timeout=3)
        if self.orphan:
            self.orphan.close()
        self.listener.close()
        assert not self.thread.is_alive()

    def serve(self):
        while not self.stopped.is_set():
            with suppress(OSError):
                client, _ = self.listener.accept()
                with client:
                    if self.offline.is_set():
                        self.refused += 1
                        continue
                    with socket.create_connection(self.target, timeout=2) as server:
                        self.connections += 1
                        self.forward(client, server)

    def forward(self, client, server):
        # PostgreSQL sends a Parse for an unnamed statement. MariaDB sends
        # COM_QUERY. Retain only enough overlap for a split command marker.
        marker = b"\0COMMIT\0" if self.pg else b"\x03COMMIT"
        previous = b"SELECT token FROM"
        tail = b""
        withheld = b""
        after = False
        while not self.offline.is_set() and not self.stopped.is_set():
            if self.fault in ("half-open", "release"):
                # The controller sees EOF. The server still sees a live
                # socket and keeps the original session lock.
                self.orphan = server.dup()
                self.fault = "release-on-query" if self.fault == "release" else None
                return
            for source in select.select([client, server], [], [], .025)[0]:
                data = source.recv(65536)
                if not data:
                    return
                if source is client:
                    if self.fault == "release-on-query" and previous in tail + data:
                        # The stale socket expires between a busy lock
                        # result and the check for its previous holder.
                        self.orphan.shutdown(socket.SHUT_WR)
                        while self.orphan.recv(65536):
                            pass
                        self.orphan.close()
                        self.fault = None
                    if self.plain and marker in tail[1 - len(marker):] + data:
                        self.commits += 1
                        if self.fault == "before":
                            self.fault = None
                            return
                        after = self.fault in ("after", "unknown")
                    tail = (tail + data)[1 - len(previous):]
                    server.sendall(data)
                elif after:
                    # Lose a genuine COMMIT acknowledgement, never an
                    # earlier ParseComplete or BindComplete packet.
                    withheld += data
                    if (self.pg and b"COMMIT\0" in withheld or
                            not self.pg and len(withheld) >= 5 and withheld[4] == 0):
                        if self.fault == "unknown":
                            self.offline.set()
                        self.fault = None
                        return
                else:
                    client.sendall(data)


def paused(proxy):
    status = proxy.request(endpoint="/api/status")
    if status["admission"] != "database":
        return False
    assert not status["ready"]
    return True


def ready(port):
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=3)) as probe:
        probe.request("GET", "/ready")
        response = probe.getresponse()
        assert response.status in (200, 503)
        assert json.loads(response.read()) == {"ready": response.status == 200}
        return response.status == 200


def settings(backend):
    config = f"backend='{backend}',url_env='DB_URL',timeout_ms=1500"
    if ca := os.environ.get("RIFT_TEST_DATABASE_CA"):
        config += f",ca={json.dumps(str(Path(ca).resolve()))}"
    return config


def run(binary, backend, root, url):
    base = free_range(8)
    config = settings(backend)
    # Exercise SQL over a real local-domain socket before the TCP tests.
    # A transport close must also reacquire and fence a local connection.
    if os.name == "posix" and urlsplit(url).query in ("sslmode=disable", "require_ssl=false"):
        with TemporaryDirectory(prefix="rift-sql-", dir="/tmp") as work, closing(Relay(backend, url, Path(work))) as local:
            proxy = controller(binary, root / "socket", base, base + 6, config, {"DB_URL": local.url})
            proxy.check()
            with proxy.running():
                before = local.connections
                local.offline.set()
                await_condition(lambda: paused(proxy))
                local.offline.clear()
                await_condition(lambda: local.connections > before and not paused(proxy))
                assert not proxy.request()["servers"]
        print(f"ok: {backend} Unix socket check, startup and reconnect")

    with closing(Relay(backend, url)) as relay:
        if relay.pg:
            # Try an unavailable endpoint before the primary, including
            # after an interruption. Keep TLS hostname verification active.
            parts = urlsplit(relay.url)
            auth, host = parts.netloc.rsplit("@", 1)
            query = (parts.query + "&" if parts.query else "") + "target_session_attrs=read-write"
            relay.url = parts._replace(netloc=f"{auth}@127.0.0.1:{free_range(1)},{host}", query=query).geturl()
        first = controller(binary, root / "first", base, base + 6, config, {"DB_URL": relay.url})
        second = controller(binary, root / "second", base + 2, base + 6, config, {"DB_URL": url})
        spare = controller(binary, root / "spare", base + 4, base + 6,
                           config + ",standby=true", {"DB_URL": relay.url})
        with first.running() as owner:
            assert not first.request()["servers"], "use an empty database"
            prior = relay.connections
            relay.fault = "half-open"
            await_condition(lambda: relay.connections >= prior + 2)
            assert paused(first) and relay.orphan
            relay.orphan.close()
            await_condition(lambda: not paused(first))
            if relay.plain:
                prior = first.log.read_text().count("ownership verified")
                relay.fault = "release"
                await_condition(lambda: owner.poll() is not None
                                or first.log.read_text().count("ownership verified") > prior)
                assert relay.fault is None and owner.poll() is None, first.log.read_text()
                await_condition(lambda: not paused(first))
                for fault, attempts in (("after", 1), ("before", 2)):
                    prior = relay.commits
                    relay.fault = fault
                    first.request("create arena")
                    assert relay.fault is None
                    assert relay.commits == prior + attempts, (fault, prior, relay.commits)
                assert first.request()["groups"][0]["instances"] == 2
            first.request("perms user Alice permission set before")
            relay.offline.set()
            await_condition(lambda: paused(first))
            with socket.create_connection(("127.0.0.1", first.front), timeout=1) as game, suppress(ConnectionResetError):
                assert not game.recv(1), "admitted a new game connection while offline"
            first.request("perms user Alice permission set rejected", success=False)
            first.request("group stop arena", success=False)
            assert owner.poll() is None
            # Wait through multiple retry intervals with status still live.
            await_condition(lambda: relay.refused >= 3)
            assert paused(first)
            relay.offline.clear()
            await_condition(lambda: not paused(first))
            assert owner.poll() is None
            first.request("perms user Alice permission set recovered")
            assert "ownership verified" in first.log.read_text()
        with second.running():
            assert second.request()["groups"][0]["enabled"]
            if relay.plain:
                assert second.request()["groups"][0]["instances"] == 2
            for node in ("before", "recovered", "rejected"):
                result = second.request("perms check Alice " + node)["message"]
                assert result.endswith(" = " + ("undefined" if node == "rejected" else "true")), result
        print(f"ok: {backend} reconnect, unavailable writes and durable recovery"
              + (", lost COMMIT and rollback" if relay.plain else " over TLS"))

        # An owner that took over AND exited during the outage can no
        # longer be detected by the session lock alone.
        for active in (False, True):
            with process(first) as stale:
                wait_ready(first, stale)
                relay.offline.set()
                await_condition(lambda: paused(first))
                with second.running():
                    second.request(f"perms user Alice permission set takeover{int(active)}")
                    if active:
                        relay.offline.clear()
                        assert stale.wait(timeout=8) == 1, first.log.read_text()
                        assert "another session owns" in first.log.read_text()
                if not active:
                    relay.offline.clear()
                    assert stale.wait(timeout=8) == 1, first.log.read_text()
                    assert "ownership changed" in first.log.read_text()
        print(f"ok: {backend} active and completed takeovers fence the prior owner")

        with process(second) as leader:
            wait_ready(second, leader)
            with process(spare) as waiting:
                wait_standby(spare, waiting)
                prior = relay.refused
                relay.offline.set()
                await_condition(lambda: relay.refused > prior)
                prior = relay.connections
                relay.offline.clear()
                await_condition(lambda: relay.connections > prior)
                wait_standby(spare, waiting)
                second.request("perms user Alice permission set last")
                second.request("shutdown")
                assert leader.wait(timeout=8) == 0
                wait_ready(spare, waiting)
                for node in ("takeover0", "takeover1", "last"):
                    assert spare.request("perms check Alice " + node)["message"].endswith(" = true")
                spare.request("shutdown")
                assert waiting.wait(timeout=8) == 0
        print(f"ok: {backend} disconnected standby waits and loads the latest state")

        if relay.plain:
            snapshot = root / "snapshot.sqlite3"
            copy(second, "--to", snapshot)
            with second.running():
                second.request("perms user Alice permission set preserved")
            relay.fault = "before"
            prior = relay.commits
            copy(first, "--from", snapshot, replace=True, success=False)
            assert relay.fault is None and relay.commits == prior + 1
            with second.running():
                assert second.request("perms check Alice preserved")["message"].endswith(" = true")
            print(f"ok: {backend} lost copy connection rolls back without replay")

            # An acknowledged database commit with no reachable primary to
            # check its receipt must stop the controller before another edit.
            with process(first) as owner:
                wait_ready(first, owner)
                prior = relay.commits
                relay.fault = "unknown"
                with suppress(OSError, http.client.HTTPException):
                    first.request("group stop arena", success=False)
                assert owner.wait(timeout=8) == 1, first.log.read_text()
                assert "cannot verify database commit" in first.log.read_text()
                assert relay.fault is None and relay.commits == prior + 1
            with second.running():
                assert not second.request()["groups"][0]["enabled"]
            print(f"ok: {backend} unresolved commit stops the controller without replay")


def export_sql(node):
    snapshot = node.root / "mirror.sqlite3"
    subprocess.run([node.binary, "database", "copy", "--to", snapshot, node.config],
                   cwd=node.root, env=node.env, check=True, timeout=30)
    return snapshot


def registrations(node):
    with closing(sqlite3.connect(export_sql(node))) as sql:
        image, = sql.execute("SELECT payload FROM rift_state WHERE slot=1").fetchone()
        return json.loads(image)


async def cluster_mirrors(binary, backend, url):
    """Replicated state remains authoritative while the local SQL mirror is down."""
    from bus_gyr import network
    from cluster_directory import materialized
    from cluster_gyr import eventually
    from cluster_membership import config, converge
    from proxy import Backend, Player

    with closing(Relay(backend, url)) as relay, closing(Backend("lobby")) as lobby, \
            network(binary, ["solo"]) as (node,):
        public = free_range(1)
        setup = f"""
local store = require("rift.store")
rift.command("probe", {{console = true, run = function(p)
    store.increment("example", "visits", 1)
    return "count/" .. store.get("example", "visits")
end}})
return {{
    storage = {{database = true}},
    status = {{listen = "127.0.0.1:{public}"}},
    database = {{{settings(backend)},permissions=false}},
"""
        node.env["DB_URL"] = relay.url
        node.start(config(node, [node], lobby).replace("return {", setup, 1))
        await converge([node], {node.name: "voter"})
        for name in ("Mirror0", "Mirror1"):
            with closing(Player(node.game, name, 774)) as player:
                assert player.where() == "lobby"
            await eventually(lambda: node.command("cluster"), lambda row: not row["claims"]["active"])
        assert ready(public)
        # A second outage affects an earlier row. The completed range from
        # the previous catch-up must not cause clean rows to be rewritten.
        for name, language in (("Mirror1", "de_DE"), ("Mirror0", "fr_CA")):
            prior = relay.refused
            relay.offline.set()
            await_condition(lambda prior=prior: relay.refused >= prior + 2)
            assert not ready(public)
            node.command(f"language {name} {language}")
            if name == "Mirror1":
                assert node.command("plugins run probe tick") == "count/1"
            assert node.metrics()["rift_cluster_directory_pending_rows"] == 1
            relay.offline.clear()
            await eventually(node.metrics, lambda r: r["rift_cluster_directory_pending_rows"] == 0)
            assert ready(public)
        node.stop()
        snapshot = await asyncio.to_thread(export_sql, node)
        assert materialized(snapshot, 2) == {"Mirror0": "fr_CA", "Mirror1": "de_DE"}
        with closing(sqlite3.connect(snapshot)) as sql:
            encoded, = sql.execute("SELECT payload FROM rift_state WHERE slot=3").fetchone()
            image = base64.b64decode(encoded, validate=True)
            # One namespace, key and counter between the RLS1 header,
            # eight-byte length prefix and trailing checksum.
            assert image[:4] == b"RLS1" and image[12:-4] == b"examplevisits1"
        print(f"ok: {backend} committed Raft directory and Lua counter catch up once")


async def checkpoint(binary, backend, url):
    """Install a live Raft checkpoint on a learner while its SQL server is down."""
    from bus_gyr import network
    from cluster_gyr import eventually
    from cluster_membership import config, converge, marker, wait_value
    from proxy import Backend

    with closing(Relay(backend, url)) as relay, closing(Backend("lobby")) as lobby, \
            network(binary, ["primary", "mirror"]) as peers:
        primary, mirror = peers
        primary.start(config(primary, peers, lobby, learners=[mirror]))
        public = free_range(1)
        setup = f"""return {{
    status = {{listen = "127.0.0.1:{public}"}},
    database = {{{settings(backend)},permissions=false,players=false}},
"""
        mirror.env["DB_URL"] = relay.url
        mirror.start(config(mirror, peers, lobby, learners=[mirror]).replace("return {", setup, 1))
        roles = {primary.name: "voter", mirror.name: "learner"}
        await converge(peers, roles)
        await_condition(lambda: ready(public))
        prior = relay.commits
        relay.offline.set()
        await_condition(lambda: relay.refused >= 2)
        # Generate more entries than one compaction interval while the
        # learner cannot accept any log entries, forcing snapshot delivery.
        os.kill(mirror.process.pid, signal.SIGSTOP)
        try:
            for i in range(70):
                marker(primary, f"revision-{i}")
                if i % 10 == 9:
                    await wait_value([primary], f"revision-{i}")
            await eventually(primary.metrics, lambda r: r["rift_cluster_raft_compacted"] > 0)
        finally:
            os.kill(mirror.process.pid, signal.SIGCONT)
        await converge(peers, roles)
        await wait_value([mirror], "revision-69")
        assert mirror.metrics()["rift_cluster_raft_compacted"] > 0
        assert mirror.process.poll() is None and relay.commits == prior
        assert not ready(public)
        relay.offline.clear()
        # Observe a full consensus pass after the controller, not just
        # its worker, sees the recovered session. Works over TLS too.
        await_condition(lambda: ready(public))
        marker(primary, "recovered")
        await wait_value([mirror], "recovered")
        mirror.stop()
        image = await asyncio.to_thread(registrations, mirror)
        assert image["revision"] == 2, image
        if relay.plain:
            assert relay.commits == prior + 1
        print(f"ok: {backend} live checkpoint defers and saves the registration image once")


def move(binary, backend, url, side):
    """Keep the Raft placement, host registration and world in agreement."""
    from bus_gyr import network
    from managed_fleet import launch, moved
    from managed_fleet import ready as ready_hosts
    from managed_groups import configs, wait_for_slots
    from managed_peers import online, until
    from proxy import Backend

    with closing(Relay(backend, url)) as relay, closing(Backend("lobby")) as lobby, \
            network(binary, ["alpha", "bravo", "charlie"]) as nodes:
        alpha, bravo, charlie = nodes
        host = bravo if side == "source" else charlie
        cfg = configs(nodes, free_range(5), lobby.port, shared=True)
        setup = f"database={{{settings(backend)},permissions=false,players=false}}"
        cfg[host] = cfg[host].replace(f"managed_state='{host.name}.json'", setup)
        host.env["DB_URL"] = relay.url
        for node in nodes:
            node.start(cfg[node])
        ready_hosts(nodes)
        wait_for_slots(alpha, "inactive")
        launch(alpha, "bravo", "arena")
        source = alpha.root / "bravo/arena"
        target = alpha.root / "charlie/arena"
        (source / "level.dat").write_text("committed move")

        relay.offline.set()
        await_condition(lambda: host.command("status")["admission"] == "database")
        prior = relay.commits
        alpha.command("move arena charlie")
        moved(alpha, "arena", "charlie")
        until(lambda: alpha.command("nodes")["migration"], lambda m: m["source_cleanup"] == "removed")
        assert not source.exists() and (target / "level.dat").read_text() == "committed move"
        assert host.process.poll() is None and relay.commits == prior

        relay.offline.clear()
        await_condition(lambda: host.command("status")["admission"] != "database")
        alpha.command("cluster set marker recovered")
        until(lambda: host.command("cluster get marker"), lambda s: s["value"] == "recovered")
        assert online(alpha, "running", "arena")["owner"] == "charlie"
        assert not source.exists() and (target / "level.dat").read_text() == "committed move"
        host.stop()
        if relay.plain:
            assert relay.commits == prior + 1
        rows = [r for r in registrations(host)["slots"] if r["name"] == "arena"]
        if side == "target":
            assert len(rows) == 1 and rows[0]["placement"] > 0 and rows[0]["owner"] == "charlie", rows
        else:
            assert not rows, rows
        print(f"ok: {backend} game move preserves placement and world with the {side} database offline")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("./rift"))
    parser.add_argument("--postgres", action="store_true")
    parser.add_argument("--mariadb", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cluster", action="store_true", help="test Raft mirrors in a separate empty database")
    mode.add_argument("--checkpoint", action="store_true", help="test a live checkpoint in a separate empty database")
    mode.add_argument("--move", choices=("source", "target"), help="test a game move in a separate empty database")
    args = parser.parse_args()
    if not __debug__ or not (args.postgres or args.mariadb):
        parser.error("enable assertions and select --postgres and/or --mariadb")
    if args.checkpoint and not hasattr(signal, "SIGSTOP"):
        parser.error("--checkpoint requires POSIX process suspension")
    for backend in ("postgres", "mariadb"):
        if getattr(args, backend):
            url = os.environ[f"RIFT_TEST_{backend.upper()}_URL"]
            if args.cluster:
                asyncio.run(cluster_mirrors(args.binary.resolve(), backend, url))
            elif args.checkpoint:
                asyncio.run(checkpoint(args.binary.resolve(), backend, url))
            elif args.move:
                move(args.binary.resolve(), backend, url, args.move)
            else:
                with TemporaryDirectory(prefix="rift-db-recovery-") as work:
                    run(args.binary.resolve(), backend, Path(work), url)


if __name__ == "__main__":
    main()
