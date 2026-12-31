#!/usr/bin/env python3
"""Exercise managed servers with real processes, proxy logins and the operator API.

    python3 tests/managed_gyr.py --binary ./rift

Only Python's standard library and local loopback sockets are used. The child
mode is the server fixture, launched by Rift from private temporary folders.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, ExitStack, suppress
import http.client
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time

from minecraft import Client, login_start, string
from proxy import Backend, Player, offline


def child(mode, delay, literal):
    assert literal == "two words ; $PATH"
    assert "RIFT_ADMIN_TOKEN" not in os.environ
    assert "RIFT_FORWARDING_SECRET" not in os.environ
    assert "TEST_RIFT_PRIVATE_VARIABLE" not in os.environ
    name = os.environ["RIFT_SERVER_NAME"]
    port = int(os.environ["RIFT_SERVER_PORT"])
    group = os.environ["RIFT_SERVER_GROUP"]
    assert os.environ["INSTANCE"] == f"{group}:{name}:{port}"
    if mode == "inherit-owner":
        assert os.environ["LOBBY_REGION"] == Path.cwd().parent.name
    if mode in ("inherit", "inherit-none"):
        assert "OPERATOR_KEY" not in os.environ and "JAVA_HOME" not in os.environ
        assert "UNKNOWN_TEST_PATH" not in os.environ
        if mode == "inherit":
            assert os.environ["LOBBY_REGION"] == "east"
            assert os.environ["EMPTY_TEST_VARIABLE"] == ""
        else:
            assert "LOBBY_REGION" not in os.environ
    with Path("starts").open("a") as log:
        print(os.getpid(), file=log)
    print("boot", name, port, flush=True)
    time.sleep(delay)
    if mode == "fail":
        return 7
    if mode == "fail-" + name:
        return 9
    if mode == "timeout":
        time.sleep(20)
        return 8
    if mode == "gate":
        await_condition(Path("open").exists, timeout=10)
    status_json = None
    if mode == "mixed":
        protocol = 773 if name == "games" else 774
        status_json = json.dumps({"description": name, "version": {"protocol": protocol}})
    server = Backend(name, threshold=32, port=port, status_json=status_json)
    if mode == "failover":
        def during_login(peer, player):
            # Drop after Set Compression, before Login Success. An explicit
            # rejection at the same point must remain final.
            if name == "games" and player == "Banned":
                peer.send(0, string('{"text":"Banned here"}'))
                raise EOFError
            if player == "Unavailable" or (name, player) in (("games", "Retry"), ("games-2", "Direct")):
                raise EOFError

        server.login_queries = during_login
    if mode == "closed":
        os.close(0)
        time.sleep(20)
        return 8
    for line in sys.stdin:
        text = line.rstrip()
        print("received " + text, flush=True)
        if text in ("save-off", "save-all flush", "save-on"):
            with Path("save-commands").open("a") as commands:
                print(text, file=commands)
            if text == "save-all flush":
                if Path("ignore-flush").exists():
                    print("[12:34:56 INFO]: <Player> Saved the game", flush=True)
                    print("[12:34:56 INFO]: [Server] System chat: Saved the game", flush=True)
                    print("[12:34:56 INFO]: [Player INFO]: Saved the game", flush=True)
                    print("received say Saved the world", flush=True)
                elif Path("pumpkin-flush").exists():
                    print("Saved the wor", end="", flush=True)
                    time.sleep(.08)
                    print("ld", flush=True)
                    # The real game prints its confirmation before the
                    # chunk scheduler creates and then updates the region.
                    time.sleep(.15)
                    region = Path("r.0.-1.mca")
                    region.write_bytes(b"partial")
                    time.sleep(.35)
                    region.write_bytes(b"diamond")
                else:
                    print("[12:34:56 INFO]: System chat: \x1b[32mSaved the game\x1b[0m", flush=True)
        if text == "stop" and mode != "stubborn":
            Path("stopped").write_text(str(os.getpid()))
            break
        if text == "crash":
            return 9
        if text == "finish":
            break
    server.close()
    assert not server.errors, server.errors
    return 0


def command(mode="normal", delay=0):
    args = [sys.executable, str(Path(__file__).resolve()), "--child", mode, "--delay",
            str(delay), "--literal", "two words ; $PATH"]
    return ("command={" + ",".join(json.dumps(arg) for arg in args) +
            "}, env={INSTANCE='{group}:{name}:{port}'}, stop_timeout_ms=400")


def await_condition(check, timeout=7):
    deadline = time.monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"condition timed out after {timeout} seconds")
        time.sleep(0.025)


def free_range(n):
    for _ in range(100):
        with ExitStack() as stack:
            # Keep the range outside the outgoing ephemeral port range.
            # A new admin connection must not occupy a sleeping game's port.
            port = 12000 + secrets.randbelow(18000)
            try:
                for i in range(n):
                    stack.enter_context(socket.create_server(("127.0.0.1", port + i)))
                return port
            except OSError:
                continue
    raise AssertionError("no free local port range")


class Proxy:
    def __init__(self, binary, root, port, servers, route, extra):
        self.binary, self.root = binary, root
        self.front, self.admin = port, port + 1
        self.env = os.environ | {
            "RIFT_ADMIN_TOKEN": secrets.token_hex(24),
            "RIFT_FORWARDING_SECRET": "this value must not be inherited",
            "TEST_RIFT_PRIVATE_VARIABLE": "this must not be inherited either",
        }
        self.path = root / "rift.lua"
        self.log = root / "proxy.log"
        self.source = f"""
return {{
  listeners={{public='127.0.0.1:{self.front}'}},
  backends={{{servers}}},
  routes={{public='{route}'}},
  admin={{listen='127.0.0.1:{self.admin}'}},
  shutdown_timeout_ms=1000,
  {extra}
}}
"""
        self.path.write_text(self.source)

    def check(self, valid=True, *, timeout=10):
        result = subprocess.run([self.binary, "check", str(self.path)], cwd=self.root, env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        assert (result.returncode == 0) == valid, result.stdout

    def request(self, line=None, success=True, endpoint="/api/servers"):
        with closing(http.client.HTTPConnection("127.0.0.1", self.admin, timeout=3)) as http_conn:
            method, url = ("GET", endpoint) if line is None else ("POST", "/api/command")
            headers = {"Authorization": "Bearer " + self.env["RIFT_ADMIN_TOKEN"]}
            http_conn.request(method, url, body=line, headers=headers)
            response = http_conn.getresponse()
            result = json.loads(response.read())
            assert (response.status == 200) == success, (line, response.status, result)
            return result

    def state(self, name):
        return next((s for s in self.request()["servers"] if s["name"] == name), {})

    def wait(self, name, state, timeout=7):
        def match():
            current = self.state(name)
            if current.get("state") == state:
                return current
        return await_condition(match, timeout)

    def player(self, name):
        player = Player(self.front, name, 774)
        assert player.kicked is None, player.kicked
        return player

    @contextmanager
    def running(self, *, crash=False, startup_timeout=7):
        with self.log.open("ab") as log:
            proc = subprocess.Popen([self.binary, "--config", str(self.path)], cwd=self.root,
                                    env=self.env, stdout=log, stderr=subprocess.STDOUT)

            def started():
                assert proc.poll() is None, self.log.read_text()
                try:
                    # The admin and game sockets bind before startup finishes.
                    # An empty service group can keep admission closed afterward.
                    if self.request(endpoint="/api/status")["admission"] == "startup":
                        return False
                    with socket.create_connection(("127.0.0.1", self.front), timeout=1):
                        return True
                except (OSError, http.client.HTTPException):
                    return False

            try:
                await_condition(started, timeout=startup_timeout)
                yield proc
                assert proc.poll() is None, self.log.read_text()
                if crash:
                    proc.kill()
                    assert proc.wait(timeout=5) != 0
                else:
                    self.request("shutdown")
                    assert proc.wait(timeout=8) == 0, self.log.read_text()
            except BaseException:
                print(self.log.read_text(errors="replace"), file=sys.stderr)
                for path in self.root.rglob("rift-server.log"):
                    print(path, path.read_bytes()[-2000:], file=sys.stderr)
                raise
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    with suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=5)
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=2)


def check_inheritance(binary, root):
    base = free_range(5)
    (root / "named").mkdir()
    (root / "none").mkdir()
    inherited = "{'PATH','SystemRoot','LOBBY_REGION','INSTANCE','EMPTY_TEST_VARIABLE','UNKNOWN_TEST_PATH'}"
    keep = "keep_running=true,keep_timeout_ms=3000," if os.name == "posix" else ""
    opts = f"""managed_servers={{
        named={{directory='named',inherit_env={inherited},{keep}{command('inherit')}}},
        none={{directory='none',inherit_env={{}},{command('inherit-none')}}}
    }}, service_groups={{group={{
        port_range={{{base + 4},{base + 4}}},inherit_env={inherited},{command('inherit')}
    }}}}"""
    servers = f"named='127.0.0.1:{base + 2}',none='127.0.0.1:{base + 3}'"
    proxy = Proxy(binary, root, base, servers, "named", opts)
    proxy.env.pop("UNKNOWN_TEST_PATH", None)
    proxy.env.update(LOBBY_REGION="east", JAVA_HOME="unlisted", INSTANCE="overridden",
                     EMPTY_TEST_VARIABLE="", OPERATOR_KEY=proxy.env["RIFT_ADMIN_TOKEN"])
    source = proxy.source.replace("admin={listen=", "admin={token_env='OPERATOR_KEY',listen=")
    boundary = ["A" * 256, *(f"NAME_{i}" for i in range(127))]
    proxy.path.write_text(source.replace(inherited, "{" + ",".join(map(repr, boundary)) + "}", 1))
    proxy.check()
    for wrong in ("'PATH'", "{''}", "{2}", "{'2X'}", "{'X=Y'}", "{'X-Y'}", "{'PATH','PATH'}",
                  "{'" + "A" * 257 + "'}", "{" + ",".join(map(repr, boundary + ["EXTRA"])) + "}",
                  "{[2]='PATH'}", "{name='PATH'}", "{'OPERATOR_KEY'}", "{'operator_key'}",
                  "{'RIFT_ADMIN_TOKEN'}", "{'RIFT_FORWARDING_SECRET'}"):
        proxy.path.write_text(source.replace(inherited, wrong, 1))
        proxy.check(False)
    proxy.path.write_text(source)
    proxy.check()
    with proxy.running():
        for name in ("named", "none", "group"):
            proxy.request("start " + name)
            proxy.wait(name, "running")
        # A reorder preserves the keeper binding. A credential remains
        # protected even after the operator switches to a new name.
        changed = proxy.source.replace("'PATH','SystemRoot'", "'SystemRoot','PATH'")
        proxy.path.write_text(changed)
        proxy.request("reload")
        for name in ("group", "named", "none"):
            proxy.request("stop " + name)
            proxy.wait(name, "stopped")
        named, group = changed.split("service_groups=")
        proxy.path.write_text(named + "service_groups=" + group.replace("'LOBBY_REGION'", "'OPERATOR_KEY'"))
        proxy.request("reload", success=False)
        assert "inherit_env includes a Rift credential" in proxy.log.read_text()
    print("ok: named, kept and group environment lists, empty values, explicit overrides and credential protection")


def check_console(binary, root):
    base = free_range(3)
    live = root / "lobby"
    live.mkdir()
    log = live / "rift-server.log"
    proxy = Proxy(binary, root, base, f"lobby='127.0.0.1:{base + 2}'", "lobby",
                  f"managed_servers={{lobby={{directory='lobby', {command()}}}}}")
    path = "/api/servers/lobby/"

    def post(data, status=200):
        with closing(http.client.HTTPConnection("127.0.0.1", proxy.admin, timeout=4)) as conn:
            headers = {"Authorization": "Bearer " + proxy.env["RIFT_ADMIN_TOKEN"],
                       "Content-Type": "application/json"}
            conn.request("POST", path + "console", json.dumps(data).encode(), headers)
            response = conn.getresponse()
            payload = json.loads(response.read())
            assert response.status == status, (response.status, payload)

    def cli(*args):
        result = subprocess.run([binary, "admin", "--address", f"127.0.0.1:{proxy.admin}", *args],
                                env=proxy.env, capture_output=True, timeout=8)
        assert result.returncode == 0, (args, result.stderr)
        return json.loads(result.stdout)

    with proxy.running():
        assert proxy.request(endpoint=path + "logs") == dict(text="", cursor=0, truncated=False, has_more=False)
        assert proxy.request("logs lobby 7") == dict(ok=True, message="", cursor=0, truncated=True, has_more=False)
        for value in ("", "-1", "1.5", "1&cursor=1", "18446744073709551616"):
            proxy.request(endpoint=path + "logs?cursor=" + value, success=False)
            if value:
                proxy.request("logs lobby " + value, success=False)
        proxy.request("logs lobby 1 2", success=False)
        proxy.request(endpoint=path + "logs?offset=0", success=False)
        proxy.request(endpoint=path + "console", success=False)
        # A cursor is a byte offset, including malformed UTF-8 bytes.
        original = b"head\n" + b"x" * 131072 + b"\nend\xff\n"
        log.write_bytes(original)
        assert proxy.request("logs lobby")["message"] == original[-65536:].decode(errors="replace")
        for offset in range(0, len(original), 65536):
            page = cli("logs", "lobby", str(offset))
            stop = min(offset + 65536, len(original))
            assert page == dict(ok=True, message=original[offset:stop].decode(errors="replace"),
                                cursor=stop, truncated=False, has_more=stop < len(original))
        assert proxy.request(endpoint=path + f"logs?cursor={stop}") == dict(
            text="", cursor=stop, truncated=False, has_more=False)
        log.write_bytes(b"fresh\n")
        assert proxy.request(endpoint=path + f"logs?cursor={stop}") == dict(
            text="fresh\n", cursor=6, truncated=True, has_more=False)
        log.unlink()
        if os.name != "nt":
            log.symlink_to(proxy.path)
            proxy.request(endpoint=path + "logs", success=False)
            log.unlink()
        proxy.request("start lobby")
        proxy.wait("lobby", "running")
        for bad in (None, {}, {"command": 1}, {"command": "list", "extra": 1}):
            post(bad, 400)
        for bad in ("", " ", "\u3000\xa0", "op\nstop", "op\rstop", "op\x00stop", "op\x9fstop", "x" * 4097):
            post({"command": bad}, 400)
        line = "say " + "é" * 2046
        assert len(line.encode()) == 4096
        post({"command": line})
        await_condition(lambda: "received " + line in proxy.request("logs lobby")["message"])
        post({"command": line + "!"}, 400)
        cli("console", "lobby", "say " + "a" * 4092)
        await_condition(lambda: "received say " + "a" * 4092 in proxy.request(endpoint=path + "logs")["text"])
        assert line not in json.dumps(proxy.request("audit"), ensure_ascii=False)
    print("ok: 4096-byte console commands, 64 KiB log pages, truncation and CLI/API byte cursors")


def check_named(binary, root):
    base = free_range(3)
    sleepy = root / "sleepy"
    sleepy.mkdir()
    with closing(Backend("lobby")) as lobby:
        opts = f"""managed_servers={{sleepy={{
          directory='sleepy', {command(delay=0.25)}, idle_timeout_ms=420, restart_retries=0
        }}}}"""
        proxy = Proxy(binary, root, base,
                      f"sleepy='127.0.0.1:{base + 2}', lobby='127.0.0.1:{lobby.port}'", "sleepy", opts)
        proxy.check()
        assert not list(sleepy.iterdir())
        for wrong in ("idle_timeout_ms=-1", "unknown_option=false", "start_timeout_ms='fast'"):
            proxy.path.write_text(proxy.source.replace("idle_timeout_ms=420", wrong))
            proxy.check(False)
        proxy.path.write_text(proxy.source)
        with proxy.running():
            assert proxy.state("sleepy")["state"] == "stopped"
            assert not list(sleepy.iterdir())
            with ExitStack() as clients, ThreadPoolExecutor(max_workers=2) as pool:
                tasks = [pool.submit(proxy.player, name) for name in ("Ada", "Bert")]
                proxy.wait("sleepy", "starting")
                proxy.request("stop sleepy", success=False)
                first, second = [clients.enter_context(closing(task.result(timeout=7))) for task in tasks]
                assert first.where() == second.where() == "sleepy"
                assert len((sleepy / "starts").read_text().splitlines()) == 1
                state = proxy.state("sleepy")
                assert state["players"] == state["reservations"] == 2, state
                assert "INSTANCE" not in json.dumps(state)
                proxy.request("console sleepy say hello there")
                await_condition(lambda: "received say hello there" in proxy.request("logs sleepy")["message"])
                proxy.request("stop sleepy", success=False)
                proxy.request("reload")
                proxy.path.write_text(proxy.source.replace("idle_timeout_ms=420", "idle_timeout_ms=1"))
                proxy.request("reload", success=False)
                proxy.path.write_text(proxy.source)
                assert proxy.state("sleepy")["pid"] == state["pid"]
                assert first.where() == "sleepy"
                first.command("server lobby")
                first.moved()
                assert first.where() == "lobby"
                await_condition(lambda: proxy.state("sleepy")["players"] == 1)
            proxy.wait("sleepy", "stopped")
            assert (sleepy / "stopped").read_text() == str(state["pid"])
            proxy.request("stop sleepy")
            assert not proxy.state("sleepy")["automatic_enabled"]
            with closing(Player(base, "Cold", 774)) as blocked:
                assert blocked.kicked is not None
            proxy.request("start sleepy")
            new = proxy.wait("sleepy", "running")
            assert new["pid"] != state["pid"]
            proxy.request("restart sleepy")
            await_condition(lambda: proxy.state("sleepy")["pid"] != new["pid"])
            final = proxy.wait("sleepy", "running")
        assert (sleepy / "stopped").read_text() == str(final["pid"])
    print("ok: concurrent wake, occupied stop, transfer, idle, reload, console and shutdown")


def check_abandoned_login(binary, root):
    base = free_range(3)
    work = root / "cold"
    work.mkdir()
    opts = f"""managed_servers={{cold={{
        directory='cold', {command('gate')}, start_timeout_ms=12000
    }}}}, queue={{capacity={{cold=1}}}}, limits={{max_players=1}}"""
    proxy = Proxy(binary, root, base, f"cold='127.0.0.1:{base + 2}'", "cold", opts)
    with proxy.running():
        # The backend cannot become ready until this test opens its gate.
        with Client(base, 2, 774) as abandoned:
            abandoned.send(0, login_start("Return", offline("Return"), 774))
            await_condition(lambda: proxy.state("cold")["reservations"] == 1)
            assert proxy.wait("cold", "starting")["players"] == 0
        await_condition(lambda: proxy.state("cold")["reservations"] == 0, timeout=2)
        assert proxy.state("cold")["state"] == "starting"
        # The exact same name, player slot and backend seat can be reused.
        with ThreadPoolExecutor(max_workers=1) as pool:
            retry = pool.submit(proxy.player, "Return")
            try:
                await_condition(lambda: proxy.state("cold")["reservations"] == 1, timeout=2)
            finally:
                (work / "open").touch()
            with closing(retry.result(timeout=7)) as player:
                assert player.where() == "cold"
                assert proxy.state("cold")["players"] == 1
        await_condition(lambda: proxy.state("cold")["reservations"] == 0)
        assert len((work / "starts").read_text().splitlines()) == 1
    print("ok: disconnected login returned its player slot, queue seat and cold server reservation")


def check_failure(binary, root):
    base = free_range(9)
    modes = ("fail", "timeout", "stubborn", "closed", "occupied", "link", "volatile")
    servers = []
    opts = []
    for off, name in enumerate(modes, 2):
        servers.append(f"{name}='127.0.0.1:{base + off}'")
        work = root / name
        work.mkdir()
        mode = name if name in modes[:4] else "normal"
        timeout = 450 if mode == "timeout" else 3500
        retries = {"fail": 2, "volatile": 1}.get(name, 0)
        opts.append(f"""{name}={{directory='{name}', {command(mode)}, start_timeout_ms={timeout},
                   restart_retries={retries}, restart_delay_ms=75, autostart={'true' if name == 'volatile' else 'false'}}}""")
    logs = root / "volatile"
    with (logs / "rift-server.log").open("wb") as file:
        file.truncate(32 * 1024 * 1024)
    target = root / "untouched"
    target.write_text("unchanged")
    if os.name == "posix":
        (root / "link" / "rift-server.log").symlink_to(target)
    extra = "managed_servers={" + ",".join(opts) + "}"
    proxy = Proxy(binary, root, base, ",".join(servers), "fail", extra)
    with closing(socket.create_server(("127.0.0.1", base + 6))) as occupied, proxy.running():
        for name in modes:
            if name != "volatile" and (name != "link" or os.name == "posix"):
                proxy.request("start " + name)
        first = proxy.wait("volatile", "running")
        assert (logs / "rift-server.log.1").stat().st_size == 32 * 1024 * 1024
        proxy.request("console volatile crash")
        await_condition(lambda: proxy.state("volatile")["pid"] != first["pid"])
        replacement = proxy.wait("volatile", "running")
        assert replacement["restart_attempts"] == 1
        proxy.request("console volatile finish")
        proxy.wait("volatile", "stopped")
        await_condition(lambda: proxy.state("fail")["restart_exhausted"])
        assert proxy.state("fail")["restart_attempts"] == 2
        assert len((root / "fail" / "starts").read_text().splitlines()) == 3
        assert proxy.wait("timeout", "failed")["pid"] == 0
        assert "occupied" in proxy.wait("occupied", "failed")["last_error"]
        assert not (root / "occupied" / "starts").exists()
        assert occupied.getsockname()[1] == base + 6
        if os.name == "posix":
            proxy.wait("link", "failed")
            assert target.read_text() == "unchanged"
        for name in ("stubborn", "closed"):
            running = proxy.wait(name, "running")
            proxy.request(f"console {name} say hello")
            time.sleep(0.08)
            proxy.request(f"stop {name}")
            assert proxy.wait(name, "stopped", timeout=3)["pid"] == 0
            assert not (root / name / "stopped").exists()
            if os.name == "posix":
                with suppress(ProcessLookupError):
                    os.kill(running["pid"], 0)
                    raise AssertionError("unreaped managed server")
        assert len((logs / "starts").read_text().splitlines()) == 2
    print("ok: startup deadline, crash retry, clean exit, log rotation, occupied port and forced stop")


def template(root):
    assets = root / "assets"
    (assets / "base/plugins/Demo").mkdir(parents=True)
    (assets / "overlay").mkdir()
    (assets / "world/region").mkdir(parents=True)
    (assets / "base/plugins/Demo/config.yml").write_text("feature: true\n")
    (assets / "base/server.properties").write_text(
        "motd=Game\nonline-mode=true\nserver-ip=0.0.0.0\nserver-port=5\nlevel-name=bad\n")
    (assets / "world/region/map.bin").write_bytes(b"world")
    (assets / "base/layer").write_text("first")
    (assets / "overlay/layer").write_text("second")
    (assets / "Demo.jar").write_bytes(b"plugin")
    (assets / "server.jar").write_bytes(bytes(range(256)) * 8200)
    return """templates={game={
        server_jar='assets/server.jar',configs={'assets/base','assets/overlay'},
        plugins={'assets/Demo.jar'},map='assets/world',accept_eula=true
    }}"""


def check_scaling(binary, root):
    first = free_range(5)
    opts = f"""{template(root)}, managed_state='state/instances.json',
        service_groups={{arena={{
            template='game', port_range={{{first + 2},{first + 4}}}, {command()},
            scaling={{min_instances=1, spare_instances=1, capacity_per_instance=1, cooldown_ms=140}}
        }}}}"""
    proxy = Proxy(binary, root, first, "", "arena", opts)
    proxy.check()
    assert not (root / "servers").exists() and not (root / "state").exists()
    game = root / "servers/arena"
    marker = game / "world/region/map.bin"
    with proxy.running():
        proxy.wait("arena", "running")
        assert (game / "plugins/Demo.jar").read_bytes() == b"plugin"
        assert (game / "server.jar").read_bytes() == (root / "assets/server.jar").read_bytes()
        assert (game / "plugins/Demo/config.yml").read_text() == "feature: true\n"
        assert (game / "layer").read_text() == "second"
        assert (game / "eula.txt").read_text().strip() == "eula=true"
        props = (game / "server.properties").read_text().splitlines()
        assert "server-ip=127.0.0.1" in props and f"server-port={first + 2}" in props
        assert "server-port=5" not in props and "level-name=world" in props
        marker.write_bytes(b"progress")
        with closing(proxy.player("Claire")) as one:
            assert one.where() == "arena"
            proxy.wait("arena-2", "running")
            with closing(proxy.player("Dani")) as two:
                assert two.where() == "arena-2"
                proxy.wait("arena-3", "running")
            await_condition(lambda: not proxy.state("arena-3"))
            proxy.request("group stop arena")
            assert one.where() == "arena"
            proxy.wait("arena-2", "stopped")
        proxy.wait("arena", "stopped")
        assert not proxy.request()["groups"][0]["enabled"]
    with proxy.running():
        assert not proxy.request()["groups"][0]["enabled"]
        assert proxy.state("arena")["state"] == "stopped"
        proxy.request("group start arena")
        proxy.wait("arena", "running")
        assert marker.read_bytes() == b"progress"
        proxy.request("stop arena")
        proxy.wait("arena", "stopped")
    with proxy.running():
        assert not proxy.state("arena")["automatic_enabled"]
        # A retired member can still be stopping when the scaler needs a
        # spare. The replacement it chose must survive a restart, too.
        ready = await_condition(lambda: next(
            (s["name"] for s in proxy.request()["servers"]
             if s["state"] == "running" and s["slot"] in ("arena-2", "arena-3")), None))
        assert ready != "arena-3"
        assert proxy.state(ready)["instance_id"] == int(ready.split("-")[1])
        with closing(proxy.player("East")) as player:
            assert player.where() == ready
    print("ok: layered provisioning, balancing, autoscaling, group drain and durable recovery")


def check_group_capacity(binary, root):
    first = free_range(4)
    opts = f"""queue={{capacity={{games=1}}}}, service_groups={{games={{
        instances=2,balance='fill',port_range={{{first + 2},{first + 3}}},{command()}
    }}}}"""
    proxy = Proxy(binary, root, first, "", "games", opts)
    with proxy.running():
        with closing(proxy.player("Fiona")) as one:
            with closing(proxy.player("Geoff")) as two:
                assert one.where() == "games" and two.where() == "games-2"
                assert proxy.state("games-2")["capacity"] == 1
                # The sibling move retains Fiona's place in the full
                # pool. The now empty first world is not a third seat.
                one.command("server games-2")
                one.moved()
                assert one.where() == two.where() == "games-2"
                with closing(Player(first, "Harry", 774)) as blocked:
                    assert blocked.kicked is not None
                one.command("queue games-1")
                assert b"position 1" in one.message()
                one.moved()
                assert one.where() == "games"
            await_condition(lambda: proxy.state("games-2")["reservations"] == 0)
            with closing(proxy.player("Ivana")) as replacement:
                assert replacement.where() == "games-2"
    # A member override still applies to an existing group member. The
    # ticket must stay pinned until this particular sibling has room.
    proxy = Proxy(binary, root, first, "", "games", opts.replace("games=1", "games=1,['games-2']=1"))
    with proxy.running(), closing(proxy.player("Fiona")) as one:
        with closing(proxy.player("Geoff")) as two:
            assert one.where() == "games" and two.where() == "games-2"
            one.command("server games-2")
            assert b"full" in one.message()
            one.command("queue games-2")
            assert b"position 1" in one.message()
            assert one.where() == "games"
        one.moved()
        assert one.where() == "games-2"
    print("ok: group moves retain pooled seats and honor explicit sibling capacities")


def check_group_failover(binary, root):
    first = free_range(4)
    opts = f"""authentication={{allow_offline_hooks=true}}, fallbacks={{games={{'lobby'}}}},
        service_groups={{games={{instances=2,port_range={{{first + 2},{first + 3}}},{command('failover')} }}}}"""
    hooks = """
local events = ""
rift.on("before_transfer", function(p)
    if p.name == "Retry" then events = events .. p.reason .. ":" .. p.target .. "|" end
end)
rift.on("after_transfer", function(p)
    if p.name == "Retry" then events = events .. p.target .. ":" .. tostring(p.success) .. "|" end
end)
rift.command("events", {console=true,run=function() return events end})
"""
    with closing(Backend("lobby")) as lobby:
        proxy = Proxy(binary, root, first, f"lobby='127.0.0.1:{lobby.port}'", "games", opts)
        proxy.path.write_text(hooks + proxy.source)
        with proxy.running():
            with closing(proxy.player("Retry")) as player:
                assert player.where() == "games-2" and player.client.threshold == 32
                assert proxy.state("games")["reservations"] == 0
                player.command("server lobby")
                player.moved()
                player.command("server games")
                player.moved()
                assert player.where() == "games-2"
                events = proxy.request("plugins run events")["message"]
                assert events == ("command:lobby|lobby:true|command:games|games:false|"
                                  "command:games-2|games-2:true|"), events
                player.command("server games")
                assert b"closed the connection" in player.message()
                assert player.where() == "games-2"
            with closing(proxy.player("Ada")) as one, closing(proxy.player("Bert")) as two:
                assert one.where() == "games" and two.where() == "games-2"
                for player in (two, one):
                    player.client.send(0x7D)
                    player.moved()
                    assert player.where() == "lobby"
            with closing(Player(first, "Banned", 774)) as blocked:
                assert blocked.kicked and b"Banned here" in blocked.kicked
            with closing(proxy.player("Unavailable")) as player:
                assert player.where() == "lobby"
            # A direct route to the second game inherits the same fallback.
            proxy.path.write_text(hooks + proxy.source.replace("public='games'", "public='games-2'"))
            proxy.request("reload")
            with closing(proxy.player("Direct")) as player:
                assert player.where() == "lobby"
            for name in ("games", "games-2"):
                assert proxy.state(name)["reservations"] == 0
    print("ok: group fallback on both members, transport retries, terminal ban and transfer events")


def check_group_start_failure(binary, root):
    with closing(Backend("lobby")) as lobby:
        for action in ("initial", "hub", "lobby", "server games", "server games-2"):
            # Start each case cold. Once a game has failed it is no longer
            # a candidate, so a second request could conceal a missed retry.
            case = root / action
            case.mkdir()
            first = free_range(4)
            pinned = action == "server games-2"
            failed, ready = ("games-2", "games") if pinned else ("games", "games-2")
            opts = f"""network={{hubs={{'games'}},commands={{lobby=true}}}}, service_groups={{games={{
                instances=2,port_range={{{first + 2},{first + 3}}},restart_retries=0,
                {command("fail-" + failed)}
            }}}}"""
            route = "games" if action == "initial" else "lobby"
            proxy = Proxy(binary, case, first, f"lobby='127.0.0.1:{lobby.port}'", route, opts)
            with proxy.running():
                proxy.request("start " + ready)
                proxy.wait(ready, "running")
                assert proxy.state(failed)["state"] == "stopped"
                with closing(proxy.player("Boot")) as player:
                    if action != "initial":
                        player.command(action)
                        if pinned:
                            assert b"cannot be reached" in player.message()
                        else:
                            player.moved()
                    assert player.where() == ("lobby" if pinned else ready), action
                    assert proxy.wait(failed, "failed")["reservations"] == 0
                    assert proxy.state(ready)["reservations"] == (0 if pinned else 1)
    print("ok: a failed cold launch retries a registered sibling on login and transfers, preserving pinned targets")


def check_group_versions(binary, root):
    first = free_range(4)
    opts = f"""translation={{clients='all'}}, queue={{capacity={{games=1}}}},
    service_groups={{games={{
        instances=2,balance='fill',port_range={{{first + 2},{first + 3}}},
        version='1.21.11',translation=false,{command()}
    }}}}"""
    proxy = Proxy(binary, root, first, "", "games", opts)
    for bad in ("version=999", "translation={'1.20.x', 'future'}", "translation={false}"):
        proxy.path.write_text(proxy.source.replace("version='1.21.11',translation=false", bad))
        proxy.check(valid=False)
    proxy.path.write_text(proxy.source)
    with proxy.running():
        with closing(Player(first, "Older", 773)) as blocked:
            assert blocked.kicked and b"unsupported" in blocked.kicked, blocked.kicked
        assert proxy.state("games-2")["state"] == "stopped"
        with closing(proxy.player("Native")) as one:
            assert one.where() == "games"
            with closing(Player(first, "Other", 773)) as blocked:
                assert blocked.kicked and b"unsupported" in blocked.kicked, blocked.kicked
            with closing(proxy.player("Second")) as two:
                assert two.where() == "games-2"
            await_condition(lambda: proxy.state("games-2")["reservations"] == 0)
            changed = proxy.source.replace("version='1.21.11',translation=false", "version=773,translation={'older'}")
            proxy.path.write_text(changed)
            proxy.request("reload")
            with closing(Player(first, "Newer", 774)) as blocked:
                assert blocked.kicked and b"unsupported" in blocked.kicked, blocked.kicked
            with closing(Player(first, "NowNative", 773)) as two:
                assert two.kicked is None and two.where() == "games-2"
            assert one.where() == "games"
    print("ok: every group member enforces version rules, including after reload")


def check_group_discovery(binary, root):
    first = free_range(4)
    opts = f"""network={{hubs={{'games'}}}}, service_groups={{games={{
        instances=2,balance='fill',port_range={{{first + 2},{first + 3}}},
        translation='older',{command('mixed')}
    }}}}"""
    with closing(Backend("lobby")) as lobby:
        proxy = Proxy(binary, root, first, f"lobby='127.0.0.1:{lobby.port}'", "games", opts)
        with proxy.running():
            # Only the second member supports this player's protocol. Both
            # have free seats, so each request tries the first member first.
            with closing(proxy.player("Native")) as player:
                assert player.where() == "games-2"
                assert proxy.state("games")["reservations"] == 0
            await_condition(lambda: proxy.state("games-2")["reservations"] == 0)
            proxy.path.write_text(proxy.source.replace("public='games'", "public='lobby'"))
            proxy.request("reload")
            with closing(proxy.player("Transfer")) as player:
                player.command("hub")
                player.moved()
                assert player.where() == "games-2"
                assert proxy.state("games")["reservations"] == 0
            events = (json.loads(line) for line in proxy.log.read_text().splitlines() if line.startswith("{"))
            assert [e["backend"] for e in events if e.get("failure") == "protocol_mismatch"] == ["games", "games"]
    print("ok: per-member version discovery retries a compatible game on login and hub transfer")


def check_storage(binary, root):
    first = free_range(5)
    opts = f"""{template(root)}, service_groups={{
        round={{template='game',storage='ephemeral',port_range={{{first + 2},{first + 2}}},{command()}}},
        disposable={{template='game',storage='disposable',instances=0,port_range={{{first + 3},{first + 4}}},{command()}}}
    }}"""
    proxy = Proxy(binary, root, first, "", "round", opts)
    proxy.check()
    with proxy.running():
        proxy.request("start round")
        proxy.wait("round", "running")
        home = root / "servers/round"
        run, = home.glob(".rift-run-*")
        assert (run / "world/region/map.bin").read_bytes() == b"world"
        # Walking across subdirectories while unlinking earlier entries can
        # skip siblings on Linux. Exercise more than two cleanup batches.
        for i in range(160):
            folder = run / "world" / f"region-{i % 7}"
            folder.mkdir(exist_ok=True)
            (folder / f"chunk-{i}.mca").write_bytes(b"payload")
        keep = home / "retain"
        keep.mkdir()
        (keep / "world.dat").write_bytes(b"unrelated")
        if os.name == "posix":
            (run / "world" / "link").symlink_to(keep, target_is_directory=True)
        proxy.request("stop round")
        proxy.wait("round", "stopped")
        assert home.is_dir() and not run.exists()
        assert (keep / "world.dat").read_bytes() == b"unrelated"
        proxy.request("create disposable")
        proxy.request("start disposable")
        proxy.wait("disposable", "running")
        location = root / "servers/disposable"
        ownership = location / ".rift-instance"
        original = ownership.read_bytes()
        ownership.write_bytes(b"unrelated directory")
        proxy.request("remove disposable", success=False)
        assert proxy.state("disposable")["state"] == "running"
        ownership.write_bytes(original)
        proxy.request("remove disposable")
        await_condition(lambda: not location.exists())
        assert not proxy.state("disposable")
    print("ok: ephemeral reset and ownership-checked disposable removal")


def check_recovery(binary, root):
    first = free_range(5)
    opts = f"""{template(root)}, managed_state='state/instances.json',
        service_groups={{round={{
            template='game',storage='disposable',port_range={{{first + 2},{first + 2}}},{command()}
        }}}}"""
    proxy = Proxy(binary, root, first, "", "round", opts)
    state = root / "state/instances.json"
    instance = root / "servers/round"
    with proxy.running():
        proxy.request("start round")
        proxy.wait("round", "running")
        # A second launch has different listener ports and the same state file.
        other = root / "other.lua"
        other.write_text(proxy.source.replace(f":{first}'", f":{first + 3}'")
                         .replace(f":{first + 1}'", f":{first + 4}'"))
        conflict = subprocess.run([binary, "--config", str(other)], cwd=root, env=proxy.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5)
        assert conflict.returncode != 0 and b"lock managed_state" in conflict.stdout, conflict.stdout
        assert proxy.state("round")["state"] == "running"

    snapshot = json.loads(state.read_text())
    record, = snapshot["slots"]
    assert record["active"] and not record["removing"]
    state.write_text(json.dumps(dict(snapshot, slots=[])))
    proxy.check(False)
    state.write_text(json.dumps(dict(snapshot, slots=[record, record], slot_count=2)))
    proxy.check(False)
    state.write_text(json.dumps(dict(snapshot, slots=[dict(record, port=first + 4)])))
    proxy.check(False)

    # Simulate interruption between saving a remove intent and cleanup.
    # The pending path must still match the binding, and check is read-only.
    record.update(active=False, disabled=True, removing=True, pending_directory=str(root.resolve()))
    state.write_text(json.dumps(snapshot))
    proxy.check(False)
    record["pending_directory"] = str(instance.resolve())
    state.write_text(json.dumps(snapshot))
    proxy.check()
    assert instance.exists()
    untouched = root / "keep"
    untouched.mkdir()
    (untouched / "safe").write_text("unchanged")
    if os.name == "posix":
        (instance / "world/external").symlink_to(untouched, target_is_directory=True)
    for i in range(175):
        (instance / f"world/region/{i}").write_text("game data")
    with proxy.running():
        await_condition(lambda: not instance.exists() and not proxy.request()["groups"][0]["retiring"])
        assert not proxy.state("round")
    saved, = json.loads(state.read_text())["slots"]
    assert not saved["active"] and not saved["removing"]
    assert (untouched / "safe").read_text() == "unchanged"
    print("ok: exclusive state lock, invalid registration rejection and interrupted removal recovery")


def backup_status(proxy, name):
    response = proxy.request(endpoint="/api/backups/" + name)
    assert response["enabled"]
    record, = response["servers"]
    assert record["name"] == name
    return record


def wait_job(proxy, name, failed=False):
    def completed():
        current = backup_status(proxy, name)
        if current["job"] == "idle":
            assert bool(current["last_error"]) == failed, current
            return current
    return await_condition(completed, timeout=15)


def check_backups(binary, root):
    first = free_range(3)
    live = root / "game"
    region = live / "world/region"
    region.mkdir(parents=True)
    (live / "empty").mkdir()
    payload = bytes(range(256)) * 24576
    (region / "game.bin").write_bytes(payload)
    marker = live / "world/progress"
    marker.write_text("world-marker-1")
    opts = f"""managed_servers={{lobby={{directory='game', {command()}}}}},
        backups={{directory='snapshots',keep=2,max_bytes=8388608,max_files=40}}"""
    proxy = Proxy(binary, root, first, f"lobby='127.0.0.1:{first + 2}'", "lobby", opts)
    proxy.check()
    store = root / "snapshots/lobby"
    assert not store.parent.exists()
    with proxy.running():
        result = proxy.request(endpoint="/api/backups")
        assert result["enabled"] and result["keep"] == 2 and not result["servers"][0]["eligible"]
        proxy.request("backup lobby", success=False)
        proxy.request("start lobby")
        proxy.wait("lobby", "running")
        assert proxy.state("lobby")["backup_eligible"]
        proxy.request("stop lobby")
        proxy.wait("lobby", "stopped")
        assert proxy.state("lobby")["backup_eligible"]
        proxy.request("restore lobby", success=False)

        proxy.request("backup lobby")
        proxy.request("start lobby", success=False)
        proxy.request("backup lobby", success=False)
        first_record, = wait_job(proxy, "lobby")["snapshots"]
        assert first_record["bytes"] > len(payload) and first_record["files"] >= 4
        assert first_record["created"] == int(first_record["id"]) // 1000
        (store / "unrelated.txt").write_text("leave this alone")
        for revision in (2, 3):
            marker.write_text(f"world-marker-{revision}")
            proxy.request("backup lobby")
            wait_job(proxy, "lobby")
        snapshot = proxy.request("backups lobby")["servers"][0]
        latest, earlier = (entry["id"] for entry in snapshot["snapshots"])
        assert int(latest) > int(earlier) > int(first_record["id"])
        assert sorted(path.stem for path in store.glob("*.rfb")) == [earlier, latest]
        assert (store / "unrelated.txt").read_text() == "leave this alone"
        proxy.request("restore lobby " + first_record["id"], success=False)
        proxy.request("restore lobby ../invalid", success=False)

        marker.write_text("live changes")
        (region / "game.bin").unlink()
        (live / "empty").rmdir()
        proxy.request("restore lobby " + earlier)
        wait_job(proxy, "lobby")
        assert marker.read_text() == "world-marker-2"
        assert (region / "game.bin").read_bytes() == payload and (live / "empty").is_dir()
        proxy.request("restore lobby")
        wait_job(proxy, "lobby")
        assert marker.read_text() == "world-marker-3"

        # A digest mismatch must leave the entire live tree untouched.
        archive = store / f"{earlier}.rfb"
        data = archive.read_bytes()
        digest = sha256(b"world-marker-2").hexdigest()
        obj = store / "objects" / digest[:2] / digest
        assert data.startswith(b"RIFTBK02") and len(data) < 4096 and obj.read_bytes() == b"world-marker-2"
        assert snapshot["snapshots"][0]["changed_bytes"] == len(b"world-marker-3")
        old_hash = sha256(b"world-marker-1").hexdigest()
        assert not (store / "objects" / old_hash[:2] / old_hash).exists()
        obj.write_bytes(b"world-marker-9")
        proxy.request("restore lobby " + earlier)
        wait_job(proxy, "lobby", failed=True)
        assert marker.read_text() == "world-marker-3"
        obj.write_bytes(b"world-marker-2")
        archive.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        proxy.request("restore lobby " + earlier)
        wait_job(proxy, "lobby", failed=True)
        assert marker.read_text() == "world-marker-3" and not list(root.glob(".rift-restore-*"))
        archive.write_bytes(data)
        binding = live / ".rift-instance"
        original = binding.read_bytes()
        binding.write_bytes(b"unexpected owner")
        proxy.request("restore lobby latest", success=False)
        proxy.request("backup lobby", success=False)
        binding.write_bytes(original)

        with (live / "too-big").open("wb") as file:
            file.truncate(8388609)
        proxy.request("backup lobby")
        wait_job(proxy, "lobby", failed=True)
        (live / "too-big").unlink()
        if os.name == "posix":
            (live / "link").symlink_to(proxy.path)
            proxy.request("backup lobby")
            current = wait_job(proxy, "lobby")
            assert current["skipped"] == ["link"] and current["snapshots"][0]["skipped"] == 1
            (live / "link").unlink()
            snapshot = current
            latest, earlier = (entry["id"] for entry in snapshot["snapshots"])
        assert not list(store.glob(".rift-write-*"))
        assert sorted(path.stem for path in store.glob("*.rfb")) == [earlier, latest]

    # Simulate the only interruption between the two install renames.
    live.rename(root / ".rift-rollback-lobby")
    with proxy.running():
        assert marker.read_text() == "world-marker-3"
        assert not (root / ".rift-rollback-lobby").exists()
        assert backup_status(proxy, "lobby")["snapshots"] == snapshot["snapshots"]
        proxy.request("restore lobby " + earlier)
        wait_job(proxy, "lobby")
        assert marker.read_text() == ("world-marker-3" if os.name == "posix" else "world-marker-2")
        with closing(proxy.player("Rejoined")) as player:
            assert player.where() == "lobby"
    print("ok: stopped backups, retention, verified restore, interruption recovery and safe failure")


def check_live_backups(binary, root):
    base = free_range(3)
    game = root / "live"
    game.mkdir()
    level = game / "level.dat"
    level.write_bytes(b"initial")
    opts = f"""managed_servers={{lobby={{directory='live', {command()}}}}},
        backups={{directory='archive',interval_ms=0,flush_timeout_ms=2400,keep=7}}"""
    proxy = Proxy(binary, root, base, f"lobby='127.0.0.1:{base + 2}'", "lobby", opts)
    commands = game / "save-commands"
    with proxy.running():
        with closing(proxy.player("Present")) as player:
            assert player.where() == "lobby"
            pid = proxy.state("lobby")["pid"]
            proxy.request("backup lobby")
            first = wait_job(proxy, "lobby")["snapshots"][0]
            assert first["live"] and first["flushed"] and first["owner"] == "local"
            await_condition(lambda: commands.read_text().endswith("save-on\n"))
            assert commands.read_text().splitlines() == ["save-off", "save-all flush", "save-on"]
            assert proxy.state("lobby")["pid"] == pid and player.where() == "lobby"
            proxy.request("restore lobby", success=False)
            (game / "ignore-flush").touch()
            proxy.request("backup lobby")
            failed = wait_job(proxy, "lobby", failed=True)
            assert "not confirmed" in failed["last_error"] and failed["snapshots"] == [first]
            await_condition(lambda: commands.read_text().splitlines().count("save-on") == 2)
            (game / "ignore-flush").unlink()
            (game / "pumpkin-flush").touch()
            (game / "pumpkin.toml").write_text('[world.chunk]\ntype = "anvil"\n')
            proxy.request("backup lobby")
            pumpkin, previous = wait_job(proxy, "lobby")["snapshots"]
            assert pumpkin["live"] and pumpkin["flushed"] and previous == first
            digest = sha256(b"diamond").hexdigest()
            assert (root / "archive/lobby/objects" / digest[:2] / digest).read_bytes() == b"diamond"
            await_condition(lambda: commands.read_text().splitlines().count("save-on") == 3)
            (game / "pumpkin.toml").write_text('[world.chunk]\ntype = "linear"\n')
            proxy.request("backup lobby")
            failed = wait_job(proxy, "lobby", failed=True)
            assert "did not settle" in failed["last_error"] and failed["snapshots"] == [pumpkin, first]
            await_condition(lambda: commands.read_text().splitlines().count("save-on") == 4)
            proxy.request("backups forget lobby " + pumpkin["id"])
            assert wait_job(proxy, "lobby")["snapshots"] == [first]
            (game / "pumpkin-flush").unlink()
            if os.name == "posix":
                # Abort after a successful flush, while walking the game.
                # New objects must roll back without touching older content.
                objects = root / "archive/lobby/objects"
                before = set(objects.glob("*/*"))
                (game / "unsafe:name").write_bytes(b"unsafe")
                level.write_bytes(b"temporary")
                proxy.request("backup lobby")
                failed = wait_job(proxy, "lobby", failed=True)
                assert failed["snapshots"] == [first]
                await_condition(lambda: commands.read_text().splitlines().count("save-on") == 5)
                assert set(objects.glob("*/*")) == before
                assert not list(objects.parent.glob(".rift-*-*"))
                (game / "unsafe:name").unlink()
        await_condition(lambda: proxy.state("lobby")["reservations"] == 0)
        level.write_bytes(b"later")
        proxy.request("restore lobby " + first["id"])
        wait_job(proxy, "lobby")
        assert proxy.wait("lobby", "running")["pid"] != pid
        assert level.read_bytes() == b"initial"
        proxy.request("stop lobby")
        proxy.wait("lobby", "stopped")
        proxy.request("backup lobby")
        latest = wait_job(proxy, "lobby")["snapshots"][0]
        proxy.request("backups forget lobby " + first["id"])
        assert wait_job(proxy, "lobby")["snapshots"] == [latest]
    # An unregistered server's repository remains manageable without a
    # launch specification or permission to write a live world.
    proxy.path.write_text(proxy.source.replace("managed_servers={lobby={directory='live', " + command() + "}},", ""))
    with proxy.running():
        retired, = proxy.request(endpoint="/api/backups")["servers"]
        assert retired["name"] == "lobby" and retired["snapshots"] == [latest]
        assert backup_status(proxy, "lobby")["snapshots"] == [latest]
        proxy.request("backups forget lobby all")
        assert wait_job(proxy, "lobby")["snapshots"] == []
        assert not proxy.request(endpoint="/api/backups")["servers"]
        assert not list((root / "archive/lobby/objects").glob("*/*"))
    print("ok: live backup, failed flush recovery, connected player, automatic restart and forget")


def check_backup_space(binary, root):
    base = free_range(3)
    game = root / "live"
    game.mkdir()
    opts = f"""managed_servers={{lobby={{directory='live', {command()}}}}},
        backups={{directory='archive',interval_ms=0,max_bytes=1099511627776,save_commands=false}}"""
    proxy = Proxy(binary, root, base, f"lobby='127.0.0.1:{base + 2}'", "lobby", opts)
    with proxy.running():
        proxy.request("start lobby")
        proxy.wait("lobby", "running")
        proxy.request("backup lobby")
        first, = wait_job(proxy, "lobby")["snapshots"]
        assert first["live"] and not first["flushed"]
        assert not (game / "save-commands").exists()
        if os.name == "posix":
            # A sparse file exercises the capacity check without reserving
            # physical blocks or asking the backup worker to read it.
            space = os.statvfs(root)
            size = space.f_bavail * space.f_frsize + (2 << 30)
            if size < (1 << 40) - (1 << 20):
                with (game / "sparse").open("wb") as stream:
                    stream.truncate(size)
                proxy.request("backup lobby")
                failed = wait_job(proxy, "lobby", failed=True)
                assert "256 MiB" in failed["last_error"], failed
                assert failed["snapshots"] == [first]
                assert proxy.state("lobby")["state"] == "running"
    print("ok: live backup without save commands and disk-space preflight")


def check_scheduled_backup(binary, root):
    first = free_range(3)
    opts = f"""{template(root)}, backups={{directory='archive',interval_ms=60000}},
        service_groups={{park={{template='game',port_range={{{first + 2},{first + 2}}},{command()}}}}}"""
    proxy = Proxy(binary, root, first, "", "park", opts)
    with proxy.running():
        proxy.request("start park")
        proxy.wait("park", "running")
        proxy.request("stop park")
        proxy.wait("park", "stopped")
    # Startup with a previously provisioned persistent member and no
    # snapshots makes the first interval due immediately.
    with proxy.running():
        await_condition(lambda: backup_status(proxy, "park")["snapshots"])
        game = root / "servers/park/world/region/map.bin"
        game.write_bytes(b"changed")
        proxy.request("restore park latest")
        wait_job(proxy, "park")
        assert game.read_bytes() == b"world"
    print("ok: scheduled snapshot and restore of a persistent service group")


def keeper_refuses(proxy, source):
    # Use distinct listeners so a controller lock conflict cannot be
    # mistaken for a proxy or admin port conflict.
    path = proxy.root / "other.lua"
    path.write_text(source)
    result = subprocess.run([proxy.binary, "--config", path], cwd=proxy.root, env=proxy.env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5)
    assert result.returncode != 0 and b"cannot claim kept server" in result.stdout, result.stdout


def check_kept(binary, root):
    base = free_range(5)
    live = root / "live"
    live.mkdir()
    opts = f"""backups={{directory='archive'}},managed_servers={{lobby={{directory='live',keep_running=true,
               keep_timeout_ms=5000,restart_retries=0,{command()}}}}}"""
    proxy = Proxy(binary, root, base, f"lobby='127.0.0.1:{base + 2}'", "lobby", opts)
    folder = root / "live.rift-keeper"
    session = folder / "session"
    proxy.check(valid=os.name == "posix")
    assert not folder.exists()
    if os.name != "posix":
        return
    other = proxy.source.replace(f":{base}'", f":{base + 3}'").replace(f":{base + 1}'", f":{base + 4}'")
    other = other.replace("backups={directory='archive'},", "")
    result = subprocess.run([binary, "--rift-keeper"], input=b"invalid", cwd=root,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=3)
    assert result.returncode == 2 and not folder.exists()
    folder.mkdir(mode=0o700)
    protected = root / "protected"
    protected.write_text("unchanged")
    session.symlink_to(protected)
    keeper_refuses(proxy, other)
    assert session.is_symlink() and protected.read_text() == "unchanged"
    session.unlink()
    folder.chmod(0o755)
    keeper_refuses(proxy, other)
    folder.chmod(0o700)
    try:
        with proxy.running():
            assert proxy.state("lobby")["state"] == "stopped"
            proxy.request("start lobby")
            first = proxy.wait("lobby", "running")
            assert first["keep_running"] and first["keep_timeout_ms"] == 5000 and not first["reattached"]
            assert first["pid"] > 1
            assert folder.stat().st_mode & 0o077 == session.stat().st_mode & 0o077 == 0
            original = session.read_bytes()
            keeper_refuses(proxy, other)
            proxy.request("backup lobby")
            assert wait_job(proxy, "lobby")["snapshots"][0]["flushed"]
            await_condition(lambda: (live / "save-commands").read_text().endswith("save-on\n"))
            assert proxy.state("lobby")["pid"] == first["pid"]
        assert not (live / "stopped").exists()
        with socket.create_connection(("127.0.0.1", base + 2), timeout=1):
            pass
        # A mismatched launch definition must not claim a live world.
        keeper_refuses(proxy, other.replace("keep_timeout_ms=5000", "keep_timeout_ms=4000"))
        keeper_refuses(proxy, other.replace("keep_running=true,", "").replace("keep_timeout_ms=5000,", ""))
        # A replacement at the same path does not hold the keeper's
        # directory lock. Put the original back before reconnecting.
        original_dir = root / "moved"
        live.rename(original_dir)
        live.mkdir()
        try:
            keeper_refuses(proxy, other)
        finally:
            live.rmdir()
            original_dir.rename(live)
        with proxy.running(crash=True):
            resumed = proxy.wait("lobby", "running")
            assert resumed["reattached"] and resumed["pid"] == first["pid"]
            with closing(proxy.player("Rejoined")) as player:
                assert player.where() == "lobby"
            line = "say " + "k" * 4092
            proxy.request("console lobby " + line)
            await_condition(lambda: "received " + line in proxy.request("logs lobby")["message"])
        with proxy.running():
            resumed = proxy.wait("lobby", "running")
            assert resumed["reattached"] and resumed["pid"] == first["pid"]
            assert (live / "starts").read_text().splitlines() == [str(first["pid"])]
            proxy.request("console lobby finish")
            proxy.wait("lobby", "stopped")
            assert not session.exists()
        # A stale credential record and a live, unrelated listener do
        # not constitute ownership. Do not send anything to the listener.
        session.write_bytes(original)
        session.chmod(0o600)
        with proxy.running():
            assert proxy.state("lobby")["state"] == "stopped" and not session.exists()
            with socket.create_server(("127.0.0.1", base + 2)) as unrelated:
                proxy.request("start lobby")
                assert "occupied" in proxy.wait("lobby", "failed")["last_error"]
                assert unrelated.getsockname()[1] == base + 2
                assert len((live / "starts").read_text().splitlines()) == 1
            proxy.request("start lobby")
            next_game = proxy.wait("lobby", "running")
            assert next_game["pid"] != first["pid"] and not next_game["reattached"]
            assert session.read_bytes() != original
            proxy.request("console lobby crash")
            failed = proxy.wait("lobby", "failed")
            assert failed["restart_exhausted"] and "code 9" in failed["last_error"]
            proxy.request("start lobby")
            new = proxy.wait("lobby", "running")
            proxy.request("restart lobby")
            await_condition(lambda: proxy.state("lobby")["pid"] != new["pid"])
            final = proxy.wait("lobby", "running")
            proxy.request("stop lobby")
            assert proxy.wait("lobby", "stopped")["backup_eligible"]
            assert (live / "stopped").read_text() == str(final["pid"])
            assert not session.exists()
            proxy.request("backup lobby")
            assert len(wait_job(proxy, "lobby")["snapshots"]) == 2
            assert not any(b"RIFTKP01" in path.read_bytes()
                           for path in (root / "archive/lobby/objects").glob("*/*"))
    finally:
        if session.exists():
            await_condition(lambda: not session.exists(), timeout=8)
    print("ok: exclusive keeper, clean and crash reattachment, join, console, stale state, exit and restart")


def check_keeper_expiry(binary, root):
    if os.name != "posix":
        return
    base = free_range(5)
    names = ("ordinary", "stubborn", "timeout")
    specs, addresses = [], []
    for offset, name in enumerate(names, 2):
        (root / name).mkdir()
        addresses.append(f"{name}='127.0.0.1:{base + offset}'")
        timeout = 450 if name == "timeout" else 3500
        lease = 1000 if name == "ordinary" else 1500
        specs.append(f"""{name}={{directory='{name}',keep_running=true,keep_timeout_ms={lease},
                         start_timeout_ms={timeout},restart_retries=0,autostart=true,{command(name)}}}""")
    proxy = Proxy(binary, root, base, ",".join(addresses), names[0], "managed_servers={" + ",".join(specs) + "}")
    try:
        with proxy.running(crash=True):
            ordinary, stubborn = (proxy.wait(name, "running") for name in names[:2])
            assert proxy.wait("timeout", "failed")["restart_exhausted"]
            # A healthy controller must keep even the shortest lease live.
            time.sleep(1.1)
            assert proxy.state("ordinary")["pid"] == ordinary["pid"]
        for port in (base + 2, base + 3):
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                pass
    finally:
        await_condition(lambda: not list(root.glob("*.rift-keeper/session")), timeout=6)
    assert (root / "ordinary/stopped").read_text() == str(ordinary["pid"])
    assert not (root / "stubborn/stopped").exists()
    for port in (base + 2, base + 3, base + 4):
        with socket.create_server(("127.0.0.1", port)):
            pass
    for server in (ordinary, stubborn):
        with suppress(ProcessLookupError):
            os.kill(server["pid"], 0)
            raise AssertionError("keeper did not reap game")
    print("ok: keeper readiness deadline and automatic graceful and forced stops after lease expiry")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("./rift"))
    parser.add_argument("--child")
    parser.add_argument("--delay", type=float, default=0)
    parser.add_argument("--literal")
    args = parser.parse_args()
    if not __debug__:
        parser.error("assertions must be enabled")
    if args.child:
        return child(args.child, args.delay, args.literal)
    for check in (check_inheritance, check_console, check_named, check_abandoned_login, check_failure, check_scaling, check_group_capacity,
                  check_group_failover, check_group_start_failure, check_group_versions, check_group_discovery,
                  check_storage, check_recovery,
                  check_backups, check_live_backups, check_backup_space, check_scheduled_backup, check_kept, check_keeper_expiry):
        with tempfile.TemporaryDirectory(prefix="rift-managed-") as work:
            check(args.binary.resolve(), Path(work))
    return 0


if __name__ == "__main__":
    sys.exit(main())
