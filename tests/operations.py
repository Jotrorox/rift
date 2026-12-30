#!/usr/bin/env python3
"""Exercise admission, queueing, routing, reload and shutdown through real sockets."""

import argparse
from contextlib import contextmanager, ExitStack, suppress
from http.client import HTTPConnection
from ipaddress import ip_address
import io
import json
import os
from pathlib import Path
import random
import re
import secrets
import signal
import socket
import stat
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from minecraft import Client, ROOT, bound_loopback, login_start, read_varint, status, string, varint
from network_gyr import world
from network_wire import NetworkClient
from prometheus import parse_metrics
from protocol_wire import receive_peer
from proxy import Backend, Player, SECRET, offline


def wait(condition, message, timeout=6):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if result := condition():
            return result
        time.sleep(0.02)
    raise AssertionError(message)


def config(ports, extra="", target="lobby"):
    backends = ", ".join(f"{name} = '127.0.0.1:{port}'" for name, port in ports.items())
    return f"""return {{
        authentication = {{allow_offline_hooks=true}},
        translation = {{detect=false}}, server_list = false,
        listeners = {{ public = "127.0.0.1:0" }}, metrics = "127.0.0.1:0",
        backends = {{ {backends} }}, routes = {{ public = "{target}" }},
        {extra}
    }}"""


@contextmanager
def servers(*names, forwarding=False):
    peers = []
    try:
        for name in names:
            peers.append(Backend(name, forwarding=forwarding))
        yield peers, {server.name: server.port for server in peers}
        for peer in peers:
            assert not peer.errors, (peer.name, peer.errors)
    finally:
        for peer in peers:
            peer.close()


class Rift:
    def __init__(self, binary, folder, source, watch):
        self.path = folder / "rift.lua"
        self.path.write_text(source)
        self.log = folder / "rift.log"
        with self.log.open("wb") as stream:
            self.process = subprocess.Popen(
                [binary, "--config", self.path, *(["--watch"] if watch else [])],
                cwd=folder, stdout=stream, stderr=stream,
                env=os.environ | {"RIFT_FORWARDING_SECRET": SECRET.decode()},
            )
        self.stack = ExitStack()

    def ready(self):
        def port(kind):
            assert self.process.poll() is None, self.text()
            found = re.search(kind + r" on 127\.0\.0\.1:(\d+)", self.text())
            return int(found[1]) if found else None
        self.port = wait(lambda: port("listening"), "no Minecraft listener")
        self.metrics = wait(lambda: port("metrics"), "no metrics listener")

    def text(self):
        return self.log.read_text(errors="replace")

    def request(self, method="GET", path="/metrics"):
        client = HTTPConnection("127.0.0.1", self.metrics, timeout=2)
        try:
            client.request(method, path)
            response = client.getresponse()
            return response.status, response.read().decode()
        finally:
            client.close()

    def values(self):
        code, result = self.request()
        assert code == 200, (code, result)
        return parse_metrics(result)

    def sample(self, key, expected):
        wait(lambda: self.values()["rift_" + key] == expected, f"{key} did not reach {expected}")

    def player(self, name, kick=None, **options):
        p = Player(self.port, name, 774, **options)
        self.stack.callback(p.client.__exit__)
        if kick:
            assert p.kicked and kick in p.kicked, (name, p.kicked)
            p.close()
        else:
            assert p.kicked is None, (name, p.kicked)
        return p

    def change(self, source, valid=True):
        counter = "reloads_total" if valid else "reload_failures_total"
        after = self.values()["rift_" + counter] + 1
        pending = self.path.with_suffix(".pending")
        pending.write_text(source)
        pending.replace(self.path)
        self.sample(counter, after)


@contextmanager
def running(binary, source, watch=False):
    with TemporaryDirectory(prefix="rift-operations-") as directory:
        rift = Rift(binary, Path(directory), source, watch)
        try:
            rift.ready()
            yield rift
            assert rift.process.poll() in (None, 0), rift.text()
        except BaseException:
            print(rift.text(), flush=True)
            raise
        finally:
            rift.stack.close()
            if rift.process.poll() is None:
                rift.process.kill()
            rift.process.wait(timeout=5)


def check_cli(binary):
    with TemporaryDirectory(prefix="rift-cli-") as directory:
        def cli(*args, ok=True):
            cmd = subprocess.run([binary, *args], cwd=directory, text=True, timeout=10,
                                 stderr=subprocess.STDOUT, stdout=subprocess.PIPE)
            assert (cmd.returncode == 0) == ok, (args, cmd.returncode, cmd.stdout)
            return cmd.stdout

        assert "rift init" in cli("--help")
        assert "rift " in cli("--version")
        assert "Copyright" in cli("--license")
        assert "Created" in cli("init")
        path = Path(directory) / "rift.lua"
        if os.name == "posix":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        initial = path.read_bytes()
        cli("init", ok=False)
        assert path.read_bytes() == initial
        assert "configuration valid" in cli("check")
        cli("--invalid", ok=False)
        cli("check", "missing.lua", ok=False)
        listen = "127.0.0.1:25565"
        dest = "127.0.0.1:25566"
        for args in ((listen, listen), ("0.0.0.0:25565", listen), (listen, "localhost:25565"),
                     (listen, "0.0.0.0:25567"), (listen, dest, "--metrics", "0.0.0.0:25565"),
                     (listen, dest, "--translation", "off", "--translation", "auto"),
                     (listen, dest, "--max-connections", "1", "--max-connections", "2"),
                     (listen, dest, "--metrics", "127.0.0.1:0", "--metrics", "127.0.0.1:0"),
                     (listen, dest, "--max-connections", "65536"),
                     (listen, dest, "*..test=" + dest),
                     (listen, dest, "test.=" + dest, "TEST=" + dest)):
            assert "rift: error" in cli(*args, ok=False)
        path.write_text(config({"lobby": 25566, "Lobby": 25567}))
        assert "distinct ignoring case" in cli("check", ok=False)
        path.write_text(config({"lobby": 25566}).replace("127.0.0.1:0", listen))
        assert "overlaps" in cli("check", ok=False)
        path.write_text(config({"lobby": 25566}, "limits={max_connections=65535,max_connections_per_address=65535,"
                               "buffer_size=1048577,connect_timeout_ms=120001}"))
        assert "configuration valid" in cli("check")
        def hostname_routes(n):
            rules = ",".join(f"['s{i}.test']='lobby'" for i in range(n))
            return config({"lobby": 25566}).replace('public = "lobby"', 'public = {' + rules + '}')
        path.write_text(hostname_routes(4096))
        assert "configuration valid" in cli("check")
        path.write_text(hostname_routes(4097))
        assert "too many route hostnames" in cli("check", ok=False)
        for option in ("limits={max_players=0}", "limits={max_connections=65536}",
                       "proxy_protocol={trusted_proxies={'192.0.2.1/24'}}",
                       "proxy_protocol={trusted_proxies={'localhost'}}",
                       "health={unhealthy_threshold=0}", "queue={capacity={unknown=1}}",
                       "status_cache={max_entries=1025}", "fallbacks={lobby={'lobby'}}",
                       "rate_limit={per_ip_burst=0}", "authentication={online_mode=true}"):
            path.write_text(config({"lobby": 25566}, option))
            cli("check", ok=False)
    print("ok: init, file permissions, validation, help and diagnostics")


def check_dns_routes(binary):
    with servers("lobby") as (_, ports), TemporaryDirectory(prefix="rift-dns-") as directory:
        path = Path(directory) / "rift.lua"
        target = f"localhost:{ports['lobby']}"
        source = config(ports | {"offline": 25568}).replace(
            f"127.0.0.1:{ports['lobby']}", target).replace("127.0.0.1:25568", "unused.rift.invalid:25568")
        path.write_text(source)
        subprocess.run([binary, "check"], cwd=directory, check=True, capture_output=True, timeout=10)
        with running(binary, source) as proxy:
            assert proxy.values()["rift_connections_total"] == 0
            assert proxy.player("Local").where() == "lobby"
            assert proxy.player("Second").where() == "lobby"
            values = proxy.values()
            assert values["rift_client_bytes_read_total"] > 0 and values["rift_client_bytes_written_total"] > 0
            if sys.platform.startswith("linux") and Path("/proc/self/status").is_file():
                assert values["rift_process_resident_memory_available"] == 1
                assert values["rift_process_resident_memory_bytes"] > 0

        log = Path(directory) / "direct.log"
        with log.open("wb") as stream, subprocess.Popen(
                [binary, "127.0.0.1:0", "play.example.test=" + target, "--translation", "off"],
                cwd=directory, stdout=stream, stderr=stream) as direct:
            try:
                def listening():
                    text = log.read_text()
                    assert direct.poll() is None, text
                    return re.search(r"listening on 127\.0\.0\.1:(\d+)", text)
                port = int(wait(listening, "direct host-only route did not start")[1])
                with ExitStack() as stack:
                    for host, matches in [("play.example.test", True), ("other.example.test", False)]:
                        p = Player(port, "Direct" if matches else "Other", 774, host)
                        stack.callback(p.close)
                        if matches:
                            assert not p.kicked and p.where() == "lobby"
                        else:
                            assert p.kicked, "an unconfigured hostname reached the first backend"
            finally:
                direct.terminate()
                try:
                    direct.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    direct.kill()
                    raise
    print("ok: DNS on connect, unresolved unused host, host-only direct route and connection counters")


def check_examples(binary):
    with TemporaryDirectory(prefix="rift-samples-") as directory:
        examples = Path(directory) / "examples"
        for folder in ("assets/seed", "servers/lobby", "servers/survival", "state"):
            (examples / folder).mkdir(parents=True)
        # A check may verify its inputs, but must never launch a game.
        (examples / "assets/server.jar").write_bytes(b"fixture")
        env = dict(os.environ, RIFT_ADMIN_TOKEN=secrets.token_hex(32), RIFT_WEB_TOKEN=secrets.token_hex(32),
                   RIFT_FORWARDING_SECRET=secrets.token_hex(32))
        for source in sorted((ROOT / "examples").glob("*.lua")):
            path = examples / source.name
            path.write_bytes(source.read_bytes())
            result = subprocess.run([binary, "check", path], cwd=directory, env=env, timeout=10,
                                    capture_output=True, text=True)
            assert result.returncode == 0 and "configuration valid" in result.stdout, (source.name, result.stderr)
        assert not list((examples / "state").iterdir())
    print("ok: shipped example configurations with temporary operator and forwarding credentials")


def check_watch(binary):
    cache = "status_cache={ttl_ms=60000,max_entries=8},"
    with servers("lobby", "games") as (peers, ports), running(binary, config(ports, cache), True) as r:
        assert r.request("GET", "/missing")[0] == 404
        assert r.request("POST")[0] == 405
        for ping in (0, 9223372036854775807, -9223372036854775808):
            assert status(r.port, ping=ping)["description"] == "lobby"
        assert len(peers[0].handshakes) == 1
        assert status(r.port, protocol=47)["description"] == "lobby"
        assert status(r.port, hostname="other.test")["description"] == "lobby"
        with Client(r.port, 1, advertised_port=1) as client:
            client.send(0)
            assert b"lobby" in client.receive()[1]
        r.sample("status_cache_hits_total", 2)
        r.sample("status_cache_misses_total", 4)
        old = r.player("Here")
        assert old.where() == "lobby"
        r.change(config(ports, cache, "games"))
        assert status(r.port)["description"] == "games"
        assert r.player("There").where() == "games"
        assert old.where() == "lobby"
        revision = r.values()["rift_config_revision"]
        r.change(config(ports, "limits={max_players=-1}", "lobby"), valid=False)
        r.sample("config_revision", revision)
        assert status(r.port)["description"] == "games"
        assert old.where() == "lobby"
        r.change(config(ports, cache + "maintenance=true,"))
        r.player("Closed", b"maintenance")
        attempts = len(peers[0].handshakes)
        assert status(r.port)["description"] == {"text": "The network is under maintenance."}
        assert len(peers[0].handshakes) == attempts
        r.change(config(ports, cache))
        r.sample("maintenance", 0)
        assert r.player("Open").where() == "lobby"
    print("ok: status keys and pongs, reload, rejected edit, live players and maintenance")


def check_listing(binary):
    with servers("lobby") as ((lobby,), ports):
        source = """
            return {
                listeners={public="127.0.0.1:0"}, metrics="127.0.0.1:0",
                backends={lobby="127.0.0.1:%d"}, routes={public={localhost="lobby"}},
                limits={max_players=50}, translation={detect=false}, fallback=true,
                server_list={motd="Welcome",version="Game",protocol=-1,max_players=42,sample={"Story"}},
                on_status=function(p)
                    if p.hostname == "localhost" then
                        assert(p.backend == "lobby" and p.max_players == 42)
                        return {version="Matched"}
                    end
                    if p.hostname == "override.test" then
                        assert(p.backend == nil and p.online == 0 and p.max_players == 50)
                        return {version="Other"}
                    end
                end,
            }
        """ % lobby.port
        with running(binary, source) as r:
            player = r.player("Listing")
            joined = status(r.port)
            assert joined["version"] == {"name": "Matched", "protocol": -1}, joined
            assert joined["players"]["online"] == 1 and joined["players"]["max"] == 42
            attempts = len(lobby.handshakes)
            for host, version in (("elsewhere.test", "Rift"), ("override.test", "Other")):
                reply = status(r.port, 771, host, ping=-123)
                assert reply["description"] == {"text": "No server is configured for this hostname."}, reply
                assert reply["players"] == {"online": 0, "max": 50}, reply
                assert reply["version"] == {"name": version, "protocol": 771}, reply
            assert len(lobby.handshakes) == attempts
            player.echo(b"still online")

        with running(binary, config(ports, "status_cache={ttl_ms=60000},")) as r:
            # The fixture interpolates its name into raw JSON. A malformed
            # backend response must never be published or cached.
            lobby.name = 'broken"json'
            failed = status(r.port)
            assert failed["description"] == {"text": "The server is currently unavailable. Please try again later."}
            assert failed["players"]["online"] == 0
            lobby.name = "lobby"
            assert status(r.port)["description"] == "lobby"
            player = r.player("Held")
            lobby.stop_accepting()
            failed = status(r.port, 764, ping=77)
            assert failed["players"]["online"] == 0 and failed["version"]["protocol"] == 764
            player.echo(b"still connected")

    # A connection whose status read times out must also complete ping/pong.
    with socket.create_server(("127.0.0.1", 0)) as silent:
        settings = 'limits={connect_timeout_ms=100},text={messages={["status.unavailable"]="Please retry"}},'
        with running(binary, config({"lobby": silent.getsockname()[1]}, settings)) as r:
            assert "Please retry" in json.dumps(status(r.port)["description"])
    print("ok: unmatched server list, overrides, backend outages, malformed status and timeout pongs")


def check_health(binary):
    hp = """health={interval_ms=100,timeout_ms=100,unhealthy_threshold=2,healthy_threshold=2},
            fallbacks={lobby={'other'}}, """
    with servers("other") as (_, ports), bound_loopback() as reserved:
        ports["lobby"] = reserved.getsockname()[1]
        with running(binary, config(ports, hp), True) as r:
            reserved.close()
            key = 'backend_healthy{backend="lobby"}'
            r.sample(key, 0)
            assert status(r.port)["description"] == "other"
            unexpected = r.player("Fallback")
            assert unexpected.where() == "other"
            lobby = Backend("lobby", port=ports["lobby"])
            try:
                r.sample(key, 1)
                assert status(r.port)["description"] == "lobby"
                resident = r.player("Restored")
                assert resident.where() == "lobby"
                r.change(config(ports, hp + 'draining={"lobby"},'))
                r.sample('backend_draining{backend="lobby"}', 1)
                assert r.player("New").where() == "other"
                assert resident.where() == "lobby"
                assert status(r.port)["description"] == "other"
            finally:
                lobby.close()
    print("ok: probes, ordered status and login fallback, recovery, draining")


def message(player, command, expected):
    player.command(command)
    packet = player.message()
    assert expected in packet, (command, expected, packet)


def check_queue(binary):
    rules = f"""
        queue={{ capacity={{games=1}}, timeout_ms=10000, max_waiting=3 }},
        permissions={{ users={{
            ["{offline('VIP')}"]={{meta={{queue_priority=8}}}},
            ["{offline('Skipper')}"]={{permissions={{["rift.queue.bypass.games"]=true}}}},
        }} }},
    """
    with servers("lobby", "games") as (_, ports), running(binary, config(ports, rules)) as r:
        holding = r.player("Holding")
        holding.command("server games")
        holding.moved()
        assert holding.where() == "games"
        first, second = r.player("First"), r.player("Second")
        vip, skip = r.player("VIP"), r.player("Skipper")
        message(first, "server games", b"full")
        assert first.where() == "lobby"
        message(first, "queue games", b"position 1")
        message(second, "queue games", b"position 2")
        message(vip, "queue games", b"position 1")
        message(first, "queue", b"position 2")
        message(second, "queue", b"position 3")
        message(skip, "queue games", b"Use /queue")
        message(second, "queue leave", b"left")
        message(second, "queue games", b"position 3")
        r.sample("players_queued", 3)
        skip.command("server games")
        skip.moved()
        assert skip.where() == "games"
        r.sample('backend_players{backend="games"}', 2)
        skip.close()
        holding.close()
        vip.moved()
        assert vip.where() == "games"
        r.sample("players_queued", 2)
        message(first, "queue", b"position 1")
        second.close()
        r.sample("players_queued", 1)
        vip.close()
        first.moved()
        assert first.where() == "games"
        r.sample("players_queued", 0)
        r.sample("capacity_rejections_total", 1)
        first.close()
        r.sample("players_reserved", 0)
    with servers("lobby", "games") as (_, ports), running(
        binary, config(ports, "queue={capacity={games=1},timeout_ms=300},")
    ) as r:
        owner = r.player("Owner")
        owner.command("server games")
        owner.moved()
        later = r.player("Later")
        message(later, "queue games", b"position 1")
        assert b"expired" in later.message()
        r.sample("players_queued", 0)
        r.sample("queue_expirations_total", 1)
        assert later.where() == "lobby"
    print("ok: capacity, priority, FIFO, cancellation, bypass, ticket expiry and disconnect")


def closed(sock):
    sock.settimeout(3)
    try:
        assert sock.recv(1) == b"", "unexpected response on a refused connection"
    except (ConnectionResetError, BrokenPipeError):
        pass


def check_timing(binary):
    with servers("lobby") as (_, ports), socket.create_server(("127.0.0.1", 0)) as stalled:
        # TCP opens normally. The test listener deliberately never sends Login Success.
        ports["slow"] = stalled.getsockname()[1]
        deadline = "limits={connect_timeout_ms=180},"
        timeout = 'rift_backend_timeouts_total{phase="login"}'
        duration = "rift_login_duration_seconds"
        with running(binary, config(ports, deadline, "slow")) as r:
            r.player("Stalled", b"did not finish login")
            r.sample("login_failures_total", 1)
            samples = r.values()
            assert samples[timeout] == 1
            assert all(samples[f'rift_backend_timeouts_total{{phase="{phase}"}}'] == 0
                       for phase in ("connect", "configuration", "join"))
            assert samples[duration + "_count"] == samples[duration + "_sum"] == 0
        with running(binary, config(ports, deadline + "fallbacks={slow={'lobby'}},", "slow")) as r:
            assert r.player("Recovered").where() == "lobby"
            samples = r.values()
            assert samples[timeout] == samples[duration + "_count"] == 1
            assert samples["rift_login_failures_total"] == 0
            assert samples[duration + "_sum"] >= 0.15
            assert samples[duration + '_bucket{le="0.1"}'] == 0
            assert samples[duration + '_bucket{le="+Inf"}'] == 1
            buckets = [v for k, v in samples.items() if k.startswith(duration + "_bucket")]
            assert len(buckets) == 16 and buckets == sorted(buckets)
    print("ok: stalled backend, successful fallback and admission latency")


@contextmanager
def signed_in(listener, player):
    with receive_peer(listener.accept()[0]) as peer:
        assert peer.receive()[0] == 0 and peer.receive()[0] == 0
        peer.send(2, offline(player.name).bytes + string(player.name) + b"\0")
        yield peer


def check_world_deadlines(binary):
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(4)
        port = server.getsockname()[1]
        deadline = "limits={connect_timeout_ms=250}"
        # A modern player acks Login Success before the old server has
        # delivered a registry. A timeout is still an unsuccessful login.
        source = config({"lobby": port}, deadline).replace(
            f"'127.0.0.1:{port}'", f"{{address='127.0.0.1:{port}',version=763}}")
        with running(binary, source) as r, NetworkClient(r.port, protocol=774, bootstrap=False) as front:
            with signed_in(server, front):
                assert front.next_packet()[0] == "packet" and front.phase == "configuration"
                front.send(3)
                assert b"could not prepare" in front.until("disconnect")
            r.sample("connections_active", 0)
            samples = r.values()
            assert samples['rift_backend_timeouts_total{phase="configuration"}'] == 1
            assert samples["rift_logins_total"] == samples["rift_login_failures_total"] == 1
            assert samples["rift_login_duration_seconds_count"] == 0
            assert samples["rift_players_reserved"] == 0

        # During a transfer, the same missing Join must leave the current
        # backend usable without recording a second admission.
        source = config({"lobby": port, "slow": port}, deadline)
        with running(binary, source) as r, NetworkClient(r.port, protocol=763, bootstrap=False, chat=False) as front:
            with signed_in(server, front) as lobby:
                lobby.send(front.packets["join"], world(763, 11)[0])
                front.next_packet()
                front.next_packet()
                assert front.joins == [11]
                front.command("server slow")
                with signed_in(server, front):
                    assert b"could not prepare" in front.until("message")
                lobby.send(0x7F, b"still here")
                assert front.receive() == (0x7F, b"still here")
                samples = r.values()
                assert samples['rift_backend_timeouts_total{phase="join"}'] == 1
                assert samples["rift_login_failures_total"] == samples["rift_switches_total"] == 0
                assert samples["rift_login_duration_seconds_count"] == samples["rift_players_active"] == 1
    print("ok: world setup deadlines during initial admission and transfer")


def check_topology(binary):
    with servers("lobby", "last") as (_, ports):
        def topology(count, listeners=256):
            bindings = ",".join(f"p{i}='127.0.0.1:0'" for i in range(listeners))
            routes = ",".join(f"p{i}='lobby'" for i in range(listeners))
            slots = {"lobby": ports["lobby"]}
            slots.update({f"spare{i}": ports["lobby"] for i in range(min(count, 1023) - 1)})
            if count >= 1024:
                slots["last"] = ports["last"]
            if count > 1024:
                slots["overflow"] = ports["last"]
            backends = ",".join(f"{key}='127.0.0.1:{port}'" for key, port in slots.items())
            return (f"return {{server_list=false, translation={{detect=false}},listeners={{{bindings}}},routes={{{routes}}},"
                    f"backends={{{backends}}},metrics='127.0.0.1:0'}}")

        with running(binary, topology(1023), watch=True) as r:
            wait(lambda: r.text().count("listening on 127.0.0.1:") == 256,
                 "did not bind all 256 listeners")
            bound = re.findall(r"listening on 127\.0\.0\.1:(\d+)", r.text())
            assert len(set(bound)) == 256, bound
            for port in bound:
                assert status(int(port))["description"] == "lobby"
            r.port = int(bound[-1])
            player = r.player("HighSlot")
            assert player.where() == "lobby"
            # Reload preserves existing indices, forcing the appended destination
            # into slot 1024 independently of Lua table iteration order.
            r.change(topology(1024))
            # The live deployment record must encode all listeners plus
            # metrics. This crosses the original one-byte binding count.
            checked = subprocess.run([binary, "check", "--strict", r.path], cwd=r.path.parent,
                                     timeout=20, capture_output=True)
            assert checked.returncode == 0, (checked.stdout, checked.stderr)
            player.command("server last")
            player.moved()
            assert player.where() == "last"
            r.change(topology(1025), valid=False)
            r.change(topology(1024, 257), valid=False)
            assert player.where() == "last"
            player.command("server lobby")
            player.moved()
            assert player.where() == "lobby"
    print("ok: 256 bound listeners, 1024 backend slots, high-slot transfers and rejected overflow")


def check_limits(binary):
    with servers("lobby") as (_, ports):
        for limit in ("max_connections", "max_connections_per_address"):
            with running(binary, config(ports, "limits={" + limit + "=1}")) as r:
                p = r.player("Limited")
                with socket.create_connection(("127.0.0.1", r.port)) as sock:
                    closed(sock)
                r.sample("connections_rejected_total", 1)
                p.echo(b"still open")
                p.close()
                r.sample("connections_active", 0)
                assert status(r.port)["description"] == "lobby"
        with running(binary, config(ports, "limits={max_players=2}")) as r:
            first = r.player("Double")
            r.player("double", b"already connected")
            r.player("Other")
            r.player("Overflow", b"full")
            first.close()
            r.sample("players_reserved", 1)
            assert r.player("Double").where() == "lobby"
            r.sample("login_failures_total", 2)
        with running(binary, config(ports, "rate_limit={per_ip_per_second=1,per_ip_burst=1}")) as r:
            assert status(r.port)["description"] == "lobby"
            with socket.create_connection(("127.0.0.1", r.port)) as sock:
                closed(sock)
            r.sample("rate_limited_total", 1)
            time.sleep(1.05)
            assert status(r.port)["description"] == "lobby"
        with running(binary, config(ports, "login_rate_limit={global_per_second=1,global_burst=1}")) as r:
            assert r.player("Allowed").where() == "lobby"
            r.player("Fast", b"Too many login")
            assert status(r.port)["description"] == "lobby"
            r.sample("rate_limited_total", 1)
        with running(binary, config(ports, "limits={handshake_timeout_ms=150,idle_timeout_ms=300}")) as r:
            with socket.create_connection(("127.0.0.1", r.port)) as sock:
                closed(sock)
            idle = r.player("Waiting")
            packet, body = idle.client.receive()
            assert packet == idle.ids["disconnect"] and b"timed out" in body
            r.sample("players_reserved", 0)
    print("ok: caps, duplicate identity, token refill, independent login limit, idle deadlines")


def header(address, v2):
    ip = ip_address(address)
    dest = ip_address("192.0.2.1" if ip.version == 4 else "2001:db8::1")
    if not v2:
        return f"PROXY TCP{ip.version} {ip} {dest} 51000 25565\r\n".encode()
    data = ip.packed + dest.packed + struct.pack(">HH", 51000, 25565) + b"\x04\x00\x04data"
    return b"\r\n\r\n\0\r\nQUIT\n\x21" + (b"\x11" if ip.version == 4 else b"\x21") + struct.pack(">H", len(data)) + data


def check_forwarding(binary):
    trusted = """proxy_protocol={trusted_proxies={'127.0.0.1/32'},listeners={'public'}},
                 limits={max_connections_per_address=1}, forwarding={mode='velocity'},"""
    with servers("lobby", forwarding=True) as (peers, ports), running(binary, config(ports, trusted)) as r:
        for i, address in enumerate(("192.0.2.15", "2001:db8:1::1", "198.51.100.9", "2001:db8:2::9")):
            p = r.player("Test" + str(i), preamble=header(address, i >= 2))
            assert p.where() == "lobby"
            data = io.BytesIO(peers[0].forwarded[-1])
            assert read_varint(data) == 4
            assert ip_address(data.read(read_varint(data)).decode()) == ip_address(address)
        with socket.create_connection(("127.0.0.1", r.port)) as sock:
            sock.sendall(header("2001:db8:2::10", False))
            closed(sock)
        with socket.create_connection(("127.0.0.1", r.port)) as sock:
            sock.sendall(b"PROXY TCP4 999.0.0.1 192.0.2.1 1234 25565\r\n")
            closed(sock)
        r.sample("connections_rejected_total", 2)
        r.sample("players_active", 4)
    with servers("lobby") as (peers, ports), running(
        binary, config(ports, trusted.replace("127.0.0.1/32", "192.0.2.0/24"))
    ) as r:
        with socket.create_connection(("127.0.0.1", r.port)) as sock:
            with suppress(BrokenPipeError, ConnectionResetError):
                sock.sendall(header("198.51.100.2", False))
            closed(sock)
        r.sample("connections_rejected_total", 1)
        assert not peers[0].handshakes
    for mode in ("bungeecord", "bungeeguard"):
        with servers("lobby") as (peers, ports), running(binary, config(ports, f"forwarding={{mode='{mode}'}}")) as r:
            p = r.player("Legacy", hostname="play.example\0FML\0")
            assert p.where() == "lobby"
            host, ip, identity, raw = peers[0].handshakes[-1].split(b"\0")
            assert (host, ip, identity) == (b"play.example", b"127.0.0.1", offline("Legacy").hex.encode())
            properties = {item["name"]: item["value"] for item in json.loads(raw)}
            assert properties["forgeClient"] == "true" and properties["extraData"] == "\x01FML\x01"
            if mode == "bungeeguard":
                assert properties["bungeeguard-token"] == SECRET.decode()
            else:
                assert "bungeeguard-token" not in properties
    print("ok: trusted PROXY v1/v2, IPv6 network limits, Velocity and legacy forwarding")


def check_packets(binary):
    with servers("lobby") as (peers, ports), running(binary, config(ports)) as r:
        # A declared handshake length outside the protocol's bound must
        # close immediately, even when the sender never submits a body.
        with socket.create_connection(("127.0.0.1", r.port)) as sock:
            sock.sendall(varint(281))
            closed(sock)
        with Client(r.port, 2) as oversized:
            oversized.socket.sendall(varint(2113))
            closed(oversized.socket)
        for data in (b"\x00", b"\x80" * 5 + b"\0", varint(2097152), b"\x04\0\0\x01\xff"):
            with socket.create_connection(("127.0.0.1", r.port)) as sock:
                sock.sendall(data)
                sock.shutdown(socket.SHUT_WR)
                closed(sock)
        for body in (b"", b"\x00" + bytes(16), login_start("Bad Name", offline("Wrong"), 774),
                     login_start("Truncated", offline("Other"), 774)[:-1],
                     login_start("Extra", offline("Other"), 774) + b"\0"):
            with Client(r.port, 2) as client:
                client.send(0, body)
                packet, response = client.receive()
                assert packet == 0 and b"Invalid" in response
        assert not peers[0].handshakes
        assert r.player("StillUp").where() == "lobby"
    print("ok: invalid frames and profiles rejected before contacting a backend")


def check_buffers(binary):
    with servers("lobby") as ((lobby,), ports):
        for threshold in (64, -1):
            lobby.threshold = threshold
            with running(binary, config(ports)) as r:
                player = r.player("Large")
                player.echo(b"small start")
                key = "rift_packet_buffer_bytes_released_total"
                assert r.values()[key] == 0
                data = random.Random(12).randbytes(1300000)
                for _ in range(2):
                    before = r.values()[key]
                    player.echo(data)
                    wait(lambda: r.values()[key] > before + 4 * len(data), "oversized buffers retained")
                    player.echo(b"small continuation")
                if threshold > 0:
                    before = r.values()[key]
                    player.echo(bytes(6 * 1024 * 1024))
                    wait(lambda: r.values()[key] >= before + 6 * 1024 * 1024, "inflated body retained")
                    player.echo(b"still responsive")
    print("ok: recycled large frame buffers on open compressed and uncompressed connections")


def check_drain(binary):
    if os.name != "posix":
        return
    with servers("lobby") as (_, ports):
        for mode, ms in (("normal", 10000), ("timeout", 300), ("force", 10000)):
            with running(binary, config(ports, f"shutdown_timeout_ms={ms}")) as r:
                p = r.player("Draining")
                assert p.where() == "lobby"
                started = time.monotonic()
                r.process.send_signal(signal.SIGTERM)
                wait(lambda: "draining 1 connection" in r.text(), "no drain")
                if mode == "normal":
                    p.echo(b"until I leave")
                    with suppress(ConnectionRefusedError, ConnectionResetError):
                        with socket.create_connection(("127.0.0.1", r.port), timeout=1) as sock:
                            closed(sock)
                    p.close()
                elif mode == "force":
                    r.process.send_signal(signal.SIGINT)
                assert r.process.wait(timeout=4) == 0, r.text()
                if mode == "timeout":
                    assert time.monotonic() - started >= 0.25
    print("ok: graceful drain, deadline and second signal")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    exe = parser.parse_args().binary.resolve(strict=True)
    for check in (check_cli, check_dns_routes, check_examples, check_watch, check_listing, check_health, check_queue, check_timing,
                  check_world_deadlines, check_limits, check_topology,
                  check_forwarding, check_packets, check_buffers, check_drain):
        check(exe)
