#!/usr/bin/env python3
"""Check Minecraft login extensions with independent TCP and HTTP peers."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import struct
import subprocess
from tempfile import TemporaryDirectory
import threading
import time
from urllib.parse import parse_qs, urlsplit
import uuid

from minecraft import Client, PROTOCOLS, login_start, read_varint, string, varint
from operations import config, servers, wait
from proxy import Encrypted, offline, online_login, Player, proxy, rsa_encrypt, SECRET


def blob(data):
    return varint(len(data)) + data


def take(data):
    return data.read(read_varint(data))


def extensions(binary):
    plugin = varint(377) + string("test:settings") + b"\0\xff" * 2048
    cookie = string("test:remember")
    value = blob(bytes(range(256)) * 20)
    reply = varint(377) + b"\x01" + bytes(range(255)) * 4
    observed = {}

    def pending(peer, name):
        if name == "CookieOnly":
            peer.send(5, cookie)
            observed[name] = [peer.receive()]
            raise EOFError
        peer.send(4, plugin)
        row = observed[name] = []
        row.append(peer.receive())
        if name == "PluginOnly":
            raise EOFError
        if name == "Repeated":
            peer.send(4, plugin)
            return
        peer.send(5, cookie)
        row.append(peer.receive())

    def staged(peer, name):
        peer.send(4, plugin)
        observed["staged"] = [peer.receive()]
        peer.send(5, cookie)
        observed["staged"].append(peer.receive())

    def start(port, name, stack):
        client = stack.enter_context(Client(port, 2, 774))
        client.send(0, login_start(name, offline(name), 774))
        kind, data = client.receive()
        assert kind == 3
        client.threshold = read_varint(io.BytesIO(data))
        assert client.receive() == (4, plugin)
        return client

    def ended(client):
        client.read_timeout = 2
        try:
            frame = client.receive()
        except (ConnectionResetError, EOFError):
            return
        raise AssertionError(f"unexpected packet {frame[0]}")

    with servers("lobby", "games") as ((lobby, games), ports), ExitStack() as stack:
        lobby.login_queries = pending
        games.login_queries = staged
        port, _ = stack.enter_context(proxy(binary, config(ports, "fallbacks={lobby={'games'}}")))
        client = start(port, "Reader", stack)
        client.send(2, reply)
        assert client.receive() == (5, cookie)
        client.send(4, cookie + b"\1" + value)
        assert client.receive()[0] == 2
        assert observed["Reader"] == [(2, reply), (4, cookie + b"\1" + value)]
        player = Player.__new__(Player)
        player.protocol, player.ids, player.client = 774, PROTOCOLS[774], client
        client.send(3)
        player.configure()
        assert player.where() == "lobby"
        player.command("server games")
        player.moved()
        assert player.where() == "games"
        assert observed["staged"] == [(2, varint(377) + b"\0"), (4, cookie + b"\0")]
        # A client has already answered a backend-specific request. EOF
        # must not silently restart that exchange on a different server.
        attempts = len(games.login_starts)
        for name, request, response in (
            ("PluginOnly", (4, plugin), (2, reply)),
            ("CookieOnly", (5, cookie), (4, cookie + b"\0")),
        ):
            with Client(port, 2, 774) as interrupted:
                interrupted.send(0, login_start(name, offline(name), 774))
                kind, data = interrupted.receive()
                assert kind == 3
                interrupted.threshold = read_varint(io.BytesIO(data))
                assert interrupted.receive() == request
                interrupted.send(*response)
                assert interrupted.receive()[0] == 0
                assert observed[name] == [response] and len(games.login_starts) == attempts
        # A mismatched reply or duplicate query does not reach the backend.
        wrong = start(port, "Wrong", stack)
        wrong.send(2, varint(378) + b"\0")
        ended(wrong)
        assert not observed["Wrong"]
        duplicate = start(port, "Repeated", stack)
        duplicate.send(2, reply)
        assert duplicate.receive()[0] == 0
        assert observed["Repeated"] == [(2, reply)]
        for name, response in (
            ("Mismatch", string("test:other") + b"\0"),
            ("TooLarge", cookie + b"\1" + blob(bytes(5121))),
            ("InvalidFlag", cookie + b"\2"),
        ):
            invalid = start(port, name, stack)
            invalid.send(2, reply)
            assert invalid.receive() == (5, cookie)
            invalid.send(4, response)
            ended(invalid)
            assert observed[name] == [(2, reply)]
    print("ok: login queries and cookies, staged requests, response matching and size bounds")


@contextmanager
def verifier():
    seen = []
    release = threading.Event()

    class Sessions(BaseHTTPRequestHandler):
        def do_GET(self):
            request = urlsplit(self.path)
            assert request.path == "/verify"
            query = parse_qs(request.query)
            name = query["username"][0]
            seen.append((name, query["serverId"][0]))
            if name.startswith("Hold"):
                release.wait(10)
            profile = json.dumps({"id": offline(name).hex, "name": name, "properties": []}).encode()
            with suppress(OSError):
                self.send_response(200)
                self.send_header("Content-Length", str(len(profile)))
                self.end_headers()
                self.wfile.write(profile)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Sessions) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/verify", seen, release
        finally:
            release.set()
            server.shutdown()
            thread.join(2)


def openssl(*command, data=None):
    return subprocess.run(["openssl", *command], input=data, capture_output=True,
                          timeout=10, check=True).stdout


def challenge(client, start, modern=False):
    client.send(0, start)
    kind, body = client.receive()
    assert kind == 1, (kind, body)
    data = io.BytesIO(body)
    assert take(data) == b""
    key, token = take(data), take(data)
    assert len(token) == 16 and data.read() == (b"\1" if modern else b"")
    return key, token


def signed_login(binary, signed=True):
    # The profile-key challenge is independent of the session-service lookup.
    # This fixture signs its own challenge with a freshly generated test key.
    with TemporaryDirectory() as directory, verifier() as (url, seen, _), \
            servers("lobby", forwarding=True) as ((lobby,), ports):
        key = Path(directory) / "profile.pem"
        openssl("genrsa", "-out", key, "2048")
        public = openssl("pkey", "-in", key, "-pubout", "-outform", "DER")
        expires = struct.pack(">q", int(time.time() * 1000) + 3600000)
        profile = expires + blob(public) + blob(b"test-profile-signature")
        setting = "" if signed else ",signed_chat=false"
        source = config(ports, "authentication={online_mode=true" + setting + "},forwarding={mode='velocity'}")
        with proxy(binary, source, RIFT_TEST_SESSION_URL=url) as (port, _):
            for protocol, version in ((759, 2), (760, 3)):
                name = f"Tester{protocol}"
                player_id = offline(name).bytes
                suffix = b"\1" + player_id if protocol == 760 else b""
                with Client(port, 2, protocol) as client:
                    server, token = challenge(client, string(name) + b"\x01" + profile + suffix)
                    secret, salt = os.urandom(16), os.urandom(8)
                    proof = openssl("dgst", "-sha256", "-sign", key, data=token + salt)
                    client.send(1, blob(rsa_encrypt(server, secret)) + b"\0" + salt + blob(proof))
                    client.socket = client.reader = Encrypted(client.socket, client.reader, secret)
                    kind, body = client.receive()
                    assert kind == 3, (kind, body)
                    client.threshold = read_varint(io.BytesIO(body))
                    assert client.receive() == (2, player_id + string(name) + b"\0")
                    assert seen[-1][0] == name
                    forwarded = varint(version if signed else 1) + string("127.0.0.1") + player_id + string(name) + b"\0"
                    material = profile + suffix if signed else b""
                    assert lobby.forwarded[-1] == forwarded + material
                    assert lobby.login_starts[-1] == (b"\1" + profile if signed else b"\0") + suffix
    print("ok: 1.19 login challenge with", "signed chat" if signed else "unsigned chat")


def auth_budget(binary):
    with verifier() as (url, seen, release), servers("lobby", forwarding=True) as ((lobby,), ports):
        extra = "authentication={online_mode=true,timeout_ms=1700},forwarding={mode='velocity'}"
        with proxy(binary, config(ports, extra), RIFT_TEST_SESSION_URL=url) as (port, _), ExitStack() as stack:
            clients = [stack.enter_context(Client(port, 2, 774)) for _ in range(12)]

            def prepare(pair):
                n, client = pair
                key, token = challenge(client, login_start(f"Hold{n}", uuid.uuid4(), 774), True)
                secret = os.urandom(16)
                return client, secret, blob(rsa_encrypt(key, secret)) + blob(rsa_encrypt(key, token))

            # Prepare first, so all four active workers and the eight queued
            # clients have nearly the same deadline regardless of RSA speed.
            with ThreadPoolExecutor(max_workers=12) as pool:
                prepared = list(pool.map(prepare, enumerate(clients)))
            started = time.monotonic()
            for client, secret, response in prepared:
                client.send(1, response)
                client.socket = client.reader = Encrypted(client.socket, client.reader, secret)
                client.deadline = started + 3
            wait(lambda: len(seen) >= 4, "authentication workers did not start")
            try:
                for client in clients:
                    kind, body = client.receive()
                    assert kind == 0 and b"cannot be reached" in body, (kind, body)
            finally:
                release.set()
            assert not lobby.forwarded
            # A timeout must not strand the job or confuse its response with
            # that of the next player.
            (kind, data), fresh = online_login(port, "Fresh", 774)
            try:
                assert kind == 3, (kind, data)
                assert seen[-1] == ("Fresh", fresh.server_hash)
                assert len(lobby.forwarded) == 1
            finally:
                fresh.socket.close()
    print("ok: a bounded session lookup queue, timeout recovery and fresh authentication")


def local_endpoint(binary):
    with TemporaryDirectory() as directory:
        path = Path(directory) / "auth.lua"
        path.write_text(config({"lobby": 25566}, "authentication={online_mode=true},forwarding={mode='velocity'}"))
        for address, valid in (
            ("http://127.0.0.1:23456/check", True),
            ("http://127.0.0.1:0/check", False),
            ("http://192.0.2.3:23456/check", False),
            ("http://127.0.0.1:23456/", True),
            ("http://127.0.0.1:23456/check?arg=1", False),
            ("http://127.0.0.1:23456/invalid path", False),
            ("http://127.0.0.1:23456/" + "a" * 280, False),
        ):
            env = os.environ | {"RIFT_TEST_SESSION_URL": address, "RIFT_FORWARDING_SECRET": SECRET.decode()}
            result = subprocess.run([binary, "check", path], env=env, capture_output=True, timeout=5)
            assert (result.returncode == 0) == valid, (address, result.stderr)
    print("ok: session test endpoint validation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    exe = parser.parse_args().binary.resolve(strict=True)
    for check in (extensions, local_endpoint, signed_login, auth_budget):
        check(exe)
    signed_login(exe, signed=False)
