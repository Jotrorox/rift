#!/usr/bin/env python3
"""End-to-end checks of the Gyr proxy against scripted backends (Python 3.11+).

    tests/proxy.py --binary ./rift

Also covers the Lua file and its hooks,
/server, fallback, Velocity forwarding, status, and compression thresholds
that differ between the two sides.
"""
import argparse
import base64
import contextlib
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit
import uuid

from network_gyr import world

from minecraft import Client, PROTOCOLS, connection_options, empty_chat_update, login_start, read_varint, status, string, varint

SECRET = b"a test secret"
MODERN = [number for number in PROTOCOLS if number >= 764]
BIG = bytes(range(256)) * 2000


def offline(name):
    return uuid.UUID(bytes=hashlib.md5(f"OfflinePlayer:{name}".encode()).digest(), version=3)


class Backend:
    """A server that logs players in and answers in play; one thread per client."""

    def __init__(self, name, threshold=256, forwarding=False, port=0, *, session_seconds=60, status_json=None):
        self.name, self.threshold, self.forwarding = name, threshold, forwarding
        self.session_seconds = session_seconds
        self.status_json = status_json
        self.players, self.settings, self.forwarded, self.handshakes = [], [], [], []
        self.protocols, self.login_starts, self.login_intents = [], [], []
        self.refuse = None
        self.bad_profile = None
        self.login_queries = None
        self.listener = socket.create_server(("127.0.0.1", port))
        self.port = self.listener.getsockname()[1]
        self.sockets = []
        self.errors = []
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                sock, _ = self.listener.accept()
            except OSError:
                return
            self.sockets.append(sock)
            threading.Thread(target=self.run, args=(sock,), daemon=True).start()

    def run(self, sock):
        try:
            self.session(sock)
        except (EOFError, OSError):
            pass
        except Exception as error:  # reported by the test
            self.errors.append(error)
        finally:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()

    def session(self, sock):
        peer = Client.__new__(Client)
        peer.socket, peer.reader, peer.threshold = sock, sock.makefile("rb"), None
        peer.compressed_packets = peer.sent_compressed_packets = 0
        peer.deadline = time.monotonic() + self.session_seconds
        _, body = peer.receive()
        body = io.BytesIO(body)
        protocol = read_varint(body)
        self.protocols.append(protocol)
        self.handshakes.append(body.read(read_varint(body)))
        body.read(2)
        intent = read_varint(body)
        if intent == 1:
            peer.receive()
            status_json = self.status_json if self.status_json is not None else f'{{"description":"{self.name}"}}'
            peer.send(0, string(status_json))
            peer.send(*peer.receive())
            return
        self.login_intents.append(intent)
        _, body = peer.receive()
        body = io.BytesIO(body)
        name = body.read(read_varint(body)).decode()
        self.login_starts.append(body.read())
        if self.refuse:
            peer.send(0, string('{"text":"%s"}' % self.refuse))
            return
        identity = offline(name)
        if self.forwarding:
            peer.send(4, varint(0xFFFFFF85) + string("velocity:player_info") + b"\4")
            packet_id, body = peer.receive()
            assert packet_id == 2 and body[:6] == varint(0xFFFFFF85) + b"\1", body[:10]
            mac, data = body[6:38], body[38:]
            assert hmac.digest(SECRET, data, "sha256") == mac, "forwarding signature"
            self.forwarded.append(data)
            fields = io.BytesIO(data)
            read_varint(fields)
            fields.read(read_varint(fields))
            identity = uuid.UUID(bytes=fields.read(16))
        if self.threshold >= 0:
            peer.send(3, varint(self.threshold))
            peer.threshold = self.threshold
        if self.login_queries:
            self.login_queries(peer, name)
        profile = string(str(identity)) if protocol < 735 else identity.bytes
        if self.bad_profile is not None:
            peer.send(2, self.bad_profile)
            return
        peer.send(2, profile + string(name) + (b"\0" if protocol >= 759 else b"")
                  + (uuid.UUID(int=2).bytes if protocol >= 776 else b"")
                  + connection_options(protocol, peer.threshold)
                  + (b"\0" if protocol in (766, 767) else b""))
        assert peer.receive() == (3, b"")
        self.players.append(name)
        finish = 3 if protocol >= 766 else 2
        peer.send(7 if protocol >= 766 else 5, b"registry of " + self.name.encode())
        peer.send(finish)
        while (packet := peer.receive()) != (finish, b""):
            if packet[0] == 0:
                self.settings.append(packet[1])
        peer.send(PROTOCOLS[protocol]["join"], world(protocol, 42)[0])
        # In play: 0x7e says who this is, 0x7f echoes, 0x7d closes.
        while True:
            packet_id, body = peer.receive()
            if packet_id == 0x7E:
                peer.send(0x7E, self.name.encode())
            elif packet_id == 0x7F:
                peer.send(0x7F, body)
            elif packet_id == 0x7D:
                return
            elif packet_id == PROTOCOLS[protocol]["command"]:
                peer.send(0x7C, body)

    def stop_accepting(self):
        # On Linux a blocking accept in another thread can keep a closed
        # listening socket alive until it has accepted one more connection.
        with contextlib.suppress(OSError):
            self.listener.shutdown(socket.SHUT_RDWR)
        self.listener.close()

    def close(self):
        self.stop_accepting()
        for sock in self.sockets:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)


class Player:
    def __init__(self, port, name, protocol, hostname="localhost", *, preamble=b""):
        self.protocol, self.ids = protocol, PROTOCOLS[protocol]
        self.client = Client(port, 2, protocol, hostname, preamble=preamble)
        self.client.send(0, login_start(name, offline(name), protocol))
        while True:
            packet_id, body = self.client.receive()
            if packet_id == 3:
                threshold = read_varint(io.BytesIO(body))
                self.client.threshold = threshold
            elif packet_id == 0:
                self.kicked = body
                return
            else:
                assert packet_id == 2, packet_id
                break
        self.kicked = None
        self.client.send(3)
        self.client.send(0, b"settings of " + name.encode())
        self.configure()

    def configure(self):
        finish = 3 if self.protocol >= 766 else 2
        self.registry = None
        while True:
            packet_id, body = self.client.receive()
            if packet_id == finish:
                break
            self.registry = body
        self.client.send(finish)
        # This fixture sends a complete world after its synthetic registry.
        # Specialized backends have their own packet assertions.
        if self.registry and self.registry.startswith(b"registry of "):
            packet_id, body = self.client.receive()
            assert packet_id == self.ids["join"] and body == world(self.protocol, 42)[0], (packet_id, body[:100])

    def where(self):
        self.client.send(0x7E)
        packet_id, body = self.client.receive()
        assert packet_id == 0x7E, (packet_id, body)
        return body.decode()

    def echo(self, data):
        self.client.send(0x7F, data)
        assert self.client.receive() == (0x7F, data)

    def command_body(self, line):
        tail = bytes(16) + empty_chat_update(self.protocol) if self.protocol < 766 else b""
        return string(line) + tail

    def command(self, line):
        self.client.send(self.ids["command"], self.command_body(line))

    def moved(self):
        """The proxy starts a new configuration; packets already on the way are fine."""
        packet_id, _ = self.client.receive()
        assert packet_id == self.ids["start_configuration"], packet_id
        self.client.send(0x7F, b"meant for the old server")
        self.client.send(self.ids["configuration_ack"])
        self.configure()

    def message(self):
        packet_id, body = self.client.receive()
        assert packet_id == self.ids["system_chat"], packet_id
        return body

    def close(self):
        # A FIN can be queued while the previous backend is still draining.
        # Wait for the proxy to release the player before reusing this name.
        try:
            self.client.socket.shutdown(socket.SHUT_WR)
            self.client.reader.read()
        except OSError:
            pass
        finally:
            self.client.__exit__()


@contextlib.contextmanager
def proxy(binary, config, **env):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "rift.lua"
        path.write_text(config)
        log = open(Path(directory) / "log", "w+")
        process = subprocess.Popen([binary, "--config", str(path)], stdout=log, stderr=log,
                                   env=os.environ | {"RIFT_FORWARDING_SECRET": SECRET.decode()} | env)

        def text():
            return (Path(directory) / "log").read_text()

        try:
            deadline = time.monotonic() + 10
            while not (found := re.search(r"listening on 127\.0\.0\.1:(\d+)", text())):
                assert process.poll() is None and time.monotonic() < deadline, text()
                time.sleep(0.02)
            yield int(found[1]), text
            assert process.poll() is None, text()
        finally:
            process.kill()
            process.wait()
            log.close()


def configuration(*backends, extra=""):
    listed = ", ".join(f'{b.name} = "127.0.0.1:{b.port}"' for b in backends)
    return f"""
local seen = 0
return {{
    authentication = {{allow_offline_hooks = true}},
    translation = {{detect = false}},
    server_list = false,
    listeners = {{ public = "127.0.0.1:0" }},
    backends = {{ {listed} }},
    routes = {{ public = {{ ["localhost"] = "{backends[0].name}" }} }},
    {extra}
}}
"""


def check_switch(binary):
    from presentation_gyr import component, plain as plain_text
    lobby, games = Backend("lobby", 256), Backend("games", 64)
    plain = Backend("plain", -1)
    with proxy(binary, configuration(lobby, games, plain)) as (port, _):
        for protocol in MODERN:
            player = Player(port, "Walker", protocol)
            assert player.registry == b"registry of lobby" and player.where() == "lobby"
            player.command("say hello")
            assert player.client.receive() == (0x7C, player.command_body("say hello"))
            for target in (games, plain, lobby):
                player.command(f"server {target.name}")
                player.moved()
                assert player.registry == b"registry of " + target.name.encode()
                assert player.where() == target.name
                for data in (b"", b"small", b"x" * 63, b"x" * 300, BIG):
                    player.echo(data)
                assert target.settings[-1] == b"settings of Walker"
            player.command("server lobby")
            assert b"already" in player.message()
            player.command("server nowhere")
            assert b"cannot join" in player.message()
            assert player.where() == "lobby"
            player.close()
        games.refuse = "Full."
        player = Player(port, "Walker", 774)
        player.command("server games")
        failure = component(io.BytesIO(player.message()), player.protocol)
        assert plain_text(failure) == "Unable to switch servers: Full.", failure
        games.refuse = None
        for bad, why in ((b"", b"invalid"), (offline("Wrong").bytes + string("Walker") + b"\0", b"identity"),
                         (offline("Walker").bytes + string("Wrong") + b"\0", b"invalid"),
                         (offline("Walker").bytes + string("Walker") + b"\x01", b"invalid")):
            games.bad_profile = bad
            player.command("server games")
            assert why in player.message()
            assert player.where() == "lobby"
        games.stop_accepting()
        player.command("server games")
        assert b"cannot be reached" in player.message()
        assert player.where() == "lobby"
        player.close()
    for backend in (lobby, games, plain):
        assert not backend.errors, backend.errors
        backend.close()
    print(f"ok: /server on {len(MODERN)} versions, across thresholds 256, 64 and none")


def check_fallback(binary):
    lobby, games = Backend("lobby", 256), Backend("games", 64)
    with proxy(binary, configuration(lobby, games, extra="fallback = true,")) as (port, _):
        for protocol in MODERN:
            player = Player(port, "Faller", protocol)
            player.command("server games")
            player.moved()
            player.client.send(0x7D)
            player.moved()
            assert player.where() == "lobby"
            player.close()
        # The other server is down too.
        player = Player(port, "Faller", 774)
        games.close()
        time.sleep(0.05)
        player.client.send(0x7D)
        packet_id, body = player.client.receive()
        assert packet_id == player.ids["disconnect"] and b"connection was lost" in body
        player.close()
    lobby.close()
    print("ok: fallback, and the kick when there is nowhere to go")


def check_hooks(binary):
    lobby, games = Backend("lobby"), Backend("games")
    hooks = """
    rate_limit = false,
    on_handshake = function(c)
        seen = seen + 1
        assert(c.listener == "public" and c.peer_ip == "127.0.0.1")
        if c.host == "games.example" then return "games" end
        if c.host == "broken.example" then error("on purpose") end
        if c.host == "typo.example" then return "gamse" end
    end,
    on_login = function(p)
        if p.name == "Banned" then return 'You are "banned", ' .. p.name end
        print("login", p.name, p.uuid, p.protocol, seen, rift.players())
    end,
"""
    with proxy(binary, configuration(lobby, games, extra=hooks)) as (port, log):
        for host, expected in (("localhost", "lobby"), ("games.example", "games"),
                               ("LOCALHOST", "lobby"), ("localhost.", "lobby")):
            player = Player(port, "Hooked", 774, host)
            assert player.where() == expected, host
            player.close()
        for host, why in (("nowhere.example", b"no server"), ("broken.example", b"could not choose"),
                          ("typo.example", b"could not choose")):
            player = Player(port, "Hooked", 774, host)
            assert why in player.kicked, (host, player.kicked)
            player.close()
        player = Player(port, "Banned", 774)
        assert player.kicked[1:] == b'{"text":"You are \\"banned\\", Banned"}', player.kicked
        player.close()
        assert f"login\tHooked\t{offline('Hooked')}\t774\t1\t0" in log(), log()
        assert "on purpose" in log()
        # As many at once as macOS queues for one listener (kern.ipc.somaxconn is
        # 128), every one through both hooks.
        failed = []

        def visit(i):
            try:
                player = Player(port, f"P{i}", 774, "games.example")
                assert player.where() == "games"
                player.close()
            except Exception as error:
                failed.append(error)
        threads = [threading.Thread(target=visit, args=(i,)) for i in range(100)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not failed, failed[:3]
        assert status(port)["description"] == "lobby"
        assert status(port, hostname="games.example")["description"] == "games"
    lobby.close()
    games.close()
    print("ok: on_handshake, on_login, status by hostname, 100 players at once")


def check_initial_routes(binary):
    with contextlib.closing(Backend("lobby")) as lobby, contextlib.closing(Backend("games")) as games:
        hooks = """
        network = { initial = {"games"}, access = {lobby = {deny = {"Blocked"}}} },
        fallback = true,
        fallbacks = { games = {"lobby"} },
        on_login = function(p)
            if p.hostname == "denied.example" then
                assert(p.default_server == nil)
                return "Invalid invitation"
            end
        end,
        on_initial_server = function(p)
            if p.hostname == "localhost" or p.hostname == "wild.example" then
                assert(p.default_server == "lobby")
            else
                assert(p.default_server == nil)
                if p.hostname == "dynamic.example" then return "games" end
            end
        end,
        """
        config = configuration(lobby, games, extra=hooks)
        with proxy(binary, config) as (port, _):
            for name, host, backend in (("Matched", "localhost", "lobby"),
                                        ("Dynamic", "dynamic.example", "games")):
                with contextlib.closing(Player(port, name, 774, host)) as player:
                    assert not player.kicked and player.where() == backend, (host, player.kicked)
            for name, host, reason in (("Unknown", "unknown.example", b"no server"),
                                       ("Denied", "denied.example", b"Invalid invitation"),
                                       ("Blocked", "localhost", b"cannot join")):
                with contextlib.closing(Player(port, name, 774, host)) as player:
                    assert player.kicked and reason in player.kicked, (host, player.kicked)
            assert status(port)["description"] == "lobby"
        # A table containing only '*' is still a hostname policy.
        with proxy(binary, config.replace('["localhost"]', '["*"]')) as (port, _):
            with contextlib.closing(Player(port, "Wildcard", 774, "wild.example")) as player:
                assert not player.kicked and player.where() == "lobby"
        direct = config.replace('{ ["localhost"] = "lobby" }', '"lobby"')
        with proxy(binary, direct) as (port, _):
            with contextlib.closing(Player(port, "Direct", 774)) as player:
                assert not player.kicked and player.where() == "games"
        # An explicit hook choice and an initial list are both complete
        # decisions. Neither can silently send a player to an unrelated server.
        games.stop_accepting()
        for source, host in ((config, "dynamic.example"), (direct, "localhost")):
            with proxy(binary, source) as (port, _):
                with contextlib.closing(Player(port, "Unavailable", 774, host)) as player:
                    assert player.kicked, host
        assert not lobby.errors and not games.errors, (lobby.errors, games.errors)
    print("ok: unmatched login hooks, hostname routes, access, explicit destinations and fallbacks")


def check_forwarding(binary):
    lobby, games = Backend("lobby", forwarding=True), Backend("games", forwarding=True)
    extra = 'forwarding = { mode = "velocity" },'
    with proxy(binary, configuration(lobby, games, extra=extra)) as (port, _):
        player = Player(port, "Forwarded", 774)
        player.command("server games")
        player.moved()
        assert player.where() == "games"
        player.close()
    expected = (b"\4" + string("127.0.0.1") + offline("Forwarded").bytes + string("Forwarded") + b"\0")
    assert lobby.forwarded == games.forwarded == [expected], lobby.forwarded
    with proxy(binary, configuration(lobby, games)) as (port, _):
        assert b"not configured" in Player(port, "Forwarded", 774).kicked
    lobby.close()
    games.close()
    print("ok: Velocity forwarding, signed, to the first server and the next")


class Cfb8:
    """AES-128 in CFB8, written out so that it shares nothing with the proxy's."""

    def __init__(self, key, decrypt, vector=None):
        self.sbox = self.make_sbox()
        words = [list(key[i:i + 4]) for i in range(0, 16, 4)]
        rcon = 1
        for i in range(4, 44):
            word = words[i - 1]
            if i % 4 == 0:
                word = [self.sbox[b] for b in word[1:] + word[:1]]
                word[0] ^= rcon
                rcon = self.double(rcon)
            words.append([a ^ b for a, b in zip(words[i - 4], word)])
        self.keys = [sum(words[i:i + 4], []) for i in range(0, 44, 4)]
        self.register, self.decrypt = bytes(vector or key), decrypt

    @staticmethod
    def double(x):
        return (x << 1) ^ (0x11B if x & 0x80 else 0)

    @classmethod
    def make_sbox(cls):
        power, log, x = [0] * 255, [0] * 256, 1
        for i in range(255):
            power[i], log[x] = x, i
            x ^= cls.double(x)
        sbox = [0x63] * 256
        for i in range(1, 256):
            b = power[(255 - log[i]) % 255]
            sbox[i] = 0x63 ^ b
            for shift in range(1, 5):
                sbox[i] ^= ((b << shift) | (b >> (8 - shift))) & 0xFF
        return sbox

    def block(self, data):
        state = [a ^ b for a, b in zip(data, self.keys[0])]
        for turn in range(1, 11):
            state = [self.sbox[state[(i + 4 * (i % 4)) % 16]] for i in range(16)]
            if turn < 10:
                mixed = []
                for c in range(0, 16, 4):
                    a = state[c:c + 4]
                    t = a[0] ^ a[1] ^ a[2] ^ a[3]
                    mixed += [a[i] ^ t ^ self.double(a[i] ^ a[(i + 1) % 4]) for i in range(4)]
                state = mixed
            state = [a ^ b for a, b in zip(state, self.keys[turn])]
        return state

    def __call__(self, data):
        out = bytearray()
        for byte in data:
            result = byte ^ self.block(self.register)[0]
            out.append(result)
            self.register = self.register[1:] + bytes([byte if self.decrypt else result])
        return bytes(out)


class Encrypted:
    """A socket and its reader, encrypted as a Minecraft client's."""

    def __init__(self, sock, reader, key, vector=None, incoming=None, incoming_vector=None):
        self.sock, self.reader = sock, reader
        self.encrypt = Cfb8(key, False, vector)
        self.decrypt = Cfb8(incoming or key, True, incoming_vector)

    def sendall(self, data):
        self.sock.sendall(self.encrypt(data))

    def read(self, count):
        return self.decrypt(self.reader.read(count))

    def settimeout(self, seconds):
        self.sock.settimeout(seconds)

    def close(self):
        self.reader.close()
        self.sock.close()


def rsa_encrypt(public_key, data):
    """By OpenSSL, which also checks that it can read the key."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "key.der"
        path.write_bytes(public_key)
        return subprocess.run(["openssl", "pkeyutl", "-encrypt", "-pubin", "-keyform", "DER",
                               "-inkey", str(path)], input=data, capture_output=True, check=True).stdout


def hkdf(salt, secret, info, size):
    key = hmac.digest(salt, secret, "sha256")
    assert size <= 32
    return hmac.digest(key, info + b"\1", "sha256")[:size]


def x25519(scalar, point):
    """RFC 7748, written out so that it shares nothing with the proxy's."""
    prime = 2**255 - 19
    k = int.from_bytes(scalar, "little") & ~7 & (1 << 255) - 1 | 1 << 254
    x = int.from_bytes(point, "little") & (1 << 255) - 1
    x2, z2, x3, z3 = 1, 0, x, 1
    for bit in range(254, -1, -1):
        swap = k >> bit & 1
        if swap:
            x2, z2, x3, z3 = x3, z3, x2, z2
        a, b, c, d = x2 + z2, x2 - z2, x3 + z3, x3 - z3
        aa, bb, da, cb = a * a, b * b, d * a, c * b
        x3, z3 = (da + cb) ** 2 % prime, x * (da - cb) ** 2 % prime
        x2, z2 = aa * bb % prime, (aa - bb) * (aa + 121665 * (aa - bb)) % prime
        if swap:
            x2, z2, x3, z3 = x3, z3, x2, z2
    return (x2 * pow(z2, -1, prime) % prime).to_bytes(32, "little")


def java_random(seed, count):
    """The bytes of java.util.Random.nextBytes."""
    state, out = (seed ^ 0x5DEECE66D) & (1 << 48) - 1, b""
    while len(out) < count:
        state = (state * 0x5DEECE66D + 11) & (1 << 48) - 1
        out += struct.pack("<I", state >> 16)
    return out[:count]


def exchange_login(client, name, protocol, body, spoil):
    """The login of 26.4: an X25519 exchange, a proof and then a plain switch."""
    data = io.BytesIO(body)
    salt = data.read(8)
    server_id, key = (data.read(read_varint(data)) for _ in range(2))
    assert server_id == b"server" and data.read() == b"\1"
    prefix = bytes.fromhex("302a300506032b656e032100")
    assert key.startswith(prefix) and len(key) == 44
    private = os.urandom(32)
    public = prefix + x25519(private, b"\t" + bytes(31))
    # Minecraft's constant salt follows the one of this login.
    base = salt + bytes.fromhex("2c57d311d9daf28773382f892c0a48fc5e4ac355533c9a90")
    joint = x25519(private, key[12:])
    about = b";a=" + server_id + b";b=" + name.encode()
    numbered = about + b";protocol=" + str(protocol).encode()
    incoming = hkdf(base, joint, b"a_to_b" + numbered, 16)
    outgoing = hkdf(base, joint, b"b_to_a" + numbered, 16)
    digest = hmac.digest(hkdf(base, joint, b"authenticate" + about, 32), key + b"+" + public, "sha256")
    client.server_hash = base64.b32hexencode(digest).decode()[:40]
    proof = hmac.digest(hkdf(base, joint, b"verify" + about, 32), b"+".join(
        (struct.pack(">i", protocol), salt, b"\1", server_id, key, name.encode(), public)), "sha256")
    sent = bytes(32) if spoil == "token" else proof
    client.send(1, varint(len(public)) + public + sent)
    packet_id, body = client.receive()
    if packet_id != 6:
        return (packet_id, body), client  # refused before the switch
    assert body == b"\1" and spoil is None
    client.send(5)
    seed = 1
    for byte in struct.unpack("32b", proof):
        seed = seed * 31 + byte & 0xFFFFFFFF
    vectors = java_random(seed - (seed >> 31 << 32), 32)
    client.socket = client.reader = Encrypted(client.socket, client.reader, outgoing, vectors[16:],
                                              incoming, vectors[:16])
    return client.receive(), client


def online_login(port, name, protocol, spoil=None, *, intent=2):
    """What the encrypted client is told first: (packet ID, body), and the client."""
    client = Client(port, intent, protocol)
    client.send(0, login_start(name, uuid.uuid4(), protocol))
    packet_id, body = client.receive()
    assert packet_id == 1, (packet_id, body)
    if protocol >= 778:
        return exchange_login(client, name, protocol, body, spoil)
    data = io.BytesIO(body)
    server_id, key, token = (data.read(read_varint(data)) for _ in range(3))
    assert server_id == b"" and len(token) == 16
    assert data.read() == (b"\1" if protocol >= 766 else b"")
    secret = os.urandom(16)
    sent = bytes(16) if spoil == "token" else token
    answer = [varint(256) + rsa_encrypt(key, secret), varint(256) + rsa_encrypt(key, sent)]
    client.send(1, (b"\1" if protocol in (759, 760) else b"").join(answer))
    if spoil == "token":
        return client.receive(), client
    client.socket = client.reader = Encrypted(client.socket, client.reader, secret)
    digest = int.from_bytes(hashlib.sha1(secret + key).digest(), "big", signed=True)
    client.server_hash = f"{digest:x}"
    return client.receive(), client


def check_online(binary):
    asked = []
    profile = {"id": "07" * 16, "name": "Notch", "properties": [
        {"name": "textures", "value": "dGV4" * 500, "signature": "c2ln" * 171}, {"name": "plain", "value": "é"}]}

    class Session(BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(parse_qs(urlsplit(self.path).query))
            name = asked[-1]["username"][0]
            self.send_response(200 if name in ("Notch", "Liar") else 204 if name == "Cracked" else 503)
            data = json.dumps(profile).encode() if name in ("Notch", "Liar") else b""
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Session)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    lobby, games = Backend("lobby", 256, forwarding=True), Backend("games", -1, forwarding=True)
    extra = 'forwarding = { mode = "velocity" }, authentication = { online_mode = true },'
    url = f"http://127.0.0.1:{server.server_port}/session/minecraft/hasJoined"
    with proxy(binary, configuration(lobby, games, extra=extra), RIFT_TEST_SESSION_URL=url) as (port, _):
        properties = varint(2)
        for item in profile["properties"]:
            properties += string(item["name"]) + string(item["value"])
            properties += b"\1" + string(item["signature"]) if "signature" in item else b"\0"
        for protocol in (393, 754, 759, 760, 761, *MODERN):
            (packet_id, body), client = online_login(port, "Notch", protocol)
            assert packet_id == 3, (protocol, packet_id, body)
            assert asked[-1] == {"username": ["Notch"], "serverId": [client.server_hash]}
            client.threshold = read_varint(io.BytesIO(body))
            user = uuid.UUID(hex=profile["id"])
            login = (string(str(user)) if protocol < 735 else user.bytes) + string("Notch")
            if protocol >= 759:
                login += properties
            if protocol in (766, 767):
                login += b"\0"
            if protocol >= 776:
                login += uuid.UUID(int=2).bytes
            login += connection_options(protocol, client.threshold)
            assert client.receive() == (2, login), protocol
            client.socket.close()
        expected = string("127.0.0.1") + b"\7" * 16 + string("Notch") + properties
        assert [data[1:] for data in lobby.forwarded] == [expected] * (5 + len(MODERN))
        assert [data[0] for data in lobby.forwarded][:5] == [1, 1, 1, 1, 4]
        # On to play and to another server, encrypted all along.
        (packet_id, body), client = online_login(port, "Notch", 774)
        client.threshold = read_varint(io.BytesIO(body))
        assert client.receive()[0] == 2
        player = Player.__new__(Player)
        player.protocol, player.ids, player.client = 774, PROTOCOLS[774], client
        client.send(3)
        player.configure()
        assert player.where() == "lobby"
        player.echo(BIG[:5000])
        player.command("server games")
        player.moved()
        assert player.where() == "games"
        player.echo(BIG[:5000])
        client.socket.close()
        for protocol in (774, 779):
            for name, why in (("Cracked", b"could not be verified"), ("Liar", b"could not be verified"),
                              ("Outage", b"cannot be reached")):
                (packet_id, body), client = online_login(port, name, protocol)
                assert packet_id == 0 and why in body, (protocol, name, packet_id, body)
                client.socket.close()
            count = len(asked)
            (packet_id, body), client = online_login(port, "Notch", protocol, spoil="token")
            assert packet_id == 0 and b"could not be verified" in body and len(asked) == count
            client.socket.close()
    # Across the 26.2 boundary the additional UUID is a session identifier.
    # It must never replace a verified identity or truncate its signed data.
    for front, back in ((775, 776), (776, 775), (776, 778), (778, 776)):
        address = f'"127.0.0.1:{lobby.port}"'
        config = configuration(lobby, extra=extra).replace(address, f'{{ address = {address}, version = {back} }}')
        with proxy(binary, config, RIFT_TEST_SESSION_URL=url) as (port, _):
            (packet_id, body), client = online_login(port, "Notch", front)
            assert packet_id == 3, (front, back, packet_id, body)
            client.threshold = read_varint(io.BytesIO(body))
            packet_id, data = client.receive()
            assert lobby.protocols[-1] == back and packet_id == 2, (front, back, packet_id)
            if options := connection_options(front, client.threshold):
                assert data.endswith(options), (front, back)
                data = data[:-len(options)]
            if front >= 776:
                session_id = uuid.UUID(bytes=data[-16:])
                if back >= 776:
                    assert session_id == uuid.UUID(int=2), session_id
                else:
                    assert session_id.version == 4 and session_id != user, session_id
                data = data[:-16]
            assert data == user.bytes + string("Notch") + properties, (front, back)
            assert lobby.forwarded[-1][1:] == expected
            client.socket.close()
    server.shutdown()
    server.server_close()
    lobby.close()
    games.close()
    print("ok: online mode: encryption, the session server, the forwarded profile, refusals")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    binary = str(parser.parse_args().binary.resolve())
    for check in (check_switch, check_fallback, check_hooks, check_initial_routes, check_forwarding, check_online):
        check(binary)
    print("PASS")
