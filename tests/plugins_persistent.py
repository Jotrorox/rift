#!/usr/bin/env python3
"""Exercise persistent plugin supervision, replacement and the LuaJIT process."""

import argparse
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time

from proxy import Backend, Player
from script_gyr import check, running
from script_gyr_components import FIXTURE, extension, operator, ready_operator, source


def config(port, entries):
    return source(port).replace('{"plugins"}', '{"plugins","read","http","reload","execute","logs"}').replace(
        'guard = {path = "guard.wasm", config_json = "{}"}', entries)


def eventually(query, satisfied, timeout=5):
    deadline = time.monotonic() + timeout
    while True:
        value = query()
        if satisfied(value):
            return value
        assert time.monotonic() < deadline, value
        time.sleep(0.02)


def inventory(admin):
    return {entry["name"]: entry for entry in operator(admin, "/api/plugins")["components"]}


def console(admin, args):
    return operator(admin, "/api/command", "plugins run " + args)["message"]


def limits(binary):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "rift.lua"
        shutil.copy(FIXTURE.with_name("jobs.wasm"), root / "jobs.wasm")
        guest = 'a = {path="jobs.wasm", restart="on-failure", restart_ms=200, restart_max_ms=4000}'
        for old, new, error in (
            ('"on-failure"', '"other"', "restart must be"),
            ("restart_ms=200", "restart_ms=5000", "must not exceed"),
            ("restart_ms=200", "restart_ms=0", "invalid component limit"),
            ("restart_ms=200", "timeout_ms=30001", "30 seconds"),
            ("restart_ms=200", "hot_reload=true, background=true", "hot_reload requires"),
            ("restart_ms=200", "network=true", "exact METHOD URL"),
            ("restart_ms=200", 'network={"GET http://example.org/"}', "loopback HTTP URL"),
            ("restart_ms=200", "ffi=true", "LuaJIT options require"),
        ):
            check(binary, path, config(25566, guest.replace(old, new)), error)
        guests = ", ".join(f'p{i}="jobs.wasm"' for i in range(32))
        check(binary, path, config(25566, guests + ', extra="jobs.wasm"'), "at most 32")
        original = config(25566, guests)
        check(binary, path, original)
        with running(binary, path) as (_, wait):
            admin = ready_operator(wait)
            assert len(inventory(admin)) == 32
            module = root / "jobs.wasm"
            module.write_bytes(module.read_bytes() + b"\x00\x04\x03new")
            path.write_text(original + "\n-- replace all workers")
            wait("reloaded configuration, revision 2")
            loaded = inventory(admin)
            assert len(loaded) == 32 and all(s["running"] and s["restarts"] == 1 for s in loaded.values())
    print("ok: 32 simultaneous plugin replacements and supervision option validation")


def listener_rollback(binary):
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        path = root / "rift.lua"
        guest = root / "guard.wasm"
        shutil.copy(FIXTURE, guest)
        store = root / ".rift-guard.store"
        backend = Backend("lobby")
        cleanup.callback(backend.close)
        original = config(backend.port, 'guard = {path="guard.wasm", version="1"}')
        path.write_text(original)
        _, wait = cleanup.enter_context(running(binary, path))
        admin = ready_operator(wait)
        previous = store.read_bytes()
        assert previous.endswith(b"\x00\x011")

        # A listener conflict must be detected before replacement init
        # publishes its counter or retires the running registrations.
        with socket.create_server(("127.0.0.1", 0)) as busy:
            address = busy.getsockname()
            candidate = original.replace('version="1"', 'version="2"').replace(
                'return {', 'return { metrics = "127.0.0.1:%d",' % address[1], 1)
            path.write_text(candidate)
            wait("cannot listen for metrics")
            assert console(admin, "greet old") == "old"
            assert store.read_bytes() == previous, "rejected settings committed plugin data"

        # Conversely a failed guest must release the prepared listener.
        guest.write_bytes(b"broken")
        path.write_text(candidate + "\n-- broken")
        wait("component linking failed")
        assert console(admin, "greet retained") == "retained"
        assert store.read_bytes() == previous

        def reusable():
            try:
                with socket.create_server(address):
                    return True
            except OSError:
                return False

        eventually(reusable, bool)
        guest.write_bytes(FIXTURE.read_bytes())
        path.write_text(candidate + "\n-- valid")
        wait("reloaded configuration, revision 2")
        assert console(admin, "greet new") == "new"
        assert store.read_bytes().endswith(b"\x00\x012")
        with socket.create_connection(address, timeout=3) as sock:
            sock.sendall(b"GET /metrics HTTP/1.1\r\nHost: localhost\r\n\r\n")
            with sock.makefile("rb") as response:
                assert b"200 OK" in response.readline()
    print("ok: listener reservations and private stores survive rejected plugin reloads")


def wasm(binary):
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        path = root / "rift.lua"
        backend = Backend("lobby")
        cleanup.callback(backend.close)
        guest = root / "guard.wasm"
        shutil.copy(FIXTURE, guest)
        shutil.copy(FIXTURE.with_name("jobs.wasm"), root / "jobs.wasm")
        http = serve(cleanup)
        host = f"127.0.0.1:{http.server_port}"
        entries = '''guard = {path="guard.wasm", restart="on-failure", restart_ms=350,
                      restart_max_ms=700, restart_reset_ms=60000, hot_reload=true, version="1.0", config_json="{}"}'''
        original = config(backend.port, entries)
        path.write_text(original)
        port, wait = cleanup.enter_context(running(binary, path))
        admin = ready_operator(wait)
        player = Player(port, "Steve", 774)
        cleanup.callback(player.close)
        assert b"Guard joined" in player.message() and b"Guard ready" in player.message()

        def state():
            return inventory(admin)["guard"]

        initial = state()
        detail = operator(admin, "/api/command", "plugins status guard")
        assert detail["hot_reload"] and "login" in detail["hooks"] and "wave" in detail["commands"]
        assert detail["capabilities"]["allow"] == ["*"] and not detail["capabilities"]["ffi"]
        assert initial["engine"] == "wasm" and initial["running"] and initial["restarts"] == 0
        assert initial["version"] == "1.0" and initial["restart"] == "on-failure"
        assert console(admin, "wave retained") == "retained"
        with_jobs = config(backend.port, entries.replace('config_json="{}"', 'config_json="true"')
                           + ', more={path="jobs.wasm",http=true,network={"GET http://%s/"}}' % host)
        path.write_text(with_jobs)
        wait("reloaded configuration, revision 2")
        assert set(inventory(admin)) == {"guard", "more"}
        assert state()["restarts"] == 0
        assert extension(admin, "more", "/work", b"off", 503) == "background worker unavailable"
        # No upstream connection for an ungranted request. Repeated use
        # of an approved route must yield to the proxy each time.
        for target, code in (("127.0.0.1:9", "0"), (host, "201"), (host, "201")):
            assert extension(admin, "more", "/fetch", target.encode()) == code
        assert http.requests == ["/", "/"]
        assert (root / ".rift-guard.store").read_bytes().endswith(b"\x00\x011")

        # A failed replacement leaves both existing processes in place.
        guest.write_bytes(b"broken")
        path.write_text(original + "\n-- invalid\n")
        wait("component linking failed")
        assert set(inventory(admin)) == {"guard", "more"}
        assert console(admin, "greet old") == "old"
        # Change the executable at the original path with a valid custom section.
        guest.write_bytes(FIXTURE.read_bytes() + b"\x00\x04\x03new")
        path.write_text(original + "\n-- replaced\n")
        wait("reloaded configuration, revision 3")
        assert set(inventory(admin)) == {"guard"}
        assert state()["restarts"] == 1
        assert (root / ".rift-guard.store").read_bytes().endswith(b"\x00\x012")
        player.command("greet")
        assert b"Guard here" in player.message()
        extension(admin, "more", "/work", expected=404)

        # A trap should quarantine only this worker. The second adjacent
        # crash doubles the delay and reaches the configured cap.
        for n, delay in enumerate((350, 700), 1):
            trap = Player(port, "TrapGuest", 774)
            try:
                assert trap.kicked
            finally:
                trap.close()
            failed = eventually(state, lambda s: s["retry_ms"] > 0)
            assert failed["retry_ms"] == delay and not failed["running"] and failed["last_error"]
            assert failed["failures"] >= n
            player.command("version")
            assert b"generation 1" in player.message()
            restored = eventually(state, lambda s: s["running"] and s["restarts"] == n + 1)
            assert restored["retry_ms"] == 0
            assert console(admin, "greet recovered") == "recovered"
        assert operator(admin, "/api/command", "plugins restart guard")["ok"]
        assert state()["restarts"] == 4
        logs = operator(admin, "/api/command", "plugins logs guard")["lines"]
        assert any("restart_requested" in line for line in logs) and any("failed" in line for line in logs)
        # A signing-policy change replaces even hot-reloadable workers.
        path.write_text(original.replace("listeners =", "authentication = {signed_chat = false}, listeners =", 1))
        wait("reloaded configuration, revision 4")
        assert state()["restarts"] == 5
        assert console(admin, "greet unsigned") == "unsigned"
        path.write_text(config(backend.port, ""))
        wait("reloaded configuration, revision 5")
        assert inventory(admin) == {} and "greet" not in operator(admin, "/api/plugins")["commands"]
        assert not backend.errors, backend.errors
    print("ok: Wasm settings reload, add, remove, byte replacement, rejected edits and bounded backoff")


class Responder(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.server.requests.append(self.path)
        self.send_response(201)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_POST(self):
        value = self.rfile.read(int(self.headers["Content-Length"]))
        assert self.path == "/hello?lang=en" and self.headers["X-Test"] == "yes"
        self.server.requests.append(value)
        self.send_response(201)
        self.send_header("Content-Length", str(len(value)))
        self.send_header("X-Reply", "visible")
        self.end_headers()
        self.wfile.write(value)


def serve(cleanup):
    http = ThreadingHTTPServer(("127.0.0.1", 0), Responder)
    http.requests = []
    cleanup.callback(http.server_close)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    cleanup.callback(http.shutdown)
    return http


PLUGIN = r'''
local name, cfg = ...
local players, store = require("rift.players"), require("rift.store")
local marker = require("marker")
assert(name == "demo" and rift.meta.name == name and rift.meta.plugin_version == "1.2")
assert(require("rift") == rift and os.getenv("RIFT_FIXTURE_LABEL") == "visible")
assert(not os.getenv("RIFT_ADMIN_TOKEN") and not os.getenv("HOME"))
assert(not pcall(require, "ffi") and not package.loadlib and package.cpath == "")
assert(not rift.meta.data_dir and not rift.meta.config_dir)
assert(not pcall(rift.permissions.set, "Steve", "a", true))
assert(rift.json.encode(rift.json.decode('[true,2,null,"x"]')) == '[true,2,null,"x"]')
assert(rift.json.decode('"\\ud83c\\udf3f"') == "🌿")
local boot = store.increment("demo", "count", 1)
store.set("demo", "bytes", "a\0b")
assert(store.get("demo", "bytes") == "a\0b")
assert(store.delete("demo", "bytes") and tostring(store.get("demo", "bytes")) == "nil")
assert(#store.list("demo", "cou") == 1)
local calls, messages, observed, dynamic = 0, 0, 0, nil
rift.on("event", function(ctx)
    if ctx.subject == "rift.events.players" then observed = observed + 1 end
end)
rift.on("join", function(p)
    local player = assert(players.get(p.name))
    assert(player.uuid == p.uuid and players.count() == 1 and players.names("st")[1] == "Steve")
    assert(players.visible(p.name, p.name))
    assert(rift.permissions.has(p.name, "guard.use") and p.has_permission("guard.use"))
    assert(rift.permissions.check(p.name, "guard.use", {server="lobby"}) == true)
    assert(rift.permissions.check(p.name, "absent.node") == nil)
    assert(rift.permissions.in_group(p.name, "default"))
    assert(type(rift.permissions.meta(p.name)) == "table")
    assert(type(rift.text.render({mini = "<green>Hello"})) == "table")
    assert(rift.text.plain({mini = "<bold>Hello"}) == "Hello")
    assert(players.message(p.uuid, {mini = "<green>Hello " .. p.name}))
end)
rift.subscribe("guard.ping", function(msg)
    assert(msg.payload == "from Lua")
    messages = messages + 1
end)
rift.command("greet", {aliases = {"hello"}, console = true, run = function(p)
    calls = calls + 1
    if p.args == "subscribe" then
        dynamic = rift.subscribe("guard.late", function(msg)
            assert(msg.payload == "late")
            messages = messages + 1
        end)
        return "listening"
    end
    if p.args == "publish" then
        return tostring(rift.publish("guard.late", "late"))
    end
    if p.args == "unsubscribe" then
        assert(rift.unsubscribe(dynamic) and not rift.unsubscribe(dynamic))
        return "unsubscribed"
    end
    if p.args == "lease" then
        local c = rift.cluster
        assert(c.is_leader() and not c.peer())
        local token = assert(c.lease("job", 500))
        assert(not c.renew("job", token + 1, 500))
        assert(c.renew("job", token, 1000))
        assert(c.release("job", token))
        assert(not c.release("job", token))
        return "leased"
    end
    if p.args == "remote" then
        local url = assert(cfg.url)
        assert(not pcall(rift.http.request, url))
        assert(not pcall(rift.http.request, url .. "/other", {method = "POST"}))
        assert(not pcall(rift.http.request, url, {method = "POST", headers = {Host = "bad"}}))
        local response = rift.http.request(url, {method = "POST", headers = {["X-Test"] = "yes"}, body = "Lua request"})
        assert(response.status == 201 and response.headers["x-reply"] == "visible")
        return response.body
    end
    if p.args == "logs" then
        for i = 1, 202 do print("entry " .. i) end
        return "logged"
    end
    if p.args == "fail" then error("protected callback") end
    return table.concat({marker, cfg.message, p.name, boot, calls}, " ")
end})
rift.on("http",function(ctx)
    return {json = {calls = calls, messages = messages, observed = observed, path = ctx.path, method = ctx.method}}
end)
rift.on("reload",function(next)
    if next.message == "deny" then return "settings refused" end
    cfg = next
end)
rift.after(40, function() print("one-shot timer") end)
local repeating = rift.every("peer", 100, {scope = "peer"}, function(t)
    assert(t.scope == "peer")
    print("peer timer")
end)
rift.after(250, function() assert(rift.cancel(repeating)) end)
rift.on("shutdown", function() print("shutting down demo") end)
'''


def luajit(binary):
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cfg = root / "rift.lua"
        plugin = root / "plugins" / "demo"
        (plugin / "lua").mkdir(parents=True)
        (plugin / "init.lua").write_text(PLUGIN)
        module = plugin / "lua" / "marker.lua"
        module.write_text('return "A"')
        os.environ["RIFT_FIXTURE_LABEL"] = "visible"
        backend = Backend("lobby")
        cleanup.callback(backend.close)
        http = serve(cleanup)
        url = f"http://127.0.0.1:{http.server_port}/hello?lang=en"
        entries = '''demo = {path="plugins/demo/init.lua", trusted=true, http=true, hot_reload=true, version="1.2",
            env={"RIFT_FIXTURE_LABEL"}, network={"POST %s"},
            config_json='{"message":"one","url":"%s"}'}''' % (url, url)
        original = config(backend.port, entries)
        check(binary, cfg, original.replace('trusted=true', 'trusted=false'), 'trusted=true')
        check(binary, cfg, original.replace('trusted=true', 'trusted=true, memory_limit_mb=1'), 'memory_limit_mb')
        check(binary, cfg, original.replace('plugins/demo/init.lua', 'plugins/demo/lua/marker.lua'),
              'expected a .wasm file')
        alias = plugin / "lua" / "alias.lua"
        try:
            alias.symlink_to(module)
        except OSError:
            pass
        else:
            check(binary, cfg, original, "invalid plugin tree")
            alias.unlink()
        check(binary, cfg, original)
        assert not list(root.glob(".rift-*.store")) and not http.requests
        port, wait = cleanup.enter_context(running(binary, cfg))
        admin = ready_operator(wait)
        wait("one-shot timer")
        wait("peer timer")
        assert inventory(admin)["demo"]["engine"] == "luajit"
        assert console(admin, "hello") == "A one CONSOLE 1 1"
        player = Player(port, "Steve", 774)
        cleanup.callback(player.close)
        assert b"Hello Steve" in player.message()
        player.command("greet")
        assert b"A one Steve 1 2" in player.message()
        player.command("ping")
        assert b"delivered 1" in player.message()
        observed = eventually(lambda: extension(admin, "demo", "/ctx"), lambda v: v["messages"] == 1)
        assert observed["observed"] >= 1 and observed["method"] == "GET" and observed["calls"] == 2, observed
        assert console(admin, "greet remote") == "Lua request" and http.requests == [b"Lua request"]
        cfg.write_text(original.replace('"one"', '"deny"'))
        wait("settings refused")
        assert console(admin, "greet") == "A one CONSOLE 1 4"
        updated = original.replace('"one"', '"two"')
        cfg.write_text(updated)
        wait("reloaded configuration, revision 2")
        assert console(admin, "greet") == "A two CONSOLE 1 5"
        module.write_text('error("candidate rejected")')
        cfg.write_text(updated + "\n-- invalid module")
        wait("candidate rejected")
        assert console(admin, "greet") == "A two CONSOLE 1 6"
        module.write_text('return "B"')
        cfg.write_text(updated + "\n-- replaced module")
        wait("reloaded configuration, revision 3")
        assert console(admin, "greet") == "B two CONSOLE 2 1"
        assert inventory(admin)["demo"]["restarts"] == 1
        assert console(admin, "greet lease") == "leased"
        operator(admin, "/api/command", "plugins run greet fail", 502)
        assert inventory(admin)["demo"]["running"]
        assert console(admin, "greet") == "B two CONSOLE 2 4"
        assert console(admin, "greet subscribe") == "listening"
        eventually(lambda: console(admin, "greet publish"), lambda value: value == "1")
        eventually(lambda: extension(admin, "demo", "/ctx"), lambda v: v["messages"] == 1)
        assert console(admin, "greet unsubscribe") == "unsubscribed"
        eventually(lambda: console(admin, "greet publish"), lambda value: value == "0")
        assert console(admin, "greet logs") == "logged"
        logs = operator(admin, "/api/command", "plugins logs demo")["lines"]
        assert len(logs) == 200 and logs[0].endswith("entry 3") and logs[-1].endswith("entry 202"), logs[:2]
        detail = operator(admin, "/api/command", "plugins status demo")
        assert detail["capabilities"]["network"] and detail["failures"] == 1, detail
        assert "protected callback" in detail["last_error"]
        assert not backend.errors, backend.errors
    print("ok: LuaJIT process, players, bus, timer, HTTP, exact network routes, store and code reload")


def native(binary):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        cfg = root / "rift.lua"
        plugin = root / "plugins" / "native"
        (plugin / "config").mkdir(parents=True)
        (plugin / "config" / "text").write_text("yes")
        native = ""
        if os.name == "posix" and shutil.which("cc"):
            # A Lua C module returning no values loads as true. It needs no
            # symbols from the executable, so no Lua development headers.
            subprocess.run(["cc", "-shared", "-fPIC", "-x", "c", "-", "-o", plugin / "probe.so"],
                           input=b"int luaopen_probe(void *state) { (void)state; return 0; }\n",
                           check=True)
            native = 'assert(require("probe") == true)'
        (plugin / "init.lua").write_text('''
            assert(not jit.status())
            assert(type(package.loadlib) == "function")
            local ffi = require("ffi")
            assert(ffi.sizeof("uint32_t") == 4)
            ffi.cdef("char *getenv(const char *name);")
            assert(ffi.C.getenv("RIFT_ADMIN_TOKEN") == nil)
            assert(rift.meta.data_dir:match("/data$"))
            local f = assert(io.open(rift.meta.config_dir .. "/text", "rb"))
            assert(f:read("*a") == "yes")
            f:close()
            assert(not pcall(rift.store.get, "foo", "bar"))
        ''' + native)
        settings = config(25566, '''
            native = {path="plugins/native/init.lua", trusted=true, ffi=true, native_modules=true, jit=false,
                      allow={"meta.data-dir","meta.config-dir"}}
        ''')
        check(binary, cfg, settings)
        check(binary, cfg, settings.replace('ffi=true', 'ffi=false'), 'ffi requires')
        check(binary, cfg, settings.replace('native_modules=true', 'native_modules=false'), 'assertion failed')
    print("ok: LuaJIT optional FFI, native modules, interpreter mode and private paths")


def background(binary):
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cfg = root / "rift.lua"
        plugin = root / "plugins" / "jobs"
        plugin.mkdir(parents=True)
        backend = Backend("lobby")
        cleanup.callback(backend.close)
        (plugin / "init.lua").write_text('''
            assert(not rift.background.is_worker())
            rift.command("work", function(ctx)
                local ticket = rift.defer()
                rift.background.run(ctx.args, function(data, err)
                    assert(rift.resolve(ticket, err and "failed work" or data))
                end)
            end)
        ''')
        (plugin / "worker.lua").write_text('''
            assert(rift.background.is_worker())
            rift.on("work", function(payload)
                if payload == "error" then error("expected failure") end
                if payload == "slow" then while true do end end
                assert(rift.text.plain({mini = "<bold>Hello"}) == "Hello")
                assert(rift.permissions.has("Steve", "guard.use"))
                local n = rift.store.increment("stats", "jobs", 1)
                return "worker " .. payload .. " " .. n
            end)
        ''')
        settings = config(backend.port, '''
            jobs = {path="plugins/jobs/init.lua", trusted=true, background=true,
                    restart="on-failure", restart_ms=150, deadlines={work=300}}
        ''')
        check(binary, cfg, settings)
        port, wait = cleanup.enter_context(running(binary, cfg))
        admin = ready_operator(wait)
        player = Player(port, "Steve", 774)
        cleanup.callback(player.close)
        for arg, expected in (("fast", b"worker fast 1"), ("error", b"failed work"), ("slow", b"failed work")):
            player.command("work " + arg)
            response = player.message()
            assert expected in response, (arg, response)
        eventually(lambda: inventory(admin)["jobs"], lambda s: s["restarts"] == 1 and s["worker_running"])
        player.command("work again")
        assert b"worker again 2" in player.message()
        assert not backend.errors, backend.errors
    print("ok: LuaJIT deferred results, background errors, deadline, automatic restart and shared store")


def policies(binary):
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cfg = root / "rift.lua"
        plugin = root / "plugins" / "policy"
        plugin.mkdir(parents=True)
        backend = Backend("lobby")
        cleanup.callback(backend.close)
        (plugin / "init.lua").write_text('''
            rift.on("login", function(ctx)
                if ctx.name == "Slow" then while true do end end
                error("protected login failure")
            end)
        ''')
        settings = config(backend.port, '''
            policy = {path="plugins/policy/init.lua", trusted=true,
                      on_timeout="continue", on_failure="continue", deadlines={login=120}}
        ''')
        for old, new, error in (
            ('login=120', 'join=50', "non-blocking"),
            ('login=120', 'login=10001', "invalid or duplicate"),
            ('login=120', 'http=60001', "invalid or duplicate"),
            ('login=120', 'before_transfer=100, ["before-transfer"]=500', "invalid or duplicate"),
            ('on_failure="continue"', 'on_failure="unsafe"', "expected continue or deny"),
        ):
            check(binary, cfg, settings.replace(old, new), error)
        check(binary, cfg, settings)
        port, wait = cleanup.enter_context(running(binary, cfg))
        admin = ready_operator(wait)
        for name in ("Other", "Slow", "After"):
            player = Player(port, name, 774)
            cleanup.callback(player.close)
            assert not player.kicked and player.where() == "lobby"
        state = eventually(lambda: inventory(admin)["policy"], lambda s: s["status"] == "failed")
        assert state["restarts"] == 0 and state["failures"] == 2 and "deadline" in state["last_error"], state
    print("ok: per-hook deadlines, failure and timeout decisions and protected Lua errors")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    binary = parser.parse_args().binary.resolve()
    os.environ["RIFT_ADMIN_TOKEN"] = secrets.token_hex(24)
    limits(binary)
    listener_rollback(binary)
    wasm(binary)
    if os.getenv("RIFT_LUAJIT") or shutil.which("luajit"):
        luajit(binary)
        native(binary)
        background(binary)
        policies(binary)
    else:
        print("skip: set RIFT_LUAJIT or install LuaJIT 2.1 to test the optional runtime")
