#!/usr/bin/env python3
"""Exercise the broker through an independent QUIC implementation.

    python -m pip install aioquic==1.2.0
    python tests/bus_gyr.py --binary ./rift

No account, game downloads or external servers are needed. All addresses,
certificates, keys and tokens belong to this temporary test network.
"""
import argparse
import asyncio
from contextlib import ExitStack, asynccontextmanager, closing, contextmanager
from datetime import datetime, timedelta, timezone
import errno
import http.client
from ipaddress import ip_address
from itertools import cycle
import json
import os
from pathlib import Path
import re
import secrets
import socket
import struct
import subprocess
import tempfile
import time
from types import SimpleNamespace

from aioquic.asyncio.protocol import QuicConnectionProtocol
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


HOST = "127.0.0.1"
ALPN = "rift-messaging/1"
OK = b"\x02"
BIG = bytes(range(256)) * 2048
CLUSTER_MEMBERS = 255

# Nodes start in stages and can restart on the same addresses. A later
# bind(0) for a game backend or an outbound connection must not take a
# dormant listener's port. Stay below managed_gyr.free_range (12000+) and
# draw without replacement across separate game, admin and web allocations.
_TCP_RANGE = range(10000, 12000)
_TCP_PORTS = cycle(secrets.SystemRandom().sample(_TCP_RANGE, len(_TCP_RANGE)))


def addresses(n, kind=socket.SOCK_STREAM):
    sockets = [socket.socket(socket.AF_INET, kind) for _ in range(n)]
    try:
        for s in sockets:
            for attempt in range(100):
                port = next(_TCP_PORTS) if kind == socket.SOCK_STREAM else 12000 + secrets.randbelow(18000)
                try:
                    s.bind((HOST, port))
                    break
                except OSError as exc:
                    if exc.errno != errno.EADDRINUSE or attempt == 99:
                        raise
        return [s.getsockname()[1] for s in sockets]
    finally:
        for s in sockets:
            s.close()


def high_slot_members(nodes):
    """Keep the live brokers at the end of a full, sorted peer table."""
    excluded = {port for n in nodes for port in (n.bus, n.peer)}
    count = CLUSTER_MEMBERS - len(nodes)
    ports = set()
    while len(ports) < count:
        # Reserve in batches so the Python fixture itself works with a
        # small open-file limit. All inactive routes stay on loopback.
        ports.update(addresses(min(64, count - len(ports)), socket.SOCK_DGRAM))
        ports.difference_update(excluded)
    absent = [SimpleNamespace(name=f"absent{i:03}", peer=port)
              for i, port in enumerate(sorted(ports))]
    if absent:
        assert absent[-1].name < min(n.name for n in nodes)
    return [*absent, *nodes]


def identities(root, nodes):
    """Issue a fresh private CA and one dual-purpose leaf per test proxy."""
    start = datetime.now(timezone.utc) - timedelta(minutes=5)
    pem = serialization.Encoding.PEM

    def builder(name, key, issuer, is_ca):
        common = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        return (x509.CertificateBuilder().subject_name(common).issuer_name(issuer or common)
                .serial_number(x509.random_serial_number()).not_valid_before(start)
                .not_valid_after(start + timedelta(days=2)).public_key(key.public_key())
                .add_extension(x509.BasicConstraints(ca=is_ca, path_length=None), critical=True))

    ca = ec.generate_private_key(ec.SECP256R1())
    root_cert = builder("test authority", ca, None, True).sign(ca, hashes.SHA256())
    (root / "ca.pem").write_bytes(root_cert.public_bytes(pem))
    for node in nodes:
        key = ec.generate_private_key(ec.SECP256R1())
        names = x509.SubjectAlternativeName([x509.IPAddress(ip_address(HOST)), x509.DNSName("localhost")])
        roles = x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH])
        leaf = (builder(node, key, root_cert.subject, False).add_extension(names, critical=False)
                .add_extension(roles, critical=False).sign(ca, hashes.SHA256()))
        (root / f"{node}.pem").write_bytes(leaf.public_bytes(pem))
        (root / f"{node}.key").write_bytes(
            key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


def string(value):
    if isinstance(value, str):
        value = value.encode()
    return struct.pack(">H", len(value)) + value


def frame(opcode, *fields):
    body = bytes([opcode]) + b"".join(fields)
    return struct.pack(">I", len(body)) + body


async def read_frame(reader, timeout=5):
    async def read():
        size = int.from_bytes(await reader.readexactly(4), "big")
        assert 0 < size <= 1_114_112, size
        return await reader.readexactly(size)
    return await asyncio.wait_for(read(), timeout)


def unpack_message(body):
    assert body[0] == 7, body[:100]
    length = int.from_bytes(body[1:3], "big")
    start = 3 + length
    n = int.from_bytes(body[start:start + 2], "big")
    end = start + 2 + n
    assert end <= len(body)
    return body[3:start], body[start + 2:end], body[end:]


async def send_one(bus, request):
    reader, writer = await bus.create_stream()
    writer.write(request)
    writer.write_eof()
    return await read_frame(reader)


async def subscribe(bus, pattern, group="", local=False, *, timeout=5):
    reader, writer = await bus.create_stream()
    writer.write(frame(6, string(pattern), string(group), b"\x01" if local else b""))
    result = await read_frame(reader, timeout=timeout)
    assert result == OK, (pattern[:40], result[:128])
    return reader, writer


async def publish(bus, subject, data, reply=""):
    result = await send_one(bus, frame(5, string(subject), string(reply), data))
    assert result == OK, result[:128]


async def request(bus, subject, data, timeout=2500):
    return await send_one(bus, frame(9, struct.pack(">I", timeout), string(subject), data))


def failure(body, code):
    assert body[:3] == b"\x03" + struct.pack(">H", code), body[:100]
    assert len(body) == int.from_bytes(body[3:5], "big") + 5
    return body[5:].decode()


class Proxy:
    def __init__(self, binary, root, name, tcp, udp, token=None):
        self.binary, self.root, self.name = binary, root, name
        self.game, self.admin = tcp
        self.bus, self.peer = udp
        self.config = root / f"{name}.lua"
        self.log = root / f"{name}.log"
        self.env = dict(os.environ, RIFT_ADMIN_TOKEN=secrets.token_hex(24),
                        RIFT_TEST_BUS=secrets.token_hex(24), RIFT_TEST_VIEW=secrets.token_hex(24),
                        RIFT_TEST_SERVICE=secrets.token_hex(24),
                        RIFT_CLUSTER_TOKEN=token or secrets.token_hex(24))
        self.process = None

    def source(self, *, cluster="", subscriptions="", callback="", extra="", backend=25566):
        return f"""
return {{
  authentication = {{allow_offline_hooks = true}},
  listeners = {{ public = "{HOST}:{self.game}" }},
  backends = {{ lobby = "{HOST}:{backend}" }},
  routes = {{ public = "lobby" }},
  admin = {{ listen = "{HOST}:{self.admin}" }},
  messaging = {{
    listen = "{HOST}:{self.bus}",
    certificate = "{self.name}.pem", private_key = "{self.name}.key",
    principals = {{
      {{name="plugin", token_env="RIFT_TEST_BUS", publish={{"game.>", "_INBOX.>"}},
        subscribe={{"game.>", "rift.events.>"}}}},
      {{name="viewer", token_env="RIFT_TEST_VIEW", publish={{"game.echo", "rift.events.>", "rift.players.>", "rift.control.>"}},
        subscribe={{"game.*", "rift.network.>"}}}},
      {{name="service", token_env="RIFT_TEST_SERVICE", publish={{"rift.control.>", "rift.network.>",
        "rift.perms.>", "rift.players.>"}}, control=true, players=true}},
    }},
    subscriptions = {{{subscriptions}}},
    {extra}
  }},
  {callback}
  {cluster}
}}
"""

    def check(self, source, expected):
        self.config.write_text(source)
        result = subprocess.run([self.binary, "check", self.config], cwd=self.root, env=self.env,
                                capture_output=True, timeout=10)
        assert (result.returncode == 0) == expected, (source, result.stderr)
        assert self.env["RIFT_TEST_BUS"].encode() not in result.stderr

    def start(self, source, *mode):
        self.config.write_text(source)
        with self.log.open("ab") as log:
            self.process = subprocess.Popen([self.binary, *mode, "--config", self.config], cwd=self.root,
                                            env=self.env, stdout=log, stderr=log)
        # The operator API opens before the listeners and managed servers.
        # Peers can depend on each other to get past that stage, so callers
        # wait for a cluster themselves. A lone proxy always finishes here.
        alone = not re.search(r"\bcluster\s*=\s*\{", source)
        end = time.monotonic() + 10
        while self.process.poll() is None and time.monotonic() < end:
            try:
                status = self.command("status")
                if not alone or status["admission"] != "startup":
                    return
            except OSError:
                pass
            time.sleep(0.02)
        raise AssertionError(self.log.read_text())

    def stop(self):
        if self.process is None:
            return
        terminate = self.process.poll() is None
        if terminate:
            self.process.terminate()
            try:
                # A pending directory write alone can take five seconds.
                # Allow time for the final admission release and worker exit.
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        code = self.process.returncode
        self.process = None
        # Windows terminate() uses TerminateProcess with exit code 1.
        assert code in (0, -15) or (terminate and os.name == "nt" and code == 1), (code, self.log.read_text())

    def admin_client(self, *, timeout=5):
        # macOS occasionally runs out of loopback source ports while several
        # suites poll concurrently. Only retry before submitting a request.
        client = http.client.HTTPConnection(HOST, self.admin, timeout=timeout)
        end = time.monotonic() + 2
        while True:
            try:
                client.connect()
                return client
            except OSError as exc:
                client.close()
                if exc.errno != errno.EADDRNOTAVAIL or time.monotonic() >= end:
                    raise
                time.sleep(.05)

    def command(self, line, ok=True):
        client = self.admin_client()
        try:
            client.request("POST", "/api/command", line.encode(),
                           {"Authorization": "Bearer " + self.env["RIFT_ADMIN_TOKEN"],
                            "Content-Type": "text/plain", "Connection": "close"})
            result = client.getresponse()
            body = result.read()
            assert (result.status == 200) == ok, (line, result.status, body, self.log.read_text())
            value = json.loads(body)
            if ok and isinstance(value, dict) and value.get("ok") and "message" in value:
                try:
                    return json.loads(value["message"])
                except json.JSONDecodeError:
                    return value["message"]
            return value
        finally:
            client.close()

    def metrics(self):
        client = self.admin_client()
        try:
            client.request("GET", "/api/metrics",
                           headers={"Authorization": "Bearer " + self.env["RIFT_ADMIN_TOKEN"]})
            response = client.getresponse()
            assert response.status == 200
            return {key: float(count) if "." in count else int(count) for key, count in (line.rsplit(" ", 1) for line in
                    response.read().decode().splitlines() if line.startswith(("rift_bus_", "rift_cluster_", "rift_player_limit ")))}
        finally:
            client.close()

    @asynccontextmanager
    async def client(self, variable="RIFT_TEST_BUS", *, idle_timeout=6):
        # aioquic.connect binds a dual-stack wildcard. macOS can assign it
        # a port owned by an IPv4 wildcard socket, which then gets our replies.
        cfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN], server_name=HOST,
                                cafile=str(self.root / "ca.pem"), idle_timeout=idle_timeout)
        transport, client = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: QuicConnectionProtocol(QuicConnection(configuration=cfg)),
            local_addr=(HOST, 0), family=socket.AF_INET)
        with closing(transport):
            client.connect((HOST, self.bus))
            try:
                await client.wait_connected()
                if variable:
                    assert await send_one(client, frame(1, string(self.env[variable]))) == OK
                yield client
            finally:
                client.close()
                await client.wait_closed()


@contextmanager
def network(binary, names):
    with tempfile.TemporaryDirectory() as directory, ExitStack() as cleanup:
        root = Path(directory)
        identities(root, names)
        tcp, udp = addresses(2 * len(names)), addresses(2 * len(names), socket.SOCK_DGRAM)
        token = secrets.token_hex(24)
        nodes = [Proxy(binary, root, name, tcp[2*i:2*i+2], udp[2*i:2*i+2], token)
                 for i, name in enumerate(names)]
        # Preserve shutdown order and reap every peer if an earlier stop fails.
        for node in reversed(nodes):
            cleanup.callback(node.stop)
        yield nodes


def echo_config(node, prefix, **options):
    return node.source(subscriptions='{subject="game.echo"}',
                       callback=f'''on_message = function(m)
                         if m.reply then rift.publish(m.reply, "{prefix}" .. m.principal .. ":" .. m.payload) end
                       end,''', **options)


async def service(client, subject, body=None, ok=True):
    reply, _, payload = unpack_message(await request(client, subject, json.dumps(body or {}).encode()))
    assert reply.startswith(b"_INBOX.")
    value = json.loads(payload)
    assert value["ok"] == ok, (subject, value)
    return value["data"] if ok else value["error"]


async def broker(node):
    source = echo_config(node, "a:")
    node.check(source, True)
    node.check(source.replace('"game.*"', '"game.>.bad"'), False)
    node.check(source.replace('token_env="RIFT_TEST_VIEW"', 'token_env="RIFT_TEST_BUS"'), False)
    node.check(source.replace('name="viewer"', 'name="plugin"'), False)
    node.check(source.replace('private_key = "solo.key"', 'private_key = "unknown.key"'), False)
    node.check(source.replace('subject="game.echo"', 'subject="game.*.tail."'), False)
    node.start(source)

    # Authenticate before doing anything else. A rejected connection closes
    # without a response and without affecting later authenticated sessions.
    async with node.client(None) as client:
        try:
            result = await send_one(client, frame(1, string("invalid")))
        except asyncio.IncompleteReadError:
            pass
        else:
            assert result != OK
    async with node.client("RIFT_TEST_VIEW") as viewer:
        failure(await send_one(viewer, frame(6, string("game.>"), string(""))), 1)
        failure(await send_one(viewer, frame(6, string("rift.network.>"), string(""))), 1)
        failure(await request(viewer, "rift.control.maintenance", b'{"enabled":true}'), 1)
        failure(await send_one(viewer, frame(5, string("rift.events.players"), string(""), b"x")), 1)
        failure(await send_one(viewer, frame(5, string("rift.players.kick"), string(""), b"{}")), 1)
        failure(await send_one(viewer, frame(5, string("game.echo"), string("_INBOX.other"))), 1)
        assert unpack_message(await request(viewer, "game.echo", b"mine"))[2] == b"a:viewer:mine"

    async with node.client("RIFT_TEST_SERVICE") as operator:
        assert await service(operator, "rift.players.list") == []
        # The wildcard for live players does not expose retained IPs.
        for subject in ("lookup", "search", "set_language"):
            failure(await request(operator, "rift.players." + subject, b'{}'), 1)
        assert await service(operator, "rift.network.player", {"player": "absent"}) is None
        assert (await service(operator, "rift.network.servers"))[0]["name"] == "lobby"
        assert isinstance(await service(operator, "rift.perms.revision"), int)
        assert not (await service(operator, "rift.control.status"))["maintenance"]
        await service(operator, "rift.control.maintenance", {"enabled": "yes"}, ok=False)
        await service(operator, "rift.control.unknown", ok=False)
        for enabled in (True, False):
            assert await service(operator, "rift.control.maintenance", {"enabled": enabled})
            assert (await service(operator, "rift.control.status"))["maintenance"] == enabled
        failure(await send_one(operator, frame(5, string("rift.control.reload"), string(""), b"{}")), 2)

    async with node.client() as client:
        for bad in (b"\x00\x00\x00\x00", b"\xff\xff\xff\xff", frame(255),
                    frame(8, b"trailing"), frame(6, string("bad..pattern"), string("")),
                    frame(5, string("incomplete")), frame(9, b"\0" * 4)):
            failure(await send_one(client, bad), 2)
        assert "no responders" in failure(await request(client, "game.absent", b""), 2)
        failure(await send_one(client, frame(5, string("game.large"), string(""), BIG + BIG + b"!")), 2)
        watcher, hold = await subscribe(client, "game.data.*")
        first, one = await subscribe(client, "game.data.>", "workers")
        second, two = await subscribe(client, "game.data.*", "workers")
        reader, writer = await client.create_stream()
        for i in range(8):
            writer.write(frame(4, string("game.data.x"), string(""), bytes([i])))
        writer.write(frame(8))
        assert await read_frame(reader) == OK
        for i in range(8):
            assert unpack_message(await read_frame(watcher)) == (b"game.data.x", b"", bytes([i]))
            worker = first if i % 2 == 0 else second
            assert unpack_message(await read_frame(worker))[2] == bytes([i])
        for data in (b"", BIG, b"ok\x00after large packet"):
            writer.write(frame(5, string("game.data.x"), string(""), data))
            assert await read_frame(reader) == OK
            assert unpack_message(await read_frame(watcher))[2] == data
            expected = second if data == BIG else first
            assert unpack_message(await read_frame(expected))[2] == data
        writer.write_eof()
        for stream in (hold, one, two):
            stream.write_eof()

        # A responder sees the random broker inbox and can publish its reply.
        responder, handle = await subscribe(client, "game.ask")
        task = asyncio.create_task(request(client, "game.ask", b"question"))
        subject, reply, data = unpack_message(await read_frame(responder))
        assert subject == b"game.ask" and data == b"question" and reply.startswith(b"_INBOX.")
        await publish(client, reply, b"answer")
        assert unpack_message(await task) == (reply, b"", b"answer")
        timeout = asyncio.create_task(request(client, "game.ask", b"late", 80))
        assert unpack_message(await read_frame(responder))[2] == b"late"
        assert "timed out" in failure(await timeout, 2)
        handle.write_eof()

        # Keep the same authenticated client over both a valid callback reload
        # and a failed attempt to modify transport settings.
        assert unpack_message(await request(client, "game.echo", b"\0binary"))[2] == b"a:plugin:\0binary"
        node.config.write_text(echo_config(node, "b:"))
        node.command("reload")
        assert unpack_message(await request(client, "game.echo", b"reload"))[2] == b"b:plugin:reload"
        node.config.write_text(echo_config(node, "c:", extra="max_connections=2,"))
        node.command("reload", ok=False)
        assert unpack_message(await request(client, "game.echo", b"previous"))[2] == b"b:plugin:previous"
        assert node.command("bus publish game.data.x from-admin")["delivered"] >= 1
        assert unpack_message(await read_frame(watcher))[2] == b"from-admin"
        stats = node.command("bus")
        assert stats["published"] >= 16 and stats["auth_failures"] >= 1, stats
        assert node.env["RIFT_TEST_BUS"] not in json.dumps(stats)
        metrics = node.metrics()
        assert metrics["rift_bus_published_total"] == stats["published"]
        assert metrics["rift_bus_authentication_failures_total"] == stats["auth_failures"]


def store(subject, data, name="jobs"):
    return frame(10, string(name), string(subject), string(""), data)


def consumer(name="worker", pattern="game.job", start=0, wait=60000, pending=2, stream="jobs"):
    return frame(12, string(stream), string(name), string(pattern), struct.pack(">QII", start, wait, pending))


def ack(sequence, name="worker", stream="jobs"):
    return frame(15, string(stream), string(name), struct.pack(">Q", sequence))


async def fetch(client, name="worker", limit=32, stream="jobs"):
    reader, writer = await client.create_stream()
    writer.write(frame(13, string(stream), string(name), struct.pack(">I", limit)))
    writer.write_eof()
    result = []
    while True:
        reply = await read_frame(reader)
        if reply == OK:
            return result
        assert reply[0] == 14, reply[:100]
        sequence, stamp, count = struct.unpack_from(">QQI", reply, 1)
        subject, inbox, payload = unpack_message(b"\x07" + reply[21:])
        assert subject == b"game.job" and inbox == b"" and stamp > 1_000_000_000_000
        result.append((sequence, count, payload))


async def retained(node, contender):
    extra = '''
    storage_path = "bus.bin",
    streams = { jobs = { subjects = {"game.>"}, max_messages = 3, max_consumers = 8, max_bytes = 1048656 } },'''
    source = node.source(extra=extra)
    path = node.root / "bus.bin"
    node.check(source, True)
    node.check(source.replace("max_messages = 3", "max_messages = 10000000"), True)
    node.check(source.replace("max_messages = 3", "max_messages = 10000001"), False)
    node.check(source.replace("max_consumers = 8", "max_consumers = -1"), False)
    node.check(source.replace("max_bytes = 1048656", "max_bytes=32, max_payload_bytes=33"), False)
    assert not path.exists()
    node.start(source)
    assert path.is_file() and (path.stat().st_mode & 0o077) == 0
    contender.config.write_text(contender.source(extra=extra))
    rejected = subprocess.run([contender.binary, "--config", contender.config], cwd=node.root,
                              env=contender.env, timeout=5, capture_output=True)
    assert rejected.returncode != 0 and b"cannot lock" in rejected.stderr, rejected.stderr
    async with node.client() as client, node.client("RIFT_TEST_VIEW") as viewer:
        watcher, handle = await subscribe(client, "game.job")
        failure(await send_one(client, store("game.job", b"", name="missing")), 2)
        failure(await send_one(client, store("outside", b"")), 2)
        failure(await send_one(viewer, store("game.job", b"")), 1)
        failure(await send_one(viewer, consumer(pattern="game.>")), 1)
        failure(await send_one(client, consumer(wait=0)), 2)
        failure(await send_one(client, consumer(pending=65537)), 2)
        assert await send_one(client, consumer()) == OK
        assert await send_one(client, consumer()) == OK
        failure(await send_one(client, consumer(wait=999)), 2)
        assert await fetch(client) == []
        for i in range(1, 5):
            subject = "game.skip" if i == 3 else "game.job"
            stored = await send_one(client, store(subject, bytes([i])))
            assert len(stored) == 17 and stored[0] == 11
            assert int.from_bytes(stored[1:9], "big") == i
        await publish(client, "game.job", b"live only")
        assert unpack_message(await read_frame(watcher))[2] == b"live only"
        handle.write_eof()
        assert await fetch(client) == [(2, 1, b"\x02"), (4, 1, b"\x04")]
        assert await fetch(client) == []
        # Consumers with the same name are isolated by authenticated principal.
        failure(await send_one(viewer, ack(2)), 2)
        assert await send_one(viewer, consumer(wait=100, pending=1)) == OK
        assert await fetch(viewer) == [(2, 1, b"\x02")]
        assert await fetch(viewer) == []
        await asyncio.sleep(.15)
        assert await fetch(viewer) == [(2, 2, b"\x02")]
        assert await send_one(viewer, frame(16, string("jobs"), string("worker"))) == OK
        assert await send_one(client, ack(4)) == OK
        failure(await send_one(client, ack(4)), 2)
        status = node.command("bus streams")[0]
        assert status["first"] == 2 and status["next"] == 5 and status["pending"] == 1, status
        assert status["consumers"] == 1 and status["persistent"] and not status["unavailable"]
        stats = node.metrics()
        assert stats["rift_bus_pending_acks"] == 1 and stats["rift_bus_retained_messages"] == 3
    # Restart with one outstanding delivery and one acknowledged out of order.
    node.stop()
    node.check(source, True)
    node.check(source.replace("max_messages = 3", "max_messages = 2"), False)
    node.start(source)
    async with node.client() as client:
        assert await send_one(client, consumer()) == OK
        assert await fetch(client) == [(2, 2, b"\x02")]
        assert await send_one(client, ack(2)) == OK
        assert await fetch(client) == []
        # The limit includes subject, reply and 32 bytes per record. The
        # ring wraps in the middle of a payload. Both count and byte
        # limits evict older records, including unacknowledged deliveries.
        for value in (BIG, BIG, BIG[::-1]):
            assert (await send_one(client, store("game.job", value)))[0] == 11
        assert await fetch(client) == [(6, 1, BIG), (7, 1, BIG[::-1])]
        assert await send_one(client, consumer(name="new", start=7)) == OK
        failure(await send_one(client, consumer(name="over-quota")), 2)
        assert await fetch(client, "new") == [(7, 1, BIG[::-1])]
        assert (await send_one(client, store("game.job", b"eight")))[0] == 11
        assert await fetch(client) == [(8, 1, b"eight")]
        failure(await send_one(client, ack(6)), 2)
        assert await send_one(client, ack(7)) == OK
        assert await send_one(client, ack(8)) == OK
    node.stop()
    valid = path.read_bytes()
    path.write_bytes(valid[:-1] + bytes([valid[-1] ^ 1]))
    node.check(source, False)
    path.write_bytes(valid[:12])
    node.check(source, False)
    path.write_bytes(valid)
    node.check(source, True)
    await independent_journals(node, contender)


async def independent_journals(node, contender):
    extra = """
    storage_path = 'common.bin', sync_on_write = false,
    streams = {
      jobs = {}, urgent = {sync_on_write = true}, temp = {storage_path = false},
      separate = {storage_path = 'independent.bin'},
    },"""
    source = node.source(extra=extra)
    for conflict in ("common.bin", "./common.bin", "common.bin.lock", "./common.bin.lock"):
        node.check(source.replace("independent.bin", conflict), False)
    node.start(source)
    # A contender only requests the separate file. Owning the common file
    # must not be required to notice a conflicting per-stream writer.
    contender.config.write_text(contender.source(extra="streams = {separate = {storage_path = 'independent.bin'}},"))
    rejected = subprocess.run([contender.binary, "--config", contender.config], cwd=node.root,
                              env=contender.env, timeout=5, capture_output=True)
    assert rejected.returncode != 0 and b"cannot lock" in rejected.stderr, rejected.stderr
    current = {s["name"]: s for s in node.command("bus streams")}
    assert current["jobs"]["persistent"] and not current["jobs"]["sync_on_write"]
    assert current["urgent"]["persistent"] and current["urgent"]["sync_on_write"]
    assert current["separate"]["persistent"] and not current["separate"]["sync_on_write"]
    assert not current["temp"]["persistent"]
    path = node.root / "independent.bin"
    saved = node.root / "saved.bin"
    async with node.client() as client:
        for name in ("jobs", "urgent", "temp", "separate"):
            assert (await send_one(client, store("game.job", name.encode(), name)))[0] == 11
        path.rename(saved)
        path.mkdir()
        failure(await send_one(client, store("game.job", b"failure", "separate")), 2)
        assert node.metrics()["rift_bus_storage_failed"] == 1
        current = {s["name"]: s for s in node.command("bus streams")}
        assert current["separate"]["unavailable"] and not current["jobs"]["unavailable"]
        assert (await send_one(client, store("game.job", b"healthy")))[0] == 11
        path.rmdir()
        saved.rename(path)
    node.stop()
    node.start(source)
    async with node.client() as client:
        for name in ("jobs", "urgent", "temp", "separate"):
            assert await send_one(client, consumer(stream=name)) == OK
            expected = [] if name == "temp" else [(1, 1, name.encode())]
            if name == "jobs":
                expected.append((2, 1, b"healthy"))
            assert await fetch(client, stream=name) == expected
    assert not node.metrics()["rift_bus_storage_failed"]
    node.stop()


async def stream_limits(node):
    # Exercise the largest configuration without preallocating all records,
    # consumers, delivery windows or ACL strings.
    controls = """local grants, users, scripts = {}, {}, {}
for i=1,1024 do
  grants[i] = 'test.' .. i
  users[i] = {name='user' .. i, token_env='RIFT_PRINCIPAL_' .. i}
  scripts[i] = {subject='test.' .. i}
end
grants[1024] = "game.>"
users[1024].publish, users[1024].subscribe = grants, grants
"""
    node.env.update({f"RIFT_PRINCIPAL_{i}": secrets.token_hex(16) for i in range(1, 1026)})
    source = node.source(extra="""streams = {
      jobs = {subjects = grants, storage_path = 'jobs.bin', sync_on_write = false,
              max_consumers = 65536, max_messages = 10000000, max_bytes = 17179869184},
      temp = {storage_path = false}, archive = {storage_path = 'extra.bin'},
      large = {storage_path = 'large.bin', sync_on_write = false},
    }""")
    source = controls + source[:source.index("principals = ")] + "principals = users, subscriptions = scripts," + source[source.index("streams = "):]
    node.check(source, True)
    for old, new in (("10000000", "10000001"), ("17179869184", "17179869185"), ("65536", "65537"),
                     ("'extra.bin'", "'jobs.bin'"), ("'extra.bin'", "'./jobs.bin.lock'"),
                     ("sync_on_write = false", "sync_on_write = 0")):
        node.check(source.replace(old, new), False)
    for extra in ("scripts[1025] = {subject='test.overflow'}", "grants[1025] = 'test.overflow'",
                  "users[1025] = {name='extra', token_env='RIFT_PRINCIPAL_1025'}"):
        node.check(source.replace("return {", extra + "\nreturn {"), False)
    node.start(source)
    async with node.client("RIFT_PRINCIPAL_1024") as client:
        for i in range(257):
            result = await send_one(client, store("game.job", struct.pack(">H", i)))
            assert result[0] == 11 and int.from_bytes(result[1:9], "big") == i + 1
        assert await send_one(client, consumer(pending=65536)) == OK
        failure(await send_one(client, frame(13, string("jobs"), string("worker"), struct.pack(">I", 257))), 2)
        assert [x[0] for x in await fetch(client, limit=256)] == list(range(1, 257))
        assert await fetch(client, limit=256) == [(257, 1, struct.pack(">H", 256))]
        assert await send_one(client, ack(129)) == OK
        assert (await send_one(client, store("game.job", b"temporary", "temp")))[0] == 11
        assert (await send_one(client, store("game.job", b"second journal", "archive")))[0] == 11
        # The checkpoint crosses the segmented-journal threshold on restart.
        for _ in range(17):
            assert (await send_one(client, store("game.job", BIG * 2, "large")))[0] == 11
    node.stop()
    assert {item.name for item in node.root.glob("*.bin")} >= {"jobs.bin", "extra.bin", "large.bin"}
    node.start(source)
    async with node.client("RIFT_PRINCIPAL_1024") as client:
        assert await send_one(client, consumer(pending=65536)) == OK
        expected = [(i, 2, struct.pack(">H", i - 1)) for i in range(1, 258) if i != 129]
        assert await fetch(client, limit=256) == expected
        for stream, records in (("temp", []), ("archive", [(1, 1, b"second journal")])):
            assert await send_one(client, consumer(stream=stream)) == OK
            assert await fetch(client, stream=stream) == records
    node.stop()
    large = node.root / "large.bin"
    with large.open("rb") as f:
        assert f.read(4) == b"\xff" * 4
    node.start(source)
    async with node.client("RIFT_PRINCIPAL_1024") as client:
        assert await send_one(client, consumer(stream="large", start=17)) == OK
        assert await fetch(client, stream="large") == [(17, 1, BIG * 2)]
    node.stop()
    with large.open("r+b") as f:
        f.seek(1048576)
        value = f.read(1)[0]
        f.seek(1048576)
        f.write(bytes([value ^ 1]))
    node.check(source, False)


async def directory(node):
    from proxy import Backend, Player

    with closing(Backend("lobby")) as backend:
        source = node.source(backend=backend.port).replace(
            '"rift.perms.>", "rift.players.>"',
            '"rift.players.lookup", "rift.players.search", "rift.players.set_language"')
        node.start(source)
        with closing(Player(node.game, "Alice", 774)) as player:
            assert player.where() == "lobby"
            async with node.client("RIFT_TEST_SERVICE") as operator:
                target = {"target": "Alice"}
                entry = await service(operator, "rift.players.lookup", target)
                assert entry["online"] and entry["last_ip"] == HOST
                assert await service(operator, "rift.players.search", {"prefix": "aL"}) == [entry]
                await service(operator, "rift.players.search", {"limit": 101}, ok=False)
                await service(operator, "rift.players.set_language", target, ok=False)
                assert await service(operator, "rift.players.set_language", dict(target, language="nl_NL"))
                assert (await service(operator, "rift.players.lookup", target))["language"] == "nl_NL"
                assert await service(operator, "rift.players.set_language", dict(target, language=None))
                assert (await service(operator, "rift.players.lookup", target))["language"] is None
                assert await service(operator, "rift.players.lookup", {"target": "Nobody"}) is None


async def player_services(node):
    from managed_gyr import command, free_range
    from minecraft import client_settings
    from proxy import Backend, Player

    first = free_range(2)
    node.env["RIFT_LOBBY"] = secrets.token_hex(24)
    node.env["RIFT_ARENA"] = secrets.token_hex(24)
    extra = f"""
    queue = {{ capacity = {{ arena = 1 }} }},
    service_groups = {{ arena = {{ instances=2, balance='fill', port_range={{{first},{first + 1}}}, {command()} }} }},
    permissions = {{ access = {{ arena = {{ deny = {{"Denied"}} }} }} }},
    on_message = function(m)
        if m.subject == "game.net.player" then
            assert(rift.publish("rift.network.player", m.payload, m.reply) == 1)
        elseif m.subject == "game.net.connect" then
            rift.publish(m.reply, tostring(rift.publish("rift.network.connect", m.payload)))
        end
    end,
    """
    identities = """
      {name="server.lobby", token_env="RIFT_LOBBY", preset="backend"},
      {name="server.arena", token_env="RIFT_ARENA", preset="backend"},
    """
    with closing(Backend("lobby")) as backend:
        source = node.source(backend=backend.port, callback=extra,
                             subscriptions='{subject="game.net.player"},{subject="game.net.connect"}')
        source = source.replace("principals = {", "principals = {" + identities)
        node.start(source)
        async with (node.client("RIFT_TEST_SERVICE") as user, node.client() as observer,
                    node.client("RIFT_LOBBY") as lobby, node.client("RIFT_ARENA") as arena):
            events, hold = await subscribe(observer, "rift.events.players")

            async def seen(kind, name):
                subject, _, body = unpack_message(await asyncio.wait_for(read_frame(events), 4))
                item = json.loads(body)
                assert subject == b"rift.events.players" and item["event"] == kind and item["name"] == name, item
                return item

            with (closing(Player(node.game, "Zed", 774)) as zed, closing(Player(node.game, "Alice", 774)) as alice,
                  closing(Player(node.game, "Denied", 774)) as denied):
                for player in (zed, alice, denied):
                    assert player.where() == "lobby"
                joins = [await seen("join", name) for name in ("Zed", "Alice", "Denied")]
                assert all(row["connection_id"] > 0 and row["visible_to"] is None for row in joins)
                row = await service(lobby, "rift.network.player", {"player": "alice"})
                assert row["name"] == "Alice" and row["connection_id"] == joins[1]["connection_id"]
                assert row["locale"] is None and row["listed"] and row["visible_to"] is None
                explicit = {"connection_id": row["connection_id"]}
                assert await service(user, "rift.players.get", explicit) == row
                assert await service(lobby, "rift.network.player", explicit) == row
                assert await service(observer, "game.net.player", explicit) == row
                denied_move = {"player": "Denied", "group": "arena"}
                forwarded = await request(observer, "game.net.connect", json.dumps(denied_move).encode())
                assert unpack_message(forwarded)[2] == b"0"
                alice.client.send(13, client_settings(774).replace(b"en_us", b"fr_fr"))
                assert alice.where() == "lobby"
                target = {"target": str(row["connection_id"])}
                assert (await service(user, "rift.players.get", target))["locale"] == "fr_fr"
                assert await service(user, "rift.players.names") == ["Alice", "Denied", "Zed"]
                assert await service(user, "rift.players.names", {"prefix": "Z"}) == ["Zed"]
                assert await service(user, "rift.players.names", {"offset": 1, "limit": 1}) == ["Denied"]
                rows = await service(user, "rift.players.list", {"server": "LOBBY"})
                assert len(rows) == 3 and rows[1]["name"] == "Alice"
                status = await service(user, "rift.control.status", {"limit": 1})
                assert status["connections"] == rows[:1] and status["connections_truncated"]
                assert status["next_offset"] == 1
                status = await service(user, "rift.control.status", {"offset": 1, "limit": 2})
                assert status["connections"] == rows[1:] and not status["connections_truncated"]
                assert status["next_offset"] is None
                for invalid in ({"offset": -1}, {"limit": 0}, {"backend_limit": "2"}):
                    await service(user, "rift.control.status", invalid, ok=False)
                failure(await request(lobby, "rift.control.status", b"{}"), 1)
                failure(await request(lobby, "rift.players.action-bar", b"{}"), 1)
                await service(user, "rift.network.servers", {"server": "missing"}, ok=False)
                await service(user, "rift.players.list", {"server": "missing"}, ok=False)
                assert await service(user, "rift.network.players", {"server": "arena"}) == []

                node.command("perms user Alice meta set rift.visible-to staff.view")
                event = await seen("visibility", "Alice")
                assert event["visible_to"] == "staff.view" and event["previous_visible_to"] is None
                hidden = await service(user, "rift.players.get", target)
                assert hidden["visible_to"] == "staff.view" and not hidden["listed"]
                node.command("perms user Alice meta unset rift.visible-to")
                event = await seen("visibility", "Alice")
                assert event["visible_to"] is None and event["previous_visible_to"] == "staff.view"

                # A numeric username still resolves by name. An explicit
                # connection_id is always a session identifier.
                username = str(row["connection_id"])
                with closing(Player(node.game, username, 774)) as numeric:
                    assert numeric.where() == "lobby"
                    await seen("join", username)
                    assert (await service(user, "rift.players.get", {"target": username}))["name"] == username
                    assert (await service(user, "rift.players.get", explicit))["name"] == "Alice"
                    assert await service(user, "rift.players.message", dict(explicit, text="explicit"))
                    assert b"explicit" in alice.message() and numeric.where() == "lobby"
                    await service(user, "rift.players.title", dict(explicit, target="Zed", title="bad"), ok=False)
                await seen("leave", username)
                plain = 'json:{"text":"literal"}'
                assert await service(user, "rift.players.message", dict(target, text=plain))
                assert plain.encode() in alice.message()
                assert await service(user, "rift.players.action-bar", dict(target, text="action"))
                bar = alice.message()
                assert b"action" in bar and bar[-1] == 1
                assert await service(user, "rift.players.action-bar-json", dict(target, text='{"text":"overlay","bold":true}'))
                bar = alice.message()
                assert b"overlay" in bar and b"bold" in bar and bar[-1] == 1
                title = dict(target, title="Heading", subtitle="Caption", fade_in=3, stay=50, fade_out=0)
                assert await service(user, "rift.players.title", title)
                assert alice.client.receive() == (0x71, struct.pack(">iii", 3, 50, 0))
                code, payload = alice.client.receive()
                assert code == 0x6E and b"Caption" in payload
                code, payload = alice.client.receive()
                assert code == 0x70 and b"Heading" in payload
                assert await service(user, "rift.players.title-json", dict(target, title={"mini": "<red>Welcome"}))
                assert alice.client.receive() == (0x71, struct.pack(">iii", 10, 70, 20))
                assert alice.client.receive()[0] == 0x6E
                code, payload = alice.client.receive()
                assert code == 0x70 and b"Welcome" in payload and b"red" in payload
                long = "large-record-" + "x" * 17000
                assert await service(user, "rift.players.message-json", dict(target, text={"text": long}))
                assert long.encode() in alice.message()
                for bad in (None, {}, {"text": False}, "broken", {"text": "x" * 33000}):
                    await service(user, "rift.players.message-json", dict(target, text=bad), ok=False)
                for bad in (target, dict(title, stay=-1), dict(title, fade_out=1201), dict(title, colour="red")):
                    await service(user, "rift.players.title", bad, ok=False)
                for bad in ({"server": "missing"}, {"server": 1}, {"sever": "lobby"}, {"server": None}):
                    await service(user, "rift.players.broadcast", dict(bad, text="must not fan out"), ok=False)

                destination = {"player": "Alice", "group": "ARENA"}
                await service(arena, "rift.network.connect", destination, ok=False)
                await service(lobby, "rift.network.connect", dict(destination, server="arena"), ok=False)
                await service(lobby, "rift.network.connect", dict(destination, group="lobby"), ok=False)
                assert not await service(lobby, "rift.network.connect", dict(destination, player="Denied"))
                assert await service(lobby, "rift.network.connect", destination)
                alice.moved()
                assert alice.where() == "arena"
                event = await seen("switch", "Alice")
                assert event["server"] == "arena" and event["previous"] == "lobby"
                assert event["connection_id"] == row["connection_id"]
                await service(lobby, "rift.network.connect", dict(destination, group="arena"), ok=False)
                assert await service(user, "rift.players.transfer", {"target": "Zed", "server": "arena"})
                zed.moved()
                assert zed.where() == "arena-2"
                assert (await seen("switch", "Zed"))["previous"] == "lobby"
                rooms = await service(arena, "rift.network.servers", {"server": "Arena"})
                assert [v["name"] for v in rooms] == ["arena", "arena-2"]
                assert len(await service(arena, "rift.network.players", {"server": "ArEnA"})) == 2
                assert await service(user, "rift.players.names", {"server": "arena-2"}) == ["Zed"]
                status = await service(user, "rift.control.status", {"backend_limit": 1})
                assert status["next_backend_offset"] == 1 and status["backend_states"] == rooms[:1]
                status = await service(user, "rift.control.status", {"backend_offset": 1})
                assert status["next_backend_offset"] is None and status["backend_states"][0] == rooms[1]
                assert await service(user, "rift.players.broadcast", {"server": "arena", "text": "only here"}) == 2
                assert b"only here" in alice.message() and b"only here" in zed.message()
                assert denied.where() == "lobby"
                assert await service(user, "rift.players.broadcast-json",
                                     {"server": "arena-2", "text": {"text": "just Zed", "italic": True}}) == 1
                message = zed.message()
                assert b"italic" in message and b"just Zed" in message
                assert alice.where() == "arena"
                assert await service(user, "rift.control.transfer", {"connection_id": row["connection_id"], "backend": "lobby"})
                alice.moved()
                assert alice.where() == "lobby" and (await seen("switch", "Alice"))["previous"] == "arena"
                assert await service(user, "rift.players.kick-json", dict(target, reason={"text": "Farewell", "color": "gold"}))
                code, body = alice.client.receive()
                assert code == alice.ids["disconnect"] and b"Farewell" in body and b"gold" in body
                assert (await seen("leave", "Alice"))["connection_id"] == row["connection_id"]
            hold.write_eof()

        # Force automatic pagination independently of an explicit limit.
        node.stop()
        small = node.source(backend=backend.port, extra="max_payload_bytes=800,")
        node.start(small.replace('"rift.perms.>"', '"rift.perms.>", "rift.server.state"'))
        with (closing(Player(node.game, "First", 774)), closing(Player(node.game, "Second", 774)),
              closing(Player(node.game, "Third", 774))):
            async with node.client("RIFT_TEST_SERVICE") as user:
                names, offset = [], 0
                while offset is not None:
                    page = await service(user, "rift.control.status", {"offset": offset})
                    names.extend(row["name"] for row in page["connections"])
                    assert page["connections_truncated"] == (page["next_offset"] is not None)
                    if page["next_offset"] is not None:
                        assert page["next_offset"] > offset
                    offset = page["next_offset"]
                assert names == ["First", "Second", "Third"]
                assert len(page["connections"]) < 3
                # The server row is over half the available space, but one
                # full connection still fits beside it.
                report = {"server": "lobby", "properties": {"details": "x" * 150}}
                await service(user, "rift.server.state", report)
                page = await service(user, "rift.control.status", {})
                assert page["backend_states"][0]["properties"] == report["properties"]
                assert page["connections"][0]["name"] == "First" and page["next_offset"] == 1


async def last_routes(nodes):
    """Exercise slots 254/255 with a real route in both directions."""
    from cluster_gyr import eventually
    from managed_peers import membership
    from proxy import Backend, Player, offline

    left, right = nodes
    members = high_slot_members(nodes)
    with closing(Backend("lobby")) as backend:
        source = left.source(cluster=membership(left, members, ""), backend=backend.port)
        left.start(source.replace("control=true, players=true", 'control=true, players=true, subscribe={"rift.perms.update.>"}'))
        right.start(echo_config(right, "last:", cluster=membership(right, members, ""), backend=backend.port))
        # Each broker stores the other at the very last remote index.
        for node, peer in ((left, right), (right, left)):
            report = await eventually(lambda: node.command("cluster"),
                                      lambda s: s["peers"][-1]["connected"], timeout=25)
            assert report["slot"] == (CLUSTER_MEMBERS if node is right else CLUSTER_MEMBERS - 1)
            assert len(report["peers"]) == CLUSTER_MEMBERS - 1 and report["peers"][-1]["name"] == peer.name

        async with left.client() as publisher, right.client() as workers, left.client("RIFT_TEST_SERVICE") as operator:
            a, first = await subscribe(workers, "game.work.*", "shared")
            b, second = await subscribe(workers, "game.work.>", "shared")
            ready, signal = await subscribe(workers, "game.ready")
            writers = [first, second, signal]
            await eventually(lambda: left.command("bus publish game.ready ready"),
                             lambda result: result["delivered"] == 1)
            assert unpack_message(await read_frame(ready))[2] == b"ready"
            for i in range(4):
                if i == 1:
                    # Replacing the interest snapshot must carry forward
                    # the last worker served, even on the last route.
                    extra, mark = await subscribe(workers, "game.changed")
                    writers.append(mark)
                    await eventually(lambda: left.command("bus publish game.changed mark"),
                                     lambda result: result["delivered"] == 1)
                    assert unpack_message(await read_frame(extra))[2] == b"mark"
                await publish(publisher, "game.work.test", bytes([i]))
                assert unpack_message(await read_frame(a if i % 2 == 0 else b))[2] == bytes([i])
                # The request creates and removes a reply subscription.
                body = unpack_message(await request(publisher, "game.echo", b"test"))[2]
                assert body == b"last:plugin:test", body

            # Confirm the reverse interest snapshot is installed before
            # login triggers compilation of the remote player's grants.
            identity = offline("LastSlot").hex
            compiled = f"rift.perms.update.{identity}"
            updates, hold = await subscribe(operator, compiled)
            reverse, notice = await subscribe(publisher, "game.reverse")
            await eventually(lambda: right.command("bus publish game.reverse live"),
                             lambda result: result["delivered"] == 1)
            assert unpack_message(await read_frame(reverse))[2] == b"live"
            with closing(Player(right.game, "LastSlot", 774)) as player:
                assert player.where() == "lobby"
                subject, _, body = unpack_message(await read_frame(updates))
                assert subject == compiled.encode() and json.loads(body)["uuid"] == identity
                await eventually(lambda: left.command("cluster players"),
                                 lambda rows: rows and rows[0]["peer"] == right.name)
                row = await service(operator, "rift.network.player", {"player": "LastSlot"})
                assert row["peer"] == right.name and row["server"] == "lobby", row
                assert await service(operator, "rift.players.message",
                                     {"connection_id": row["connection_id"], "text": "last member"})
                assert b"last member" in player.message()
            for writer in (*writers, hold, notice):
                writer.write_eof()
    print("ok: last peer route, queue groups, principal, replies, compiled permissions and remote player actions")


def binary_argument():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    return parser.parse_args().binary.resolve(strict=True)


def main():
    binary = binary_argument()
    with network(binary, ["solo"]) as nodes:
        asyncio.run(asyncio.wait_for(broker(nodes[0]), 40))
    with network(binary, ["solo"]) as nodes:
        asyncio.run(asyncio.wait_for(directory(nodes[0]), 30))
    with network(binary, ["solo"]) as nodes:
        asyncio.run(asyncio.wait_for(player_services(nodes[0]), 40))
    with network(binary, ["solo", "second"]) as nodes:
        asyncio.run(asyncio.wait_for(retained(*nodes), 45))
    with network(binary, ["limits"]) as nodes:
        asyncio.run(asyncio.wait_for(stream_limits(nodes[0]), 90))
    with network(binary, ["gateway", "worker"]) as nodes:
        asyncio.run(asyncio.wait_for(last_routes(nodes), 70))
    print("ok broker TLS, ACLs, groups, binary payloads, Lua and QUIC requests, control, reload and retained streams")


if __name__ == "__main__":
    main()
