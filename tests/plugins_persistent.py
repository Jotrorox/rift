#!/usr/bin/env python3
"""Exercise persistent plugin supervision, replacement and the LuaJIT process."""

import argparse
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time

from command_choices import check_choices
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


def localized_catalogs(binary):
    from presentation_gyr import Lobby, Viewer, component, plain, read_varint
    import io

    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        path = root / "rift.lua"
        lobby = Lobby("lobby", -1)
        cleanup.callback(lobby.close)
        installed = []
        catalogs = []
        for name in ("redteam", "blueteam"):
            folder = root / "plugins" / name
            folder.mkdir(parents=True)
            catalog = folder / "messages.toml"
            catalogs.append(catalog)
            catalog.write_text(f'''[messages]
hello = "From {name}"
tagged = {{ text = "<team>Hi</team> <player>", styles = ["team"], args = ["player"] }}
[languages.de]
hello = "Von {name}"
''')
            (folder / "init.lua").write_text('''
                local name = ...
                local n = 0
                local t = rift.text
                rift.command(name, {console=true,run=function(p)
                    n=n+1
                    local item=t.message("hello")
                    if p.args=="qualified" then item=t.message(name..":hello") end
                    if p.args=="rich" then
                        item=t.message("tagged", {team={style="<green>"},player={text="Steve",color="gold"}})
                    end
                    if p.args=="mini" then item=t.mini("Hi <who>",{who="Steve"}) end
                    if p.args=="shared" then item=t.message("welcome",{who="Steve"}) end
                    if p.args=="script" then item=t.message("visits:hello") end
                    if p.args=="player" then return {message=item} end
                    if p.args=="menu" then
                        local list={}
                        for i=1,36 do list[i]={slot=i-1,item="paper",name=item,id="go",
                            payload={message="hello",data=string.rep("secret",580)}} end
                        assert(rift.players.menu(p.uuid,{id="cards",title=item,rows=4,slots=list}))
                        return true
                    end
                    return n.." "..t.plain(item,"de-DE")
                end})
                rift.on("menu",function(p)
                    if p.kind=="click" then
                        assert(p.payload.message=="hello" and #p.payload.data==3480)
                        assert(rift.players.message(p.uuid,t.message("hello")))
                    end
                end)
            ''')
            installed.append(f'{name}={{path="plugins/{name}/init.lua", trusted=true}}')
        original = config(lobby.port, ",".join(installed))
        for key, value in (("redteam:missing", "Typo"), ("blueteam:tagged", "<undeclared>")):
            check(binary, path, original.replace("components =", f'''
                text={{messages={{["{key}"]="{value}"}}}},
                components ='''), "invalid or duplicate text template")
        script = root / "plugins" / "visits"
        script.mkdir()
        (script / "init.lua").write_text("return true")
        (script / "messages.toml").write_text('[messages]\nhello="Scripted"\n')
        original = 'rift.plugin("visits")\n' + original
        check(binary, path, original)
        port, wait = cleanup.enter_context(running(binary, path))
        admin = ready_operator(wait)
        for name in ("redteam", "blueteam"):
            assert console(admin, name) == f"1 Von {name}"
            assert console(admin, name + " qualified") == f"2 Von {name}"
            assert console(admin, name + " rich") == "3 Hi Steve"
            assert console(admin, name + " mini") == "4 Hi Steve"
        path.write_text(original.replace("components =", '''
            text={messages={hello="Shared",welcome="Hi <who>!"},
                  languages={de={["redteam:hello"]="Overridden"}}},
            components ='''))
        wait("reloaded configuration, revision 2")
        assert console(admin, "redteam") == "5 Overridden"
        assert console(admin, "blueteam") == "5 Von blueteam"
        assert console(admin, "redteam shared") == "6 Hi Steve!"
        catalogs[1].write_text(catalogs[1].read_text().replace("Von blueteam", "Reloaded"))
        path.write_text(path.read_text() + "\n-- refresh catalog\n")
        wait("reloaded configuration, revision 3")
        assert console(admin, "blueteam") == "6 Reloaded"  # the guest stayed alive
        catalogs[1].write_text("[languages.de]\nmissing='No default'\n")
        path.write_text(path.read_text() + "\n-- reject bad catalog\n")
        wait("invalid component messages.toml")
        assert console(admin, "blueteam") == "7 Reloaded"
        assert console(admin, "redteam script") == "7 Scripted"

        with Viewer(port, 771, "Tester") as client:
            client.command("redteam player")
            assert plain(client.message()) == "Overridden"
            client.command("redteam menu")
            opened = io.BytesIO(client.expect(client.open_id))
            window = read_varint(opened)
            assert read_varint(opened) == 3 and plain(component(opened, 771)) == "Overridden"
            for _ in range(36):
                packet = io.BytesIO(client.expect(client.slot_id))
                assert read_varint(packet) == window
                version = read_varint(packet)
                raw = packet.read()
                assert b"Overridden" in raw and b"secret" not in raw
            client.expect(89)
            client.click(window, version)
            for _ in range(36):
                client.expect(client.slot_id)
            client.expect(89)
            assert plain(client.message()) == "Overridden"
        assert not lobby.errors, lobby.errors
    print("ok: plugin translations, typed arguments, atomic catalog reloads and large menu payloads")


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
            ("restart_ms=200", "timeout_ms=300001", "300 seconds"),
            ("restart_ms=200", "background={workers=17}", "workers must be"),
            ("restart_ms=200", "background={workers=0}", "workers must be"),
            ("restart_ms=200", "background={capacity=1025}", "capacity must be"),
            ("restart_ms=200", "background={capacity=0}", "capacity must be"),
            ("restart_ms=200", 'background={entry="../worker.lua"}', "invalid Lua worker"),
            ("restart_ms=200", 'background={entry="worker.lua"}', "requires a Lua plugin"),
            ("restart_ms=200", 'cluster="unknown"', "cluster must be"),
            ("restart_ms=200", 'filesystem={"relative"}', "absolute directory"),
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
        path.write_text(original.replace("listeners =", "authentication = {signed_chat = false, allow_offline_hooks=true}, listeners =", 1))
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


def serve(cleanup, handler=Responder):
    http = ThreadingHTTPServer(("127.0.0.1", 0), handler)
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
rift.after(250, function()
    assert(rift.cancel(repeating))
    print("timers stopped at boot " .. boot)
end)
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
        check(binary, cfg, original.replace('trusted=true', 'trusted=true, memory_limit_mb=-1'), 'memory_limit_mb')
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
        # A timer from the replacement worker could otherwise evict another
        # entry between writing the 202 messages and reading the log.
        wait("timers stopped at boot 2")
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


def wasi_host(binary):
    """Probe direct WASI descriptors and real loopback sockets from a component."""
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        mount = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cfg = root / "rift.lua"
        for name in ("host", "jobs"):
            shutil.copy(FIXTURE.with_name(name + ".wasm"), root / (name + ".wasm"))
        probe = root / "probe.txt"
        probe.write_bytes(b"X" * 1048577)
        server = serve(cleanup)
        upstream = f"127.0.0.1:{server.server_port}".encode()
        entries = '''
            host = {path="host.wasm", http=true, allow={}},
            fetch = {path="jobs.wasm", http=true}
        '''
        restricted = config(25566, entries)
        check(binary, cfg, restricted)
        with running(binary, cfg) as (_, wait):
            admin = ready_operator(wait)
            assert extension(admin, "host", "/file", b"ungranted") == "denied"
            assert extension(admin, "host", "/tcp", b"80") == "denied"
            assert extension(admin, "fetch", "/fetch", upstream) == "0"
            assert not server.requests and not (mount / "ungranted").exists()

        grants = 'filesystem={"host",%s},' % json.dumps(str(mount))
        enabled = restricted.replace("http=true", "http=true, network=true").replace("allow={}", grants + " allow={}")
        check(binary, cfg, enabled.replace(grants, 'filesystem={%s},' % json.dumps(str(root))), "absolute directory")
        check(binary, cfg, enabled.replace(grants, 'filesystem={"host","host"},'), "duplicate filesystem")
        report = check(binary, cfg, enabled)
        assert "live WASI files" in report and "unrestricted network" in report, report
        assert str(mount) not in report
        with running(binary, cfg) as (_, wait):
            admin = ready_operator(wait)
            caps = operator(admin, "/api/command", "plugins status host")["capabilities"]
            assert caps["host_filesystem"] and caps["unrestricted_network"]
            assert extension(admin, "host", "/file", b"capture.bin") == "ok"
            assert (mount / "capture.bin").read_bytes() == b"ping"
            assert extension(admin, "host", "/file", b"../capture.bin") == "denied"
            assert extension(admin, "host", "/file", b"/capture.bin") == "denied"
            try:
                (mount / "link").symlink_to(root, target_is_directory=True)
            except OSError:
                pass
            else:
                assert extension(admin, "host", "/file", b"link/probe.txt") == "denied"
            assert probe.read_bytes() == b"X" * 1048577
            # A second open reads current host bytes, even after activation.
            probe.write_bytes(b"Y" * 1048577)
            assert extension(admin, "host", "/file", b"changed") == "denied"
            assert not (mount / "changed").exists()
            # Numeric DNS lookup, stream and datagram I/O each use the host.
            with socket.create_server(("127.0.0.1", 0)) as tcp:
                tcp.settimeout(4)

                def stream_echo():
                    with tcp.accept()[0] as client:
                        client.settimeout(4)
                        assert client.makefile("rb").read(4) == b"ping"
                        client.sendall(b"pong")

                thread = threading.Thread(target=stream_echo, daemon=True)
                thread.start()
                assert extension(admin, "host", "/tcp", str(tcp.getsockname()[1]).encode()) == "ok"
                thread.join(5)
                assert not thread.is_alive()
            port = int(extension(admin, "host", "/srv", b""))
            with socket.create_connection(("127.0.0.1", port), timeout=4) as client:
                client.sendall(b"pong")
                assert extension(admin, "host", "/accept", b"") == "ok"
                assert client.makefile("rb").read(4) == b"ping"
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                udp.bind(("127.0.0.1", 0))
                udp.settimeout(4)

                def datagram_echo():
                    data, peer = udp.recvfrom(1024)
                    assert data == b"ping"
                    udp.sendto(b"pong", peer)

                thread = threading.Thread(target=datagram_echo, daemon=True)
                thread.start()
                assert extension(admin, "host", "/udp", str(udp.getsockname()[1]).encode()) == "ok"
                thread.join(5)
                assert not thread.is_alive()
            for _ in range(2):
                assert extension(admin, "fetch", "/fetch", upstream) == "201"
            assert server.requests == ["/", "/"]

        # Live /data uses the plugin's own data directory and can coexist
        # with ordinary metadata imports without creating a second mount.
        plugin_root = root / "plugins" / "host"
        plugin_root.mkdir(parents=True)
        probe.write_bytes(b"X" * 1048577)
        data = enabled.replace(grants, 'filesystem={"host","data"},').replace('allow={}', 'allow={"meta.data-dir"}')
        check(binary, cfg, data)
        with running(binary, cfg) as (_, wait):
            admin = ready_operator(wait)
            assert extension(admin, "host", "/file", b"save.bin") == "ok"
            assert (plugin_root / "data" / "save.bin").read_bytes() == b"ping"
    print("ok: explicit WASI host and data directories, read-only host, containment, DNS, HTTP, TCP and UDP")


def wasi_http_lifetime(binary):
    """Keep live WASI handles across callbacks while reclaiming dropped ones."""
    class Replies(Responder):
        def do_GET(self):
            self.server.requests.append(self.path)
            self.send_response(self.server.code)
            self.send_header("Content-Length", "32768")
            for i in range(6):
                self.send_header(f"X-Reply-{i}", "present")
            self.end_headers()
            self.wfile.write(b"x" * 32768)

    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cfg = root / "rift.lua"
        shutil.copy(FIXTURE.with_name("jobs.wasm"), root / "jobs.wasm")
        server = serve(cleanup, Replies)
        target = f"127.0.0.1:{server.server_port}"
        cfg.write_text(config(25566, '''
            exact = {path="jobs.wasm", http=true, restart="never", network={"GET http://%s/"}},
            unrestricted = {path="jobs.wasm", http=true, restart="never", network=true}
        ''' % target))
        _, wait = cleanup.enter_context(running(binary, cfg))
        admin = ready_operator(wait)
        for name in ("exact", "unrestricted"):
            server.requests.clear()
            # Abandon one request before polling. A second future stays
            # pending while later calls use the same permission.
            server.code = 207
            assert extension(admin, name, "/abort", target.encode()) == "1"
            assert extension(admin, name, "/begin", target.encode()) == "1"
            assert not server.requests
            assert extension(admin, name, "/saved", target.encode()) == "1"
            # Exceed the 1,024 message, 4,096 header and 16 MiB storage
            # limits cumulatively, keeping only two handles alive.
            server.code = 201
            for _ in range(520):
                assert extension(admin, name, "/fetch", target.encode()) == "201"
            assert extension(admin, name, "/check", b"") == "207"
            server.code = 202
            assert extension(admin, name, "/reply", b"") == "202"
            assert server.requests == ["/"] * 522
            assert inventory(admin)[name]["failures"] == 0
        assert extension(admin, "exact", "/fetch", b"127.0.0.1:9") == "0"
    print("ok: WASI HTTP storage reuse, overlapping requests, cancellation and retained responses")


def identity_gate(binary):
    """No implicit or named player registrations on unauthenticated listeners."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        cfg = root / "rift.lua"
        plugin = root / "plugins" / "filter"
        plugin.mkdir(parents=True)
        init = plugin / "init.lua"
        config = '''
          return {
            listeners = {public = "127.0.0.1:0"},
            admin = {listen = "127.0.0.1:0", token_env = "RIFT_ADMIN_TOKEN",
                     permissions = {"plugins","read","http","reload"}},
            backends = {lobby = "127.0.0.1:25566"},
            routes = {public = "lobby"},
            components = {filter = {path="plugins/filter/init.lua", trusted=true,
                                    restart="always", restart_ms=20}}
          }'''
        online = config.replace("listeners =", '''authentication={online_mode=true},
            forwarding={mode="bungeecord"}, listeners =''')
        warning = "persistent plugins require authentication.online_mode"
        for hook in ("login", "initial_server", "before_transfer", "command", "suggest",
                     "join", "after_transfer", "disconnect", "chat", "kick"):
            init.write_text(f'rift.on("{hook}", function() end)')
            reason = "hook " + hook.replace("_", "-") + " requires authentication.online_mode"
            assert warning in check(binary, cfg, config, reason)
        init.write_text('rift.command("checkplayer", function() end)')
        check(binary, cfg, config, "plugin commands require authentication.online_mode")
        init.write_text('return true')
        check(binary, cfg, config, "empty hook list")
        assert warning not in check(binary, cfg, online)
        shutil.copy(FIXTURE.with_name("host.wasm"), root / "host.wasm")
        wasm = config.replace('path="plugins/filter/init.lua", trusted=true', 'path="host.wasm", config_json="true"')
        check(binary, cfg, wasm, "empty hook list")

        # A failed replacement initializes once, even with restart=always.
        attempts = root / "attempts"
        init.write_text('''
            local _, settings = ...
            if settings.invalid then
                local f = assert(io.open(settings.invalid, "a"))
                f:write("x")
                f:close()
                rift.on("login", function() end)
            end
            rift.on("route", function() end)
            rift.on("status", function() end)
            rift.on("event", function() end)
            rift.on("message", function() end)
            rift.on("timer", function() end)
            rift.on("http", function() return "running" end)
        ''')
        safe = config.replace("trusted=true", "trusted=true, http=true")
        assert warning in check(binary, cfg, safe)
        strict = subprocess.run([binary, "check", "--strict", cfg], capture_output=True, text=True, timeout=10)
        assert strict.returncode == 0 and warning in strict.stderr, (strict.stdout, strict.stderr)
        with running(binary, cfg) as (_, wait):
            admin = ready_operator(wait)
            assert extension(admin, "filter", "/") == "running"
            bad = "config_json=[[%s]]," % json.dumps({"invalid": str(attempts)})
            cfg.write_text(safe.replace("trusted=true,", "trusted=true, " + bad))
            wait("hook login requires authentication.online_mode")
            # The worker logs the error before the proxy finishes rollback.
            # HTTP callbacks are unavailable until the reload completes.
            eventually(lambda: operator(admin, "/api/metrics.json")["samples"],
                       lambda samples: any(s["metric"] == "rift_reload_failures_total" and s["value"] == 1
                                           for s in samples))
            assert inventory(admin)["filter"]["restarts"] == 0
            assert extension(admin, "filter", "/") == "running"
            # Every allowed identity-policy change creates a fresh worker.
            cfg.write_text(safe.replace("listeners =", "authentication={allow_offline_hooks=true}, listeners ="))
            wait("reloaded configuration, revision 2")
            assert inventory(admin)["filter"]["restarts"] == 1
            cfg.write_text(safe)
            wait("reloaded configuration, revision 3")
            assert inventory(admin)["filter"]["restarts"] == 2
            assert attempts.read_text() == "x"
    print("ok: verified player registrations, implicit lists, offline-safe hooks, check warnings and reloads")


def mailbox(binary):
    """Saturate one observer queue while a second plugin and logins make progress."""
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cfg = root / "rift.lua"
        slow = root / "plugins" / "slow"
        sender = root / "plugins" / "sender"
        gate = slow / "data"
        gate.mkdir(parents=True)
        sender.mkdir()
        backend = Backend("lobby")
        cleanup.callback(backend.close)
        (slow / "init.lua").write_text(r'''
            local _, cfg = ...
            local received, failures, closed = 0, 0, false
            rift.subscribe("backlog.slow", function(msg)
                if msg.payload == "block" then
                    assert(io.open(cfg.gate .. "/blocked", "wb")):close()
                    repeat
                        local ready = io.open(cfg.gate .. "/go", "rb")
                        if ready then ready:close(); break end
                    until false
                    return
                end
                received = received + 1
                local padding = string.rep("x", received % 2 == 0 and 1500 or 0)
                if msg.payload ~= tostring(received) .. padding then failures = failures + 1 end
            end)
            rift.on("login", function(ctx)
                if ctx.name == "Backlog" then return {deny = "unexpected queued login"} end
            end)
            rift.command("openbox", function(ctx)
                assert(rift.players.menu(ctx.uuid, {id="backlog", type="hopper", title="Backlog",
                    state={marker="retained"}, slots={{slot=2, item="stone", id="pick"}}}))
                return true
            end)
            rift.on("menu", function(ctx)
                closed = ctx.kind == "close" and ctx.reason == "player" and
                    ctx.state.marker == "retained" and received == 1024
            end)
            rift.on("http", function(ctx)
                if ctx.path == "/stale" then failures = failures + 1 end
                return {json = {received = received, failures = failures, closed = closed}}
            end)
        ''')
        (sender / "init.lua").write_text(r'''
            local sent = 0
            rift.on("http", function(ctx)
                if ctx.path == "/start" then
                    assert(rift.publish("backlog.slow", "block") == 1)
                elseif ctx.path == "/send" then
                    for j = 1, 64 do
                        sent = sent + 1
                        local padding = string.rep("x", sent % 2 == 0 and 1500 or 0)
                        assert(rift.publish("backlog.slow", tostring(sent) .. padding) == 1)
                    end
                elseif ctx.path == "/overflow" then
                    assert(rift.publish("backlog.slow", "extra") == 1)
                end
                return {json = {sent = sent}}
            end)
        ''')
        cfg.write_text(config(backend.port, '''
            slow = {path="plugins/slow/init.lua", trusted=true, http=true, timeout_ms=30000,
                    on_timeout="continue", deadlines={http=150,login=10000}, config_json=[[%s]]},
            sender = {path="plugins/sender/init.lua", trusted=true, http=true, timeout_ms=10000}
        ''' % json.dumps({"gate": str(gate)})))
        port, wait = cleanup.enter_context(running(binary, cfg))
        admin = ready_operator(wait)

        def calls(hook, outcome):
            labels = {"plugin": "slow", "hook": hook, "outcome": outcome}
            samples = operator(admin, "/api/metrics.json")["samples"]
            return next((s["value"] for s in samples if s["metric"] == "rift_plugin_calls_total"
                         and s["labels"] == labels), 0)

        viewer = Player(port, "Viewer", 774)
        cleanup.callback(viewer.close)
        viewer.command("openbox")
        packet, data = viewer.client.receive()
        assert packet == 57 and b"Backlog" in data, (packet, data)
        window = data[0]
        for _ in range(5):
            assert viewer.client.receive()[0] == 20
        assert viewer.client.receive() == (94, b"\0")
        prior = inventory(admin)["slow"]["callbacks"]
        try:
            assert extension(admin, "sender", "/start")["sent"] == 0
            eventually((gate / "blocked").exists, bool)
            # A timed-out request must release its slot before the queue fills.
            extension(admin, "slow", "/stale", expected=503)
            for batch in range(1, 17):
                assert extension(admin, "sender", "/send")["sent"] == batch * 64
            eventually(lambda: calls("message", "queued"), lambda n: n == 1025)
            extension(admin, "sender", "/overflow")
            eventually(lambda: calls("message", "dropped"), lambda n: n == 1)
            # Menu closure must still arrive behind all earlier messages.
            viewer.client.send(18, bytes([window]))
            eventually(lambda: calls("menu", "queued"), lambda n: n == 1)
            extension(admin, "slow", "/full", expected=503)
            assert calls("http", "timeout") == 2
            # A full inbox applies on_timeout immediately, even for a
            # ten-second login budget. The sender's own mailbox is empty.
            player = Player(port, "Backlog", 774)
            cleanup.callback(player.close)
            assert not player.kicked and player.where() == "lobby"
            assert calls("login", "timeout") == 1
            assert extension(admin, "sender", "/alive") == {"sent": 1024}
        finally:
            (gate / "go").touch()
        eventually(lambda: inventory(admin)["slow"]["callbacks"], lambda n: n >= prior + 1026, timeout=15)
        assert extension(admin, "slow", "/progress") == {"received": 1024, "failures": 0, "closed": True}
        assert not backend.errors, backend.errors
    print("ok: 1024 pending calls per plugin, FIFO delivery, menu close, overload, cancellation and continued service")


def deferred_lifecycle(binary):
    """Keep 32 simultaneous tickets, check reload boundaries, and drain pending work."""
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cfg = root / "rift.lua"
        plugin = root / "plugins" / "tickets"
        plugin.mkdir(parents=True)
        lobby = Backend("lobby")
        cleanup.callback(lobby.close)
        games = Backend("games")
        cleanup.callback(games.close)
        (plugin / "init.lua").write_text(r'''
            local pending, joined, left, moved = {}, {}, {}, {}
            rift.on("join", function(ctx)
                joined[ctx.name] = ctx.server
            end)
            rift.on("disconnect", function(ctx)
                left[ctx.name] = ctx.reason
            end)
            rift.on("after_transfer", function(ctx)
                assert(ctx.previous_server == ctx.server)
                moved[ctx.name] = {ctx.server, ctx.target, ctx.reason, ctx.success}
            end)
            rift.command("holdmany", function(ctx)
                local ticket = rift.defer()
                assert(not pcall(rift.defer))
                pending[#pending + 1] = {ticket = ticket, name = ctx.name}
            end)
            rift.on("http", function(ctx)
                if ctx.path == "/release" then
                    for i = #pending, 1, -1 do
                        local p = pending[i]
                        assert(rift.resolve(p.ticket, "hello " .. p.name .. string.rep("x", 300)))
                        assert(not rift.resolve(p.ticket, "stale"))
                        pending[i] = nil
                    end
                elseif ctx.path == "/stale" then
                    assert(not rift.resolve(tonumber(ctx.body), "wrong generation"))
                end
                return {json = {waiting = #pending, joined = joined, left = left, moved = moved,
                    first = pending[1] and pending[1].ticket or 0}}
            end)
        ''')
        original = config(lobby.port, '''
            tickets = {path="plugins/tickets/init.lua", version="a", trusted=true,
                       http=true, deadlines={command=10000,http=5000}}
        ''').replace('backends = {', f'backends = {{games="127.0.0.1:{games.port}",')
        original = original.replace("return {", "return {shutdown_timeout_ms=200,", 1)
        cfg.write_text(original)
        port, wait = cleanup.enter_context(running(binary, cfg))
        admin = ready_operator(wait)

        def pending():
            return extension(admin, "tickets", "/progress")

        players = []
        for n in range(32):
            player = Player(port, f"Ticket{n}", 774)
            cleanup.callback(player.close)
            players.append(player)
            assert player.where() == "lobby"
        eventually(pending, lambda s: len(s["joined"]) == 32)
        assert all(server == "lobby" for server in pending()["joined"].values())
        for player in players:
            player.command("holdmany")
        state = eventually(pending, lambda s: s["waiting"] == 32)
        assert state["first"]
        cfg.write_text(original + "\n-- keep the same worker")
        wait("reloaded configuration, revision 2")
        assert pending()["waiting"] == 32
        assert extension(admin, "tickets", "/release")["waiting"] == 0
        for n, player in enumerate(players):
            assert f"hello Ticket{n}xxx".encode() in player.message()
        players[0].command("server games")
        players[0].moved()
        assert players[0].where() == "games"
        moved = eventually(pending, lambda s: "Ticket0" in s["moved"])
        assert moved["moved"]["Ticket0"] == ["lobby", "games", "command", True], moved
        players[0].close()
        left = eventually(pending, lambda s: "Ticket0" in s["left"])
        assert left["left"]["Ticket0"] == "session_closed", left
        players[1].command("holdmany")
        old = eventually(pending, lambda s: s["waiting"] == 1)["first"]
        cfg.write_text(original.replace('version="a"', 'version="b"'))
        wait("reloaded configuration, revision 3")
        assert b"could not run" in players[1].message()
        assert pending()["waiting"] == 0
        players[2].command("holdmany")
        fresh = eventually(pending, lambda s: s["waiting"] == 1)["first"]
        assert fresh != old
        assert extension(admin, "tickets", "/stale", str(old).encode())["waiting"] == 1
        if os.name == "posix":
            os.kill(wait.pid, signal.SIGTERM)
            assert wait.exit(timeout=5) == 0
        else:
            assert extension(admin, "tickets", "/release")["waiting"] == 0
            assert b"hello Ticket2" in players[2].message()
        assert not lobby.errors and not games.errors, (lobby.errors, games.errors)
    print("ok: concurrent deferred decisions, lifecycle snapshots, reload, stale generations and shutdown")


def deferred_failure(binary):
    """Retiring a worker on one deadline must fail its other unresolved calls."""
    from bench import handshake, login_start
    from minecraft import read_varint
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cfg = root / "rift.lua"
        plugin = root / "plugins" / "policy"
        plugin.mkdir(parents=True)
        backend = Backend("lobby")
        cleanup.callback(backend.close)
        (plugin / "init.lua").write_text('''
            local waiting = false
            rift.on("login", function(ctx)
                if ctx.name == "Waiting" then
                    rift.defer()
                    waiting = true
                end
            end)
            rift.on("http", function() return {json={waiting=waiting}} end)
            rift.command("broken", function(ctx)
                local ticket = rift.defer()
                if ctx.args == "resolved" then
                    assert(rift.resolve(ticket, "premature response" .. string.rep("x", 300)))
                end
                error("failed after deferring")
            end)
            rift.command("stall", function() while true do end end)
        ''')
        cfg.write_text(config(backend.port, '''
            policy = {path="plugins/policy/init.lua", trusted=true, http=true,
                      on_timeout="continue", on_failure="deny", deadlines={login=10000,command=200}}
        '''))
        port, wait = cleanup.enter_context(running(binary, cfg))
        admin = ready_operator(wait)
        player = Player(port, "Runner", 774)
        cleanup.callback(player.close)
        assert player.where() == "lobby"
        # A failed callback invalidates both open and tentatively resolved
        # tickets. Neither may publish success or use the timeout policy.
        for mode in ("resolved", "open"):
            player.command("broken " + mode)
            assert b"could not run" in player.message()
        assert inventory(admin)["policy"]["running"]
        sock = cleanup.enter_context(socket.create_connection(("127.0.0.1", port), timeout=3))
        sock.sendall(handshake(port) + login_start("Waiting"))
        eventually(lambda: extension(admin, "policy", "/progress"), lambda s: s["waiting"])
        player.command("stall")
        with sock.makefile("rb") as stream:
            packet = stream.read(read_varint(stream))
            assert packet[:1] == b"\x00" and b"could not check" in packet, packet
        assert player.where() == "lobby"
        calls = {(s["labels"]["hook"], s["labels"]["outcome"]): s["value"]
                 for s in operator(admin, "/api/metrics.json")["samples"]
                 if s["metric"] == "rift_plugin_calls_total" and s["labels"]["plugin"] == "policy"}
        assert calls["login", "error"] == 1 and calls["command", "timeout"] == 1, calls
        assert calls["command", "error"] == 2, calls
    print("ok: worker timeout and unrelated deferred failure use separate policies and counters")


def deferred_capacity(binary):
    """Stress the entire deferred ticket space without login backend resources."""
    from bench import handshake, login_start
    from minecraft import read_varint
    count = 4096
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cfg = root / "rift.lua"
        plugin = root / "plugins" / "tickets"
        plugin.mkdir(parents=True)
        (plugin / "init.lua").write_text(r'''
            local held, rejected = {}, 0
            rift.on("login", function(ctx)
                local ok, key = pcall(rift.defer)
                if ok then
                    held[#held + 1] = {ticket=key, name=ctx.name}
                    return
                end
                assert(key:match("too many deferred decisions"))
                rejected = rejected + 1
                return {deny = "deferred capacity"}
            end)
            rift.on("http", function(ctx)
                if ctx.path == "/release" then
                    -- The login deadline includes the time spent filling all
                    -- 4096 slots. Drain older batches first, out of order
                    -- within each batch, so the oldest login need not wait
                    -- for every other resolution round trip as well.
                    local total, batch = #held, 128
                    for first = 1, total, batch do
                        for i = math.min(first + batch - 1, total), first, -1 do
                            local entry = held[i]
                            if not rift.resolve(entry.ticket, {deny="released " .. entry.name .. "!"}) then
                                return {json={unresolved=entry.name, index=i}}
                            end
                            held[i] = nil
                        end
                    end
                end
                return {json={waiting=#held, rejected=rejected}}
            end)
        ''')
        cfg.write_text(config(25566, '''
            tickets = {path="plugins/tickets/init.lua", trusted=true,
                       http=true, deadlines={login=10000,http=10000}}
        ''').replace("return {", """return {shutdown_timeout_ms=100,login_rate_limit=false,
            limits={max_players=5000,max_connections=5000,max_connections_per_address=5000,
                    handshake_timeout_ms=30000},""", 1))
        port, wait = cleanup.enter_context(running(binary, cfg))
        admin = ready_operator(wait)
        start = time.monotonic()

        def counters():
            return extension(admin, "tickets", "/progress")

        def connect(n):
            sock = socket.create_connection(("127.0.0.1", port), timeout=3)
            cleanup.callback(sock.close)
            sock.sendall(handshake(port) + login_start(f"T{n}"))
            return sock

        def denial(sock):
            with sock.makefile("rb") as stream:
                return stream.read(read_varint(stream))

        readers = []
        for n in range(1, count + 1):
            readers.append(connect(n))
            if n % 128 == 0:
                eventually(counters, lambda s: s["waiting"] == n, timeout=3)
        print(f"filled {count} in {time.monotonic() - start:.2f} seconds")
        extra = connect(count + 1)
        assert b"deferred capacity" in denial(extra)
        assert counters() == {"waiting": count, "rejected": 1}
        released = extension(admin, "tickets", "/release")
        assert released == {"waiting": 0, "rejected": 1}, released
        for n, reader in enumerate(readers, 1):
            reply = denial(reader)
            assert f"released T{n}!".encode() in reply, (n, reply)
    print("ok: 4096 simultaneous real deferred logins, overflow and out-of-order delivery by player")


def worker_pool(binary):
    """Fill 1,024 waiting slots behind 16 simultaneous active jobs."""
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cfg = root / "rift.lua"
        plugin = root / "plugins" / "pool"
        gate = plugin / "data"
        gate.mkdir(parents=True)
        (plugin / "jobs").mkdir()
        backend = Backend("lobby")
        cleanup.callback(backend.close)
        (plugin / "init.lua").write_text(r'''
            local finished, failed, full = 0, 0, false
            local big = string.rep("\0\255", 2 * 1024 * 1024)
            rift.on("http", function(ctx)
                if ctx.path == "/prime" or ctx.path == "/batch" then
                    local first, last = 1, 16
                    if ctx.path == "/batch" then first, last = 17, 1040 end
                    for i = first, last do
                        local value = tostring(i)
                        local id = rift.background.run(value, function(data)
                            if data ~= value then failed = failed + 1 end
                            finished = finished + 1
                        end)
                        assert(id == i)
                    end
                    if ctx.path == "/batch" then
                        assert(tonumber(rift.store.get("test", "started")) == 16)
                        local ok, err = pcall(rift.background.run, "extra")
                        assert(not ok and err:find("queue is full"))
                    end
                elseif ctx.path == "/large" then
                    assert(not pcall(rift.background.run, big .. "X"))
                    rift.background.run(big, function(data) full = (data == big) end)
                    rift.background.run("oversized", function(data, err)
                        if data == nil and err:find("exceeds 4 MiB") then failed = failed + 1 end
                    end)
                elseif ctx.path == "/error" then
                    error("intentional pool test")
                end
                return {json = {finished=finished, failed=failed, full=full}}
            end)
        ''')
        (plugin / "jobs" / "echo.lua").write_text(r'''
            local _, cfg = ...
            assert(rift.background.is_worker())
            rift.on("work", function(data)
                if data == "oversized" then return string.rep("x", 4194305) end
                if #data <= 2 and tonumber(data) <= 16 then
                    assert(rift.store.increment("test", "started", 1) <= 16)
                    assert(io.open(cfg.gate .. "/started-" .. data, "wb")):close()
                    repeat
                        local ready = io.open(cfg.gate .. "/go", "rb")
                        if ready then ready:close(); break end
                    until false
                end
                return data
            end)
        ''')
        entry = '''
            pool = {path="plugins/pool/init.lua", trusted=true, http=true,
                    cluster="aware", background={workers=16, entry="jobs/echo.lua"},
                    deadlines={http=30000,work=30000}, config_json=[[%s]]}
        ''' % json.dumps({"gate": str(gate)})
        cfg.write_text(config(backend.port, entry))
        _, wait = cleanup.enter_context(running(binary, cfg))
        admin = ready_operator(wait)
        status = inventory(admin)["pool"]
        assert status["workers_running"] == status["workers"] == 16 and status["job_capacity"] == 1024, status
        assert not status["cluster_warning"]
        try:
            assert extension(admin, "pool", "/prime")["finished"] == 0
            eventually(lambda: len(list(gate.glob("started-*"))), lambda n: n == 16)
            assert extension(admin, "pool", "/batch")["finished"] == 0
            assert inventory(admin)["pool"]["jobs_pending"] == 1040
            assert extension(admin, "pool", "/progress")["finished"] == 0
        finally:
            (gate / "go").touch()

        def progress():
            return extension(admin, "pool", "/progress")

        assert eventually(progress, lambda s: s["finished"] == 1040, timeout=15)["failed"] == 0
        extension(admin, "pool", "/large")
        done = eventually(progress, lambda s: s["full"] and s["failed"] == 1)
        assert done["finished"] == 1040
        extension(admin, "pool", "/error", expected=502)
        assert operator(admin, "/api/command", "plugins restart pool")["ok"]
        samples = operator(admin, "/api/metrics.json")["samples"]

        def metric(name, **labels):
            return next(s["value"] for s in samples if s["metric"] == "rift_plugin_" + name and
                        s["labels"] == {"plugin": "pool", **labels})

        assert metric("up") == 1 and metric("restarts_total") == 1
        assert metric("calls_total", hook="http", outcome="error") == 1
        assert metric("calls_total", hook="work", outcome="ok") == 1041
        assert metric("calls_total", hook="work", outcome="error") == 1
        assert metric("call_seconds_bucket", hook="work", le="+Inf") == 1042
        assert metric("call_seconds_count", hook="work") == 1042
        assert metric("call_seconds_sum", hook="work") > 0
    print("ok: 16 active workers and 1024 queued jobs, 4 MiB LuaJIT binary round trip, worker entry and plugin metrics")


def worker_recovery(binary):
    """Retain waiting work while the only worker is automatically restarting."""
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        cfg = root / "rift.lua"
        plugin = root / "plugins" / "recover"
        plugin.mkdir(parents=True)
        (plugin / "init.lua").write_text('''
            local results = {}
            rift.on("http", function(ctx)
                if ctx.path == "/queue" then
                    results = {}
                    for _, value in ipairs({"stall", "first", "second"}) do
                        rift.background.run(value, function(data, err)
                            results[#results+1] = err and "failed" or data
                        end)
                    end
                end
                return {json = {count = #results, results = results}}
            end)
        ''')
        (plugin / "worker.lua").write_text('''
            local _, cfg = ...
            if io.open(cfg.marker, "rb") then error("worker initialization refused") end
            rift.on("work", function(data)
                if data == "stall" then while true do end end
                return data
            end)
        ''')
        marker = root / "refuse-init"
        cfg.write_text(config(25566, '''
            recover = {path="plugins/recover/init.lua", trusted=true, http=true, background=true,
                       restart="on-failure", restart_ms=150, deadlines={work=300}, config_json=[[%s]]}
        ''' % json.dumps({"marker": str(marker)})))
        _, wait = cleanup.enter_context(running(binary, cfg))
        admin = ready_operator(wait)

        def batch(expected):
            extension(admin, "recover", "/queue")
            state = eventually(lambda: extension(admin, "recover", "/progress"), lambda s: s["count"] == 3)
            assert state["results"] == expected, state
            info = inventory(admin)["recover"]
            assert info["jobs_pending"] == 0, info
            return info

        info = batch(["failed", "first", "second"])
        assert info["worker_running"] and info["restarts"] == 1 and info["job_errors"] == 1, info
        # The next restart fails to initialize. Once no worker can
        # recover, every still-pending job must receive an error.
        marker.touch()
        info = batch(["failed", "failed", "failed"])
        assert not info["worker_running"] and info["restarts"] == 2 and info["job_errors"] == 4, info
    print("ok: automatic worker recovery preserves accepted jobs in order")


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
            local _, settings = ...
            if io.open(settings.marker, "rb") then error("worker initialization refused") end
            rift.on("work", function(payload)
                if payload == "error" then error("expected failure") end
                if payload == "slow" then while true do end end
                assert(rift.text.plain({mini = "<bold>Hello"}) == "Hello")
                assert(rift.permissions.has("Steve", "guard.use"))
                local n = rift.store.increment("stats", "jobs", 1)
                return "worker " .. payload .. " " .. n
            end)
        ''')
        marker = root / "refuse-init"
        settings = config(backend.port, '''
            jobs = {path="plugins/jobs/init.lua", trusted=true, background=true,
                    restart="on-failure", restart_ms=150, deadlines={work=300},
                    config_json=[[%s]]}
        ''' % json.dumps({"marker": str(marker)}))
        report = check(binary, cfg, settings)
        assert "trusted LuaJIT, ordinary OS access" in report and "background workers=1, capacity=1024" in report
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
        # A failed initialization stops on-failure retries. The primary is
        # still available for an operator restart after the setup is fixed.
        marker.touch()
        player.command("work slow")
        assert b"failed work" in player.message()
        stopped = eventually(lambda: inventory(admin)["jobs"],
                             lambda s: s["restarts"] == 2 and "initialization refused" in (s["last_error"] or ""))
        assert stopped["running"] and not stopped["worker_running"], stopped
        marker.unlink()
        assert operator(admin, "/api/command", "plugins restart jobs")["ok"]
        player.command("work recovered")
        assert b"worker recovered 3" in player.message()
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
    parser.add_argument("--deferred-capacity", action="store_true", help="run the 4096-ticket capacity test only")
    args = parser.parse_args()
    binary = args.binary.resolve()
    os.environ["RIFT_ADMIN_TOKEN"] = secrets.token_hex(24)
    if args.deferred_capacity:
        deferred_capacity(binary)
        raise SystemExit(0)
    limits(binary)
    listener_rollback(binary)
    wasm(binary)
    wasi_host(binary)
    wasi_http_lifetime(binary)
    if binary.with_name("rift-luajit" + binary.suffix).is_file() or os.getenv("RIFT_LUAJIT") or shutil.which("luajit"):
        identity_gate(binary)
        luajit(binary)
        check_choices(binary, plugin=True)
        localized_catalogs(binary)
        native(binary)
        background(binary)
        worker_recovery(binary)
        worker_pool(binary)
        mailbox(binary)
        deferred_lifecycle(binary)
        deferred_failure(binary)
        policies(binary)
    else:
        print("skip: set RIFT_LUAJIT or install LuaJIT 2.1 to test the optional runtime")
