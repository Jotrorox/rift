#!/usr/bin/env python3
"""Exercise the broker through an independent QUIC implementation.

    python -m pip install aioquic==1.2.0
    python tests/bus_gyr.py --binary ./rift

No account, game downloads or external servers are needed. All addresses,
certificates, keys and tokens belong to this temporary test network.
"""
import argparse
import asyncio
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import datetime, timedelta, timezone
import errno
import http.client
from ipaddress import ip_address
import json
import os
from pathlib import Path
import secrets
import socket
import struct
import subprocess
import tempfile
import time

from aioquic.asyncio.client import connect
from aioquic.quic.configuration import QuicConfiguration
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


HOST = "127.0.0.1"
ALPN = "rift-messaging/1"
OK = b"\x02"
BIG = bytes(range(256)) * 2048


def addresses(n, kind=socket.SOCK_STREAM):
    sockets = [socket.socket(socket.AF_INET, kind) for _ in range(n)]
    try:
        for s in sockets:
            s.bind((HOST, 0))
        return [s.getsockname()[1] for s in sockets]
    finally:
        for s in sockets:
            s.close()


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


async def read_frame(reader):
    async def read():
        size = int.from_bytes(await reader.readexactly(4), "big")
        assert 0 < size <= 1_114_112, size
        return await reader.readexactly(size)
    return await asyncio.wait_for(read(), 5)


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


async def subscribe(bus, pattern, group="", local=False):
    reader, writer = await bus.create_stream()
    writer.write(frame(6, string(pattern), string(group), b"\x01" if local else b""))
    assert await read_frame(reader) == OK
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

    def start(self, source):
        self.config.write_text(source)
        with self.log.open("ab") as log:
            self.process = subprocess.Popen([self.binary, "--config", self.config], cwd=self.root,
                                            env=self.env, stdout=log, stderr=log)
        end = time.monotonic() + 10
        while self.process.poll() is None and time.monotonic() < end:
            try:
                self.command("status")
                return
            except OSError:
                time.sleep(0.02)
        raise AssertionError(self.log.read_text())

    def stop(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        code = self.process.returncode
        self.process = None
        assert code in (0, -15), (code, self.log.read_text())

    def admin_client(self):
        # macOS occasionally runs out of loopback source ports while several
        # suites poll concurrently. Only retry before submitting a request.
        client = http.client.HTTPConnection(HOST, self.admin, timeout=5)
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
            return {key: int(count) for key, count in (line.split() for line in
                    response.read().decode().splitlines() if line.startswith(("rift_bus_", "rift_cluster_")))}
        finally:
            client.close()

    @asynccontextmanager
    async def client(self, variable="RIFT_TEST_BUS"):
        cfg = QuicConfiguration(is_client=True, alpn_protocols=[ALPN], cafile=str(self.root / "ca.pem"),
                                idle_timeout=6)
        async with connect(HOST, self.bus, configuration=cfg) as client:
            if variable:
                assert await send_one(client, frame(1, string(self.env[variable]))) == OK
            yield client


@contextmanager
def network(binary, names):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        identities(root, names)
        tcp, udp = addresses(2 * len(names)), addresses(2 * len(names), socket.SOCK_DGRAM)
        token = secrets.token_hex(24)
        nodes = [Proxy(binary, root, name, tcp[2*i:2*i+2], udp[2*i:2*i+2], token)
                 for i, name in enumerate(names)]
        try:
            yield nodes
        finally:
            for node in nodes:
                node.stop()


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


def consumer(name="worker", pattern="game.job", start=0, wait=60000, pending=2):
    return frame(12, string("jobs"), string(name), string(pattern), struct.pack(">QII", start, wait, pending))


def ack(sequence, name="worker"):
    return frame(15, string("jobs"), string(name), struct.pack(">Q", sequence))


async def fetch(client, name="worker", limit=32):
    reader, writer = await client.create_stream()
    writer.write(frame(13, string("jobs"), string(name), struct.pack(">I", limit)))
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
    streams = { jobs = { subjects = {"game.>"}, max_messages = 3, max_consumers = 8 } },'''
    source = node.source(extra=extra)
    path = node.root / "bus.bin"
    node.check(source, True)
    node.check(source.replace("max_messages = 3", "max_messages = 257"), False)
    node.check(source.replace("max_consumers = 8", "max_consumers = -1"), False)
    node.check(source.replace("max_messages = 3", "max_bytes=32, max_payload_bytes=33"), False)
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
        failure(await send_one(client, consumer(pending=65)), 2)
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
        # The byte ring wraps in the middle of a payload. Both count and byte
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
    with network(binary, ["solo", "second"]) as nodes:
        asyncio.run(asyncio.wait_for(retained(*nodes), 45))
    print("ok broker TLS, ACLs, groups, binary payloads, Lua and QUIC requests, control, reload and retained streams")


if __name__ == "__main__":
    main()
