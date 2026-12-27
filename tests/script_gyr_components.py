#!/usr/bin/env python3
"""Exercise the Gyr component worker over the live proxy and a real Wasm guest."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.client import HTTPConnection
import io
import json
import os
import secrets
import signal
import subprocess
from contextlib import contextmanager, ExitStack
from pathlib import Path
import shutil
import tempfile
import threading
import time

from minecraft import PROTOCOLS, read_varint, status, string, varint
from presentation_gyr import Lobby, nbt
from proxy import Backend, Player
from script_gyr import check, running


FIXTURE = Path(__file__).resolve().parents[1] / "components/tests/guard.wasm"


def source(port, revision=1):
    return """
        return {
            authentication = {allow_offline_hooks=true},
            translation = {detect=false}, server_list = false, rate_limit = false,
            listeners = {public = "127.0.0.1:0"},
            admin = {listen = "127.0.0.1:0", token_env = "RIFT_ADMIN_TOKEN", permissions = {"plugins"}},
            backends = {lobby = "127.0.0.1:%d"},
            routes = {public = "lobby"},
            components = {guard = {path = "guard.wasm", config_json = "{}"}},
            permissions = { users = { Steve = { permissions = { ["guard.use"] = true } } } },
            on_status = function(p)
                if p.hostname == "first.test" then return {motd = "Lua first"} end
                if p.hostname == "wrong.test" then return {motd = "stale", sample = {"stale"}, nope = 0} end
            end,
            on_dialog = function(p)
                assert(p.action == "reply" and p.connection_id > 0 and p.hostname == "localhost")
                rift.message(p.uuid, "Lua dialog replied")
            end,
            commands = {
                popup = function(p)
                    assert(rift.dialog(p.uuid, {
                        type = "notice", title = "Lua test",
                        action = {label = "Done", action = {type = "custom", id = "reply"}},
                    }))
                end,
                version = function() return "generation %d" end,
                ping = function()
                    return "delivered " .. rift.publish("guard.ping", "from Lua")
                end,
            },
        }
    """ % (port, revision)


def validation(binary):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "rift.lua"
        shutil.copy(FIXTURE, root / "guard.wasm")
        original = source(25566)
        result = check(binary, path, original)
        assert "Guard tick" not in result, result
        assert not list(root.glob(".rift-*.store"))
        imports = (
            '"players.message", "players.get", "players.names", "players.action-bar", '
            '"players.menu", "players.dialog", "text.plain", "permissions.has", "timers.after", "log.log", "bus.subscribe", '
            '"store.increment", "store.list", "store.get", "store.set", "store.delete"'
        )
        restricted = original.replace('config_json = "{}"', 'allow = {' + imports + '}')
        check(binary, path, restricted)
        check(binary, path, restricted.replace('"players.message", ', ''), "linking failed")
        check(binary, path, restricted.replace("bus.subscribe", "missing.import"), "unknown, unsupported or duplicate")
        check(binary, path, restricted.replace("bus.subscribe", "log.log"), "unknown, unsupported or duplicate")
        assert not list(root.glob(".rift-*.store"))
        for old, new, error in (
            ("guard.wasm", "missing.wasm", "expected a .wasm file"),
            ("guard.wasm", "broken.wasm", "linking failed"),
            ('"{}"', '"{invalid}"', "valid JSON"),
            ("config_json", "config_table", "unknown component option"),
            ('config_json = "{}"', 'http = "true"', "component http must be a boolean"),
            ("guard =", "UPPER =", "invalid component name"),
            ("version =", "greet =", "duplicate Lua and Wasm command"),
        ):
            (root / "broken.wasm").write_bytes(b"not a component")
            check(binary, path, original.replace(old, new), error)
        check(binary, path, original.replace('guard = {', 'other = "guard.wasm", guard = {'), "duplicate command")
        check(binary, path, 'rift.http("guard", function() end)\n' + original, "conflicts with component name")
        store = root / ".rift-guard.store"
        store.write_bytes(b"invalid store")
        check(binary, path, original, "cannot read the private component store")
        assert store.read_bytes() == b"invalid store"
        store.unlink()
        if hasattr(Path, "symlink_to"):
            with tempfile.TemporaryDirectory() as other:
                external = Path(other) / "external.wasm"
                shutil.copy(FIXTURE, external)
                try:
                    (root / "external.wasm").symlink_to(external)
                except OSError:
                    pass
                else:
                    check(binary, path, original.replace("guard.wasm", "external.wasm"), "expected a .wasm file")
    print("ok: WIT validation, paths, JSON, guest initialization and registration conflicts")


def operator(admin, route, command=None, expected=200):
    conn = HTTPConnection("127.0.0.1", admin, timeout=8)
    headers = {"Authorization": "Bearer " + os.environ["RIFT_ADMIN_TOKEN"]}
    try:
        conn.request("GET" if command is None else "POST", route, command, headers=headers)
        response = conn.getresponse()
        data = response.read()
        assert response.status == expected, (response.status, data)
        return json.loads(data)
    finally:
        conn.close()


def ready_operator(wait):
    # Binding the listeners precedes startup of the managed server task.
    # Extension calls are intentionally unavailable until Rift is ready.
    admin = int(wait(r"rift: admin on 127\.0\.0\.1:(\d+)")[1])
    deadline = time.monotonic() + 5
    while True:
        status = operator(admin, "/api/status")
        if status["ready"]:
            return admin
        assert time.monotonic() < deadline, status
        time.sleep(0.01)


def portable(binary):
    """Run real hooks, then close both processes through the operator API."""
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        shutil.copy(FIXTURE, root / "guard.wasm")
        path = root / "rift.lua"
        backend = Backend("lobby")
        cleanup.callback(backend.close)
        path.write_text(source(backend.port).replace('{"plugins"}', '{"read", "shutdown"}'))
        port, wait = cleanup.enter_context(running(binary, path))
        admin = ready_operator(wait)
        wait("Guard tick")
        assert "Guard status" in str(status(port, hostname="guard.test")["description"])
        denied = Player(port, "Blocked", 774)
        cleanup.callback(denied.close)
        assert b"Guard denied" in denied.kicked
        player = Player(port, "Steve", 774)
        try:
            assert b"Guard joined" in player.message()
            assert b"Guard ready" in player.message()
            assert player.where() == "lobby"
            player.command("greet")
            assert b"Guard here" in player.message()
        finally:
            player.close()
        assert not backend.errors, backend.errors
        assert operator(admin, "/api/command", "shutdown")["ok"]
        assert wait.exit(timeout=10) == 0
    print("ok: component startup, status, admission, command and clean shutdown")


def live(binary):
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        shutil.copy(FIXTURE, root / "guard.wasm")
        path = root / "rift.lua"
        backend = Backend("lobby")
        cleanup.callback(backend.close)
        original = source(backend.port)
        path.write_text(original)
        port, wait = cleanup.enter_context(running(binary, path))
        admin = int(wait(r"rift: admin on 127\.0\.0\.1:(\d+)")[1])

        request = partial(operator, admin)
        request("/api/command", "plugins run greet", 403)
        request("/api/plugins/guard/ctx", expected=403)
        assert request("/api/plugins")["http"] == []

        def join(name):
            p = Player(port, name, 774)
            cleanup.callback(p.close)
            if not p.kicked:
                assert b"Guard joined" in p.message()
                action = p.message()
                assert b"Guard ready" in action and action.endswith(b"\x01"), action
            return p

        def command(player, line, text):
            player.command(line)
            reply = player.message()
            assert text.encode() in reply, (line, reply)

        def ping(host, online):
            data = status(port, hostname=host)
            assert "Guard status" in str(data["description"]), data
            assert data["version"] == {"name": "Guard version", "protocol": 774}, data
            info = data["players"]
            assert info["max"] == 200 and info["online"] == online + 10, data
            assert [item["name"] for item in info["sample"]] == ["Guard sample"], data

        def complete(player, line, *words):
            # Protocol 774, tab-complete request followed by the Brigadier response.
            player.client.send(14, varint(654) + string(line))
            before, _, prefix = line.rpartition(" ")
            expected = varint(654) + bytes([len(before) + 1, len(prefix), len(words)])
            for word in words:
                expected += string(word) + b"\0"
            actual = player.client.receive()
            assert actual == (15, expected), (line, actual, expected)

        wait("Guard tick")
        ping("guard.test", 0)
        ping("wrong.test", 0)
        assert "Lua first" in str(status(port, hostname="first.test")["description"])
        assert status(port)["description"] == "lobby"
        store = root / ".rift-guard.store"
        assert store.read_bytes().endswith(b"\x00\x011")
        assert b"Guard denied" in join("Blocked").kicked
        player = join("Steve")
        assert player.where() == "lobby"
        command(player, "greet", "Guard here")
        command(player, "wave", "Guard here")
        other = join("Guest")
        command(other, "wave", "permission")
        command(player, "bypass secret", "Guard denied")
        player.command("bypass allowed")
        assert player.client.receive() == (0x7C, player.command_body("bypass allowed"))
        ping("guard.test", 2)
        complete(player, "/wave to gu", "guard")
        complete(player, "greet to ", "guard", "path")
        complete(player, "/greet gu")
        complete(other, "/wave to gu")
        command(player, "version", "generation 1")
        command(player, "ping", "delivered 1")
        wait("Guard message")

        (root / "broken.wasm").write_bytes(b"invalid component")
        path.write_text(original.replace('"guard.wasm"', '"broken.wasm"'))
        wait("component linking failed")
        command(player, "greet", "Guard here")
        path.write_text(source(backend.port, 2))
        wait("reloaded configuration, revision 2")
        command(player, "version", "generation 2")
        command(player, "greet", "Guard here")
        command(player, "ping", "delivered 1")

        # A trap closes the worker and fails its decision hooks closed.
        # The existing player and unrelated Lua commands continue working.
        assert join("TrapGuest").kicked
        wait("component failed")
        command(player, "version", "generation 2")
        assert player.where() == "lobby"
        assert join("Other").kicked
        complete(player, "/wave to gu")
        assert status(port, hostname="guard.test")["description"] == "lobby"
        current = request("/api/plugins")["components"][0]
        assert current["name"] == "guard" and not current["running"] and current["failures"] > 0
        assert request("/api/command", "plugins restart guard")["ok"]
        assert request("/api/plugins")["components"][0]["running"]
        assert store.read_bytes().endswith(b"\x00\x012")
        command(player, "wave", "Guard here")
        complete(player, "/wave to gu", "guard")
        ping("guard.test", 2)
        join("Alex")
        assert request("/api/command", "plugins restart guard")["ok"]
        assert store.read_bytes().endswith(b"\x00\x013")
        command(player, "ping", "delivered 1")
        command(player, "greet", "Guard here")
        request("/api/command", "plugins restart absent", 404)
        # An operator restart must keep the same executable. A configuration
        # reload is required to validate and publish replacement files.
        (root / "guard.wasm").write_bytes(b"changed")
        request("/api/command", "plugins restart guard", 409)
        assert request("/api/plugins")["components"][0]["running"]
        command(player, "wave", "Guard here")
        assert not backend.errors, backend.errors
    print("ok: component hooks, timers, bus, player calls, reload, trap isolation and operator recovery")


def extension(admin, name, suffix, body=None, expected=200):
    conn = HTTPConnection("127.0.0.1", admin, timeout=8)
    headers = {"Authorization": "Bearer " + os.environ["RIFT_ADMIN_TOKEN"],
               "Cookie": "private=value", "X-Private": "never forwarded"}
    try:
        conn.request("GET" if body is None else "POST", "/api/plugins/" + name + suffix,
                     body, headers=headers)
        response = conn.getresponse()
        data = response.read()
        assert response.status == expected, (response.status, data[:256])
        if response.getheader("Content-Type").startswith("application/json"):
            return json.loads(data)
        return data.decode()
    finally:
        conn.close()


def extensions(binary):
    # The guest must declare the HTTP hook and the configuration must opt in.
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        shutil.copy(FIXTURE, root / "guard.wasm")
        path = root / "rift.lua"
        backend = Backend("lobby")
        cleanup.callback(backend.close)
        base = source(backend.port).replace('{"plugins"}', '{"plugins","read","execute","http"}')

        def call(*args, **kwargs):
            return extension(admin, *args, **kwargs)

        path.write_text(base)
        with running(binary, path) as (_, wait):
            admin = ready_operator(wait)
            call("guard", "/ctx", expected=404)
            assert operator(admin, "/api/plugins")["http"] == []

        lua = """
            local latest = '{}'
            rift.on("event", function(e)
                if e.subject == "rift.events.players" then latest = e.payload_json end
            end)
            rift.http("seen", function(p)
                if p.path == "/boom" then error("callback exception") end
                if p.path == "/oversized" then return string.rep("a", 32769) end
                if p.path == "/body" then return {status=205,body="not empty"} end
                return {content_type="application/json",body=latest}
            end)
            rift.command("probe", {console=true,run=function(p)
                assert(p.console and p.actor == "admin" and not p.uuid and not p.has_permission)
                if p.args == "deny" then return {deny="denied"} end
                if p.args == "move" then return {server="lobby"} end
                if p.args == "fake" then
                    rift.publish("rift.events.players", '{"event":"forged"}')
                    return "sent"
                end
                return {message={mini="<green>" .. p.args}}
            end})
        """
        enabled = base.replace('config_json = "{}"', 'config_json = "{}", http = true')
        path.write_text(lua + enabled)
        port, wait = cleanup.enter_context(running(binary, path))
        admin = ready_operator(wait)

        def run(line, expected=200):
            return operator(admin, "/api/command", "plugins run " + line, expected)

        inventory = operator(admin, "/api/plugins")
        assert set(inventory["console_commands"]) == {"probe", "greet", "wave"}
        assert set(inventory["http"]) == {"seen", "guard"}
        assert run("wave alias test")["message"] == "alias test"
        assert run("GREET")["message"] == "Guard here"
        assert run("probe plain")["message"] == "plain"
        run("probe deny", 403)
        run("probe move", 502)
        run("version", 404)
        assert call("guard", "/ctx") == {"actor": "admin", "plugin": "guard"}
        assert call("guard", "/query?a=b%2Fz&plus=+") == "a=b%2Fz&plus=+"
        assert call("guard", "/path?ignored") == "/path"
        payload = ("☃" * 10922 + "!!").encode()
        assert len(payload) == 32768
        assert call("guard", "/post", payload, 201) == payload.decode()
        call("guard", "/missing", expected=404)
        call("guard", "/go", expected=502)
        call("guard", "/unsafe-type", expected=502)
        for suffix in ("/boom", "/oversized", "/body"):
            call("seen", suffix, expected=502)
        assert call("guard", "/events") == call("seen", "/") == {}

        def exercise(i):
            word = f"op-{i}"
            if i % 2:
                assert run("wave " + word)["message"] == word
            else:
                assert call("guard", "/post", word.encode(), 201) == word

        with ThreadPoolExecutor(max_workers=4) as workers:
            list(workers.map(exercise, range(48)))

        def observe(action, who):
            until = time.monotonic() + 4
            while True:
                latest = call("guard", "/events")
                if latest.get("event") == action and latest["name"] == who:
                    assert latest["server"] == "lobby" and latest["uuid"]
                    return latest
                assert time.monotonic() < until, (action, latest)
                time.sleep(0.01)

        player = Player(port, "Steve", 774)
        cleanup.callback(player.close)
        assert b"Guard joined" in player.message()
        assert b"Guard ready" in player.message()
        joined = observe("join", "Steve")
        assert call("seen", "/") == joined
        assert run("probe fake")["message"] == "sent"
        assert call("seen", "/") == call("guard", "/events") == joined

        # A rejected edit keeps both callback generations. A successful
        # edit can withdraw Lua registrations and leave the guest running.
        path.write_text(lua + base.replace('config_json = "{}"', 'allow = {}'))
        wait("component linking failed")
        assert call("seen", "/") == call("guard", "/events") == joined
        assert run("probe retained")["message"] == "retained"
        path.write_text(enabled)
        wait("reloaded configuration, revision 2")
        call("seen", "/", expected=404)
        run("probe gone", 404)
        assert run("wave alive")["message"] == "alive"
        assert call("guard", "/events") == joined
        player.close()
        observe("leave", "Steve")
        assert operator(admin, "/api/command", "plugins restart guard")["ok"]
        assert call("guard", "/events") == {}
        assert run("wave restarted")["message"] == "restarted"
        assert not backend.errors, backend.errors
    print("ok: WIT and Lua console, opt-in HTTP, bounded replies, local events and reload isolation")


def jobs(binary):
    # Exercise multiple concurrent primary and background worker pairs.
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        path = root / "rift.lua"
        backend = Backend("lobby")
        cleanup.callback(backend.close)
        names = ("jobs", "other", "third")
        for name in names:
            shutil.copy(FIXTURE.with_name("jobs.wasm"), root / (name + ".wasm"))
        entries = ", ".join(
            '%s = {path="%s.wasm", http=true, background=true, '
            'allow={"background.run", "background.is-worker", "players.message"}}' % (name, name)
            for name in names
        )
        enabled = source(backend.port).replace('{"plugins"}', '{"plugins","read","http","reload"}').replace(
            'guard = {path = "guard.wasm", config_json = "{}"}', entries)
        check(binary, path, enabled.replace('background=true', 'background="yes"'), "background must be a boolean")
        check(binary, path, enabled.replace('background=true', 'background=true, config_json="false"', 1),
              "work-init refused")
        check(binary, path, enabled.replace('"background.run", ', '', 1), "linking failed")
        check(binary, path, enabled)
        path.write_text(enabled.replace("background=true", "background=false"))
        with running(binary, path) as (_, wait):
            admin = ready_operator(wait)
            assert extension(admin, "jobs", "/work", b"off", 503) == "background worker unavailable"
            assert all(not c["worker_running"] for c in operator(admin, "/api/plugins")["components"])

        def submit(data, name="jobs", suffix="/work"):
            return int(extension(admin, name, suffix, data, 202))

        def result(ticket, expected, code=200, name="jobs"):
            until = time.monotonic() + (30 if name == "third" else 5)
            while int(extension(admin, name, "/id")) != ticket:
                assert time.monotonic() < until, (ticket, state(name))
                time.sleep(0.01)
            assert extension(admin, name, "/result", expected=code) == expected

        def state(name="jobs"):
            items = operator(admin, "/api/plugins")["components"]
            return next(c for c in items if c["name"] == name)

        def children():
            # Match only children of this test proxy, with the exact fixture
            # path. A stopped worker is resumed on every exit path.
            output = subprocess.check_output(["ps", "-ww", "-eo", "pid=,ppid=,command="],
                                             text=True, errors="replace")
            found = {}
            for line in output.splitlines():
                parts = line.split(None, 2)
                if len(parts) != 3 or parts[1] != str(wait.pid):
                    continue
                for role in ("--work", "--serve"):
                    for name in names:
                        if parts[2].endswith(f"rift-component {role} {(root / (name + '.wasm')).resolve()}"):
                            found[(role, name)] = int(parts[0])
            return found

        @contextmanager
        def suspended():
            pid = children()[("--work", "jobs")]
            os.kill(pid, signal.SIGSTOP)
            try:
                yield pid
            finally:
                # A restart or timeout may already have reaped the worker.
                if pid in children().values():
                    os.kill(pid, signal.SIGCONT)

        # Use the normal 30 s work budget for a full 4 MiB transfer.
        # Only the suspended-worker case needs a short work deadline.
        enabled = enabled.replace("background=true", "background={capacity=8}, deadlines={work=1500}", 1)
        enabled = enabled.replace("background=true", "background=true, timeout_ms=7000")
        path.write_text(enabled)
        child_ids = []
        with running(binary, path) as (port, wait):
            admin = ready_operator(wait)
            assert all(state(n)["background"] and state(n)["worker_running"] for n in names)
            assert all(state(n)["jobs_pending"] == 0 for n in names)
            result(submit(b"", suffix="/binary"), "binary")
            payload = "a" * 16385
            result(submit(payload.encode()), payload)
            result(submit(b"", name="third", suffix="/megabytes"), "full payload", name="third")
            assert state("third")["jobs"] == 1 and state("third")["job_errors"] == 0
            assert "exceeds 4 MiB" in extension(admin, "third", "/oversized!", b"", 503)
            result(submit(b"#"), "guest failure", 409)
            result(submit(b"+", name="third"), "job output exceeds 4 MiB", 409, name="third")
            assert state()["jobs"] == 3 and state()["job_errors"] == 1
            assert state("third")["jobs"] == 2 and state("third")["job_errors"] == 1

            path.write_text(enabled.replace("http=true", 'http=true, config_json="false"', 1))
            wait("work-init refused")
            assert state()["worker_running"]
            path.write_text(enabled + "\n-- refreshed Lua\n")
            wait("reloaded configuration, revision 2")
            assert extension(admin, "jobs", "/count") == "3"

            if hasattr(signal, "SIGSTOP") and shutil.which("ps"):
                with suspended():
                    # The suspended worker has one active call in addition to
                    # the eight waiting payloads.
                    handles = [submit(f"queued-{i}".encode()) for i in range(9)]
                    assert handles == sorted(set(handles))
                    assert state()["jobs_pending"] == 9
                    assert extension(admin, "jobs", "/work", b"overflow", 503) == "job queue is full"
                    # The same plugin handles normal calls while its worker
                    # is suspended. A second worker still drains its own jobs.
                    assert extension(admin, "jobs", "/") == "responsive"
                    result(submit(b"other", name="other"), "other", name="other")
                    player = Player(port, "Steve", 774)
                    try:
                        assert not player.kicked and player.where() == "lobby"
                    finally:
                        player.close()
                    assert operator(admin, "/api/command", "reload")["ok"]
                    assert state()["jobs_pending"] == 9
                result(handles[-1], "queued-8")
                assert state()["jobs_pending"] == 0 and extension(admin, "jobs", "/count") == "12"

                with suspended() as pid:
                    submit(b"cancelled")
                    assert operator(admin, "/api/command", "plugins restart jobs")["ok"]
                    assert pid not in children().values()
                assert extension(admin, "jobs", "/count") == "0"
                assert state()["jobs_pending"] == 0

                with suspended():
                    timed = submit(b"deadline")
                    result(timed, "background worker stopped", 409)
                assert not state()["worker_running"] and state()["running"]
                assert operator(admin, "/api/command", "plugins restart jobs")["ok"]

            for payload in (b"!", b"$"):
                # Both a Wasm trap and a forbidden worker import are isolated
                # from the primary instance and every other plugin.
                result(submit(payload), "background worker stopped", 409)
                assert not state()["worker_running"] and state()["running"]
                assert extension(admin, "jobs", "/") == "responsive"
                assert "unavailable" in extension(admin, "jobs", "/work", b"stopped", 503)
                result(submit(b"live", name="third"), "live", name="third")
                assert operator(admin, "/api/command", "plugins restart jobs")["ok"]
                result(submit(b"back"), "back")
            if hasattr(signal, "SIGSTOP") and shutil.which("ps"):
                child_ids = list(children().values())
                assert len(child_ids) == 6
        for pid in child_ids:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            raise AssertionError(f"component process {pid} survived proxy shutdown")
        assert not backend.errors, backend.errors
    print("ok: background jobs, saturation, isolation, live decisions, deadlines, cancellation and shutdown")


def screens(binary):
    # A real Join Game packet is required before the proxy can open a screen.
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        shutil.copy(FIXTURE, root / "guard.wasm")
        path = root / "rift.lua"
        lobby = Lobby("lobby")
        cleanup.callback(lobby.close)
        path.write_text(source(lobby.port))
        port, wait = cleanup.enter_context(running(binary, path))
        admin = int(wait(r"rift: admin on 127\.0\.0\.1:(\d+)")[1])
        player = Player(port, "Steve", 774)
        cleanup.callback(player.close)
        player.client.read_timeout = 4
        initial = [player.client.receive() for _ in range(3)]
        assert any(packet == PROTOCOLS[774]["join"] for packet, _ in initial), initial
        assert any(b"Guard ready" in data for _, data in initial), initial
        player.command("greet menu")
        packet, data = player.client.receive()
        assert packet == 57 and b"Guard menu" in data, (packet, data)
        window = read_varint(io.BytesIO(data))
        for _ in range(5):
            packet, data = player.client.receive()
            assert packet == 20 and b"secret" not in data
            stream = io.BytesIO(data)
            assert read_varint(stream) == window
            version = read_varint(stream)
        assert player.client.receive() == (94, b"\0")
        # Slot 2, seventh hotbar key, no changed items or carried stack.
        player.client.send(17, varint(window) + varint(version) + bytes([0, 2, 6, 2, 0, 0]))
        assert player.client.receive() == (17, varint(window))
        assert b"Guard menu clicked" in player.message()

        def dialog(command):
            player.command(command)
            packet, data = player.client.receive()
            assert packet == 138 and b"secret" not in data and data[0] == 0
            definition = nbt(io.BytesIO(data[1:]))
            action = definition["action"]["action"]["id"]
            assert action.startswith("rift:dialog/")
            fields = b"\12\1\0\5ready\1\0"
            return string(action) + varint(len(fields)) + fields

        def stale(event):
            player.client.send(65, event)
            player.echo(b"barrier")

        # A failed edit leaves the Lua screen usable.
        event = dialog("popup")
        path.write_text(source(lobby.port).replace('public = "lobby"', 'public = "missing"'))
        wait("unknown backend.*missing")
        player.client.send(65, event)
        assert b"Lua dialog replied" in player.message()
        stale(event)

        # A valid reload closes only the old Lua owner's screens.
        event = dialog("popup")
        path.write_text(source(lobby.port, 2))
        wait("reloaded configuration, revision 2")
        assert player.client.receive() == (137, b"")
        stale(event)
        event = dialog("greet dialog")
        path.write_text(source(lobby.port, 3))
        wait("reloaded configuration, revision 3")
        player.client.send(65, event)
        assert b"Guard dialog replied" in player.message()
        stale(event)

        # A component restart retires that instance's open screens.
        event = dialog("greet dialog")
        assert operator(admin, "/api/command", "plugins restart guard")["ok"]
        assert player.client.receive() == (137, b"")
        stale(event)
        player.client.send(65, dialog("greet dialog"))
        assert b"Guard dialog replied" in player.message()
        assert not lobby.errors and not lobby.forwarded
    print("ok: WIT menu click, dialog response, owner isolation, reload and restart cleanup")


def concurrent(binary):
    # Concurrent requests must deliver each login and command completion
    # to the matching player even while queue slots are being reused.
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        shutil.copy(FIXTURE, root / "guard.wasm")
        path = root / "rift.lua"
        backend = Backend("lobby")
        cleanup.callback(backend.close)
        path.write_text(source(backend.port).replace("users = { Steve =", "groups = { default ="))
        port, _ = cleanup.enter_context(running(binary, path))
        clients = 72
        ready = threading.Barrier(clients, timeout=15)

        def exercise(i):
            ready.wait()
            player = Player(port, f"P{i:04}", 774)
            try:
                assert not player.kicked, player.kicked
                assert b"Guard joined" in player.message()
                assert b"Guard ready" in player.message()
                for j in range(3):
                    player.command("greet")
                    assert b"Guard here" in player.message()
                    token = varint(5000 + 3 * i + j)
                    word = "guard" if i % 2 == 0 else "path"
                    player.client.send(14, token + string("/wave to " + word[:2]))
                    assert player.client.receive() == (15, token + bytes([9, 2, 1]) + string(word) + b"\0")
                assert player.where() == "lobby"
            finally:
                player.close()

        with ThreadPoolExecutor(max_workers=clients) as workers:
            list(workers.map(exercise, range(clients)))
        assert not backend.errors, backend.errors
    print("ok: concurrent component sessions and dynamic suggestions")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--smoke", action="store_true", help="run the portable worker lifecycle check only")
    args = parser.parse_args()
    binary = args.binary.resolve()
    os.environ["RIFT_ADMIN_TOKEN"] = secrets.token_hex(32)
    portable(binary)
    if not args.smoke:
        validation(binary)
        live(binary)
        extensions(binary)
        jobs(binary)
        screens(binary)
        concurrent(binary)
    print("PASS")
