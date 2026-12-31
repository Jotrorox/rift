"""Exercise Lua storage, schedules and HTTP using a real Rift and a local HTTP server."""

import argparse
import os
import secrets
import sqlite3
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from script_gyr import check, running


def source(body="", options=""):
    return body + """
return {
    authentication = {allow_offline_hooks=true},
    listeners = { entry = "127.0.0.1:0" },
    backends = { lobby = "127.0.0.1:25566" },
    routes = { entry = "lobby" },
    """ + options + """
}
"""


def validate(binary, path):
    options = 'storage = { path = "visits.state" },'
    text = check(binary, path, source("""
        assert(require("rift.store") == rift.store)
        assert(require("rift.cluster") == rift.cluster)
        assert(require("rift.http") == rift.http)
        assert(not pcall(rift.store.get, "stats", "visits"))
        assert(not pcall(rift.store.delete, "stats", "visits"))
        assert(not pcall(rift.store.set, "stats", "visits", "1"))
        assert(not pcall(rift.http.request, "service", {}, function() end))
        assert(not pcall(rift.cluster.lease, "startup", 500, function() end))
        rift.every("test", 100, function() print("must not run") end)
    """, options))
    assert "must not run" not in text
    assert not list(path.parent.glob("visits.state*"))
    check(binary, path, source(options="""
        storage = { quota = { entries = 1048576, bytes = 1073741824,
                              plugins = { example = { entries = 1048576, bytes = 1073741824 } } } },
    """))
    for entry, why in (
        ('storage = { path = "missing/file" }', "existing directory"),
        ('storage = { path = "visits.state", database = true }', "instance database"),
        ('storage = { database = true }', "instance database"),
        ('storage = { quota = { entries = 0 } }', "quota out of range"),
        ('storage = { quota = { bytes = 1073741825 } }', "quota out of range"),
        ('storage = { quota = { entries = 1048577 } }', "quota out of range"),
        ('storage = { quota = { plugins = true } }', "plugins must be a table"),
        ('storage = { quota = { plugins = { BAD = {} } } }', "invalid plugin quota name"),
        ('storage = { quota = { plugins = { demo = { bytes = 0 } } } }', "quota out of range"),
        ('storage = { quota = { plugins = { demo = { x = 1 } } } }', "unknown plugin quota"),
        ('storage = { quota = { size = 1 } }', "unknown storage quota"),
        ('jobs = { foo = { scope = "node", every_ms = 100, run = function() end } }', "job scope"),
        ('jobs = { foo = { every_ms = 99, run = function() end } }', "job every_ms"),
        ('jobs = { foo = { every_ms = 100 } }', "expected a timer callback"),
        ('jobs = { foo = { every_ms = 100, fn = function() end } }', "unknown job option"),
        ('jobs = { ["bad name"] = { every_ms = 200, run = function() end } }', "invalid job name"),
        ('integrations = true', "integrations must map"),
    ):
        check(binary, path, source(options=entry), why)
    check(binary, path, source('rift.every("repeat", 100, function() end)',
                               'jobs = { ["repeat"] = { every_ms = 5000, run = function() end } }'),
          "duplicate job name")
    for url in ("ftp://user.example/x", "http://name:pass@localhost/private", "http://x:0",
                "http://x/a?query", "http://x/a#anchor", "http://x/../y",
                "http://x/%2e%2e/y", "http://x//y", "http://x/a%5cb", "http://x/%252f"):
        check(binary, path, source(options=f'integrations = {{ api = {{ url = "{url}" }} }}'),
              "invalid HTTP integration")
    for config, why in (
        ('timeout_ms = 0', "timeout_ms"),
        ('timeout_ms = 5001', "timeout_ms"),
        ('headers_env = {Authorization = "RIFT_NO_SUCH_TEST_TOKEN"}', "environment variable"),
        ('headers = {Authorization = "value"}, headers_env = {authorization = "OTHER"}', "duplicate"),
        ('headers = {Host = "another-host"}', "restricted"),
        (r'headers = {bad = "a\r\nOther: b"}', "invalid"),
        ('follow_redirects = true', "unknown HTTP integration option"),
        ('ca = "missing.pem"', "integration ca must name"),
    ):
        entry = 'integrations = { api = { url = "http://127.0.0.1:8080/v1/", ' + config + ' } }'
        check(binary, path, source(options=entry), why)
    assert not list(path.parent.glob("visits.state*"))
    print("ok: strict setup validation, configuration has no storage or HTTP side effects")


SEED = r'''
local s = require("rift.store")
local c = require("rift.cluster")
rift.every("seed", 100, function(ctx)
    assert(ctx.job == "seed" and ctx.leader and ctx.scope == "cluster" and ctx.term == 0)
    assert(c.is_leader() and not c.peer() and not ctx.peer)
    assert(rift.cancel(ctx.id))
    assert(s.get("a", "missing") == nil and not s.delete("a", "missing"))
    assert(not pcall(s.get, "rift.internal", "x") and not pcall(s.set, "plugin.one", "x", "data"))
    assert(not pcall(s.get, "", "x") and not pcall(s.get, "scope", ""))
    assert(not pcall(s.get, string.rep("a", 129), "x") and not pcall(s.get, "ns", "\255"))
    assert(not pcall(s.set, "scope", "key", string.rep("a", 65537)))
    s.set("b", "prefix", "b")
    s.set("a", "prefix", "a")
    s.set("a", "prefix-longer", "c")
    s.set("a", "pre", "d")
    s.set("a", "other", "")
    assert(not pcall(s.set, "z", "extra", "too many entries"))
    assert(s.get("a", "other") == "" and s.get("z", "extra") == nil)
    assert(s.delete("a", "prefix-longer"))
    assert(s.get("a", "pre") == "d" and s.get("b", "prefix") == "b" and s.get("a", "prefix") == "a")
    assert(s.delete("a", "other") and s.delete("b", "prefix"))
    assert(s.increment("visits", "player", -1) == -1)
    assert(s.increment("visits", "player", 2) == 1)
    assert(not pcall(s.increment, "visits", "player", 1.5))
    assert(not pcall(s.increment, "a", "prefix", 2))
    s.set("exact", "counter", "9007199254740991")
    assert(not pcall(s.increment, "exact", "counter", 1))
    assert(s.get("exact", "counter") == "9007199254740991")
    assert(s.increment("exact", "counter", -1) == 9007199254740990)
    s.set("exact", "counter", "-9007199254740991")
    assert(not pcall(s.increment, "exact", "counter", -1))
    assert(s.get("exact", "counter") == "-9007199254740991")
    s.set("bin", "☃", string.rep("\0\255", 32768))
    assert(not pcall(s.set, "a", "pre", string.rep("x", 256)))
    assert(s.get("a", "pre") == "d")
    assert(s.get("bin", "☃") == string.rep("\0\255", 32768))
    print("seed complete")
end)
rift.every("local_tick", 100, {scope = "peer"}, function(ctx)
    assert(ctx.job == "local_tick" and ctx.scope == "peer")
    assert(rift.cancel(ctx.id))
    print("peer tick")
end)
'''

RESTORED = r'''
local s = rift.store
rift.after(10, function()
    assert(s.get("bin", "☃") == string.rep("\0\255", 32768))
    assert(s.get("exact", "counter") == "-9007199254740991")
    assert(s.get("a", "pre") == "d" and s.get("a", "prefix") == "a")
    print("visits", s.increment("visits", "player", 1))
end)
'''


def leases(binary, path):
    path.write_text(source("""
        local c = require("rift.cluster")
        local function noop() end
        local function exercise()
            assert(not pcall(c.lease, "bad name", 100, noop))
            assert(not pcall(c.lease, "a", 99, noop))
            assert(not pcall(c.lease, "a", 3600001, noop))
            assert(not pcall(c.lease, "a", 100, "bad"))
            assert(not pcall(c.renew, "a", 0, 100, noop))
            assert(not pcall(c.release, "a", -1, noop))
            local ticket, queued
            ticket = c.lease("sweep", 2000, function(r)
                assert(r.id == ticket and r.name == "sweep" and r.ok and not r.error)
                assert(r.token > 0 and r.remaining_ms > 0 and r.remaining_ms <= 2000)
                c.lease("sweep", 2000, function(again)
                    assert(queued and again.ok and again.token == r.token)
                    c.renew("sweep", r.token, 150, function(short)
                        assert(short.ok and short.token == r.token and short.remaining_ms <= 150)
                        rift.after(300, function()
                            c.renew("sweep", r.token, 2000, function(expired)
                                assert(not expired.ok and expired.error == "denied")
                                c.lease("sweep", 2000, function(fresh)
                                    assert(fresh.ok and fresh.token > r.token)
                                    c.release("sweep", r.token, function(stale)
                                        assert(not stale.ok and stale.error == "denied")
                                        c.release("sweep", fresh.token, function(released)
                                            assert(released.ok and not released.remaining_ms)
                                            print("released")
                                        end)
                                    end)
                                end)
                            end)
                        end)
                    end)
                end)
            end)
            for i = 1,15 do c.lease("queued_" .. i, 1000, function() queued = true end) end
            assert(not pcall(c.lease, "overflow", 1000, noop))
        end
        rift.after(10, exercise)
    """))
    with running(binary, path) as (_, wait):
        wait("released")
    print("ok: lease validation, queue limit, renewal, expiry, fencing and release")


def storage(binary, path):
    state = path.parent / "visits.state"
    setting = 'storage = { path = "visits.state", quota = { entries = 5, bytes = 65700 } },'
    path.write_text(source(SEED, setting))
    with running(binary, path) as (_, wait):
        wait("peer tick")
        wait("seed complete")
        original = state.read_bytes()
        if os.name == "posix":
            assert state.stat().st_mode & 0o077 == 0
        # A second controller must not be able to publish over the owner's data.
        rival = subprocess.run([binary, "--config", path], capture_output=True, timeout=6, check=False)
        assert rival.returncode == 1 and b"cannot exclusively lock" in rival.stderr, rival.stderr
        path.write_text(source(RESTORED, setting.replace("65700", "65800")))
        wait("changing storage needs a restart")
        assert state.read_bytes() == original
        path.write_text(source(RESTORED, setting))
        wait(r"visits\s+2")
        # A failed publication must leave the value visible in the VM unchanged.
        hidden = state.with_suffix(".before")
        state.replace(hidden)
        state.mkdir()
        path.write_text(source("""
            rift.after(10, function()
                assert(not pcall(rift.store.increment, "visits", "player", 1))
                assert(rift.store.get("visits", "player") == "2")
                print("failed commit rolled back")
            end)
        """, setting))
        wait("failed commit rolled back")
        state.rmdir()
        hidden.replace(state)
        path.write_text(source(RESTORED, setting))
        wait(r"visits\s+3")
    with running(binary, path) as (_, wait):
        wait(r"visits\s+4")
    # Existing rows may be read, shrunk and deleted above a newly lowered limit.
    path.write_text(source("""
        rift.after(10, function()
            local s = rift.store
            assert(s.get("visits", "player") == "4")
            assert(not pcall(s.set, "visits", "player", "55"))
            assert(not pcall(s.set, "new", "row", "x"))
            s.set("visits", "player", "5")
            s.set("bin", "☃", "a")
            assert(s.delete("exact", "counter") and s.delete("a", "pre"))
            assert(s.delete("a", "prefix") and s.delete("bin", "☃"))
            print("shrunk")
        end)
    """, setting.replace("65700", "25").replace("entries = 5", "entries = 1")))
    with running(binary, path) as (_, wait):
        wait("shrunk")
    raw = state.read_bytes()
    for data in (b"", b"bad-contents", raw[:-1], raw[:7] + bytes([raw[7] ^ 1]) + raw[8:]):
        state.write_bytes(data)
        check(binary, path, source(options=setting), "corrupt storage.path")
        assert state.read_bytes() == data
    path.write_text(source('rift.after(10, function() print("memory", rift.store.increment("x", "y", 1)) end)'))
    for _ in range(2):
        with running(binary, path) as (_, wait):
            wait(r"memory\s+1")
            path.write_text(path.read_text() + "\n")
            wait(r"memory\s+2")
    print("ok: named jobs, binary state, atomic counters, failed writes, quotas, locking, reload and restart")


def sql_store(binary, path):
    options = '''
        database = { backend = "sqlite", file = "counter.sqlite3" },
        storage = { database = true, quota = { entries = 5, bytes = 65700 } },
    '''
    db = path.parent / "counter.sqlite3"
    check(binary, path, source(SEED, options))
    assert not db.exists()
    with running(binary, path) as (_, wait):
        wait("seed complete")
        path.write_text(source(RESTORED, options))
        wait(r"visits\s+2")
    assert db.is_file()
    check(binary, path, source(RESTORED, options))
    with running(binary, path) as (_, wait):
        wait(r"visits\s+3")
    db_conn = sqlite3.connect(db)
    try:
        with db_conn:
            assert db_conn.execute("UPDATE rift_state SET payload = 'invalid' WHERE slot = 3").rowcount == 1
        check(binary, path, source(RESTORED, options), "corrupt Lua database storage")
        assert db_conn.execute("SELECT payload FROM rift_state WHERE slot = 3").fetchone() == ("invalid",)
    finally:
        db_conn.close()
    print("ok: SQLite keeps Lua counters and 64 KiB binary values through reload and restart")


class Service(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def respond(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.calls.append((self.command, self.path, self.headers, body))
        route = self.path.split("?", 1)[0].split("/")[-1]
        if route == "stall":
            self.server.gate.wait(5)
        if route == "slow":
            time.sleep(0.7)
        if route == "chunked":
            self.wfile.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                             b"2\r\nAB\r\n3\r\nCDE\r\n0\r\nX-End: yes\r\n\r\n")
            return
        if route == "truncated":
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 42\r\n\r\ntruncated")
            return
        if route == "large":
            body = b"x" * 65537
        if route == "largehead":
            body = b"no"
        self.send_response({"echo": 201, "redirect": 302, "forbidden": 403}.get(route, 200))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Reply", "from-server")
        if route == "redirect":
            self.send_header("Location", "/outside")
        if route == "largehead":
            self.send_header("X-Large", "x" * 8192)
        if route == "many":
            for i in range(33):
                self.send_header(f"Header-{i}", "test")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def serve(self):
        try:
            self.respond()
        except (BrokenPipeError, ConnectionResetError):
            pass  # The client closes its connection on timeout and oversized replies.

    do_GET = do_POST = do_DELETE = do_PATCH = do_PUT = do_HEAD = do_OPTIONS = serve


@contextmanager
def service(tls_context=None):
    with ThreadingHTTPServer(("127.0.0.1", 0), Service) as server:
        if tls_context:
            server.socket = tls_context.wrap_socket(server.socket, server_side=True)
        server.calls = []
        server.gate = threading.Event()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.gate.set()
            server.shutdown()
            thread.join(2)


def integrations(server):
    url = f"http://127.0.0.1:{server.server_port}/v1"
    return f"""
    integrations = {{
        primary = {{ url = "{url}", timeout_ms = 4000,
            headers = {{ ["X-Default"] = "default", Accept = "text/plain" }},
            headers_env = {{ Authorization = "RIFT_HOST_TEST_SECRET" }},
        }},
        fast = {{ url = "{url}/", timeout_ms = 200 }},
    }},
    """


REQUESTS = r'''
local http = require("rift.http")
rift.http("counter", function() return "incoming also registered" end)
local function rejected(opts)
    assert(not pcall(http.request, "primary", opts, function() end))
end
rift.after(20, function()
    assert(not pcall(http.request, "unknown", {}, function() end))
    assert(not pcall(http.request, "primary", {}))
    for _, path in ipairs({"/", "../escape", "./x", "x/../y", "//example", "http://other",
                           "%2e%2e/y", "x%2Fy", "%5c", "%252F", "x%0d", "x#f", "a\\b",
                           "a%xx", "a%", "a b", "a\nZ", "a//b", "..;x/y"}) do rejected({path=path}) end
    for _, name in ipairs({"Host", "Content-Length", "TRANSFER-ENCODING", "Connection", "Upgrade", "x:y"}) do
       rejected({headers = {[name] = "x"}})
    end
    rejected({headers = {A="1", a="2"}})
    rejected({headers = {["X-Unsafe"] = "a\r\nFake: yes"}})
    rejected({headers = {Huge=string.rep("x", 8192)}})
    rejected({body=string.rep("a",65537)})
    rejected({method="CONNECT"})
    rejected({url="https://other.invalid"})
    local data = string.rep("\0\255",32768)
    local ticket
    ticket = http.request("primary", {
        method="POST", path="echo?q=a%20b", headers={["x-default"]="override"}, body=data,
    }, function(r)
        assert(r.id == ticket and r.status == 201 and not r.error)
        assert(r.headers["x-reply"] == "from-server" and r.body == data)
        rift.store.set("http","result",r.body)
        print("echo complete")
    end)
    assert(ticket > 0)
    local function expect(path, status, failure, method)
        http.request(path == "slow" and "fast" or "primary", {path=path,method=method},function(r)
            assert(r.status == status and r.error == failure, path .. " " .. tostring(r.error))
            if path == "redirect" then assert(r.headers.location == "/outside") end
            if path == "chunked" then assert(r.body == "ABCDE") end
            print("reply-" .. path)
        end)
    end
    expect("slow", 0, "timeout")
    expect("redirect", 302)
    expect("forbidden", 403, nil, "DELETE")
    expect("chunked", 200, nil, "PATCH")
    expect("large", 0, "HTTP response too large")
    expect("truncated", 0, "invalid or incomplete HTTP response")
    expect("largehead", 0, "HTTP response too large")
    expect("many", 0, "HTTP response too large")
    expect("head", 200, nil, "HEAD")
    expect("put", 200, nil, "PUT")
    expect("options", 200, nil, "OPTIONS")
end)
'''


def requests(binary, path):
    secret = "Bearer " + secrets.token_hex(24)
    with service() as server, patch.dict(os.environ, RIFT_HOST_TEST_SECRET=secret):
        config = source(REQUESTS, integrations(server))
        check(binary, path, config)
        assert not server.calls
        with running(binary, path) as (_, wait):
            wait("echo complete")
            for endpoint in ("slow", "redirect", "forbidden", "chunked", "large", "truncated",
                             "largehead", "many", "head", "put", "options"):
                wait("reply-" + endpoint + r"\b")
        assert secret not in (path.parent / "log").read_text()
        assert len(server.calls) == 12, server.calls
        assert all(url.startswith("/v1/") for _, url, _, _ in server.calls), server.calls
        echo = next(call for call in server.calls if call[0] == "POST")
        assert echo[1] == "/v1/echo?q=a%20b"
        assert echo[2]["Authorization"] == secret and echo[2]["Accept"] == "text/plain"
        assert echo[2].get_all("X-Default") == ["override"]
        assert echo[2]["Host"] == f"127.0.0.1:{server.server_port}"
        assert echo[3] == b"\0\xff" * 32768
    print("ok: HTTP allowlist, environment headers, binary bodies, methods, redirects, framing and deadlines")


def queue_and_reload(binary, path):
    with service() as server, patch.dict(os.environ, RIFT_HOST_TEST_SECRET="test"):
        path.write_text(source("""
            local ticks = 0
            rift.every(20, function() ticks = ticks + 1 end)
            rift.after(10, function()
                for i = 1,2 do
                    rift.http.request("primary", {path="stall"}, function(r) print("STALE") end)
                end
                local completed = 0
                for i = 1,14 do
                    rift.http.request("fast", {path="expired"}, function(r)
                        assert(r.status == 0 and r.error == "timeout")
                        completed = completed + 1
                        if completed == 14 then assert(ticks > 0) print("queue expired") end
                    end)
                end
                assert(not pcall(rift.http.request, "primary", function() end))
                print("saturated")
            end)
        """, integrations(server)))
        with running(binary, path) as (_, wait):
            wait("saturated")
            wait("queue expired")
            assert len(server.calls) == 2, server.calls
            path.write_text(source("""
                rift.after(10, function()
                    rift.http.request("primary", function(r)
                        assert(r.status == 200 and not r.error)
                        print("fresh")
                    end)
                end)
            """, integrations(server).replace("/v1", "/v2")))
            wait("reloaded configuration")
            server.gate.set()
            wait("fresh")
            assert "STALE" not in (path.parent / "log").read_text()
            assert [v[1] for v in server.calls] == ["/v1/stall", "/v1/stall", "/v2/"]
    print("ok: bounded asynchronous workers, deadlines while queued, reload cancellation and fresh settings")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    binary = parser.parse_args().binary.resolve()
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "rift.lua"
        validate(binary, path)
        leases(binary, path)
        storage(binary, path)
        sql_store(binary, path)
        requests(binary, path)
        queue_and_reload(binary, path)


if __name__ == "__main__":
    main()
