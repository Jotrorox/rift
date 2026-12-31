#!/usr/bin/env python3
"""Exercise the Gyr proxy's real operator listeners, CLI, HTTP and live edits."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import time

from minecraft import concurrent_action
from prometheus import parse_metrics

ADMIN, WEB, OBSERVER, ROTATED = (secrets.token_hex(32) for _ in range(4))
EXECUTOR, HTTP, SUPERVISOR = (secrets.token_hex(32) for _ in range(3))
VARIABLES = {
    "RIFT_ADMIN_TOKEN": ADMIN, "RIFT_WEB_TOKEN": WEB, "RIFT_VIEWER": OBSERVER,
    "RIFT_VIEWER_NEXT": ROTATED, "RIFT_EXECUTOR": EXECUTOR, "RIFT_HTTP": HTTP,
    "RIFT_SUPERVISOR": SUPERVISOR,
}


def configuration(lobby=25566, games=25567, extra=""):
    return f"""return {{
  authentication = {{allow_offline_hooks = true}},
  listeners = {{ public = "127.0.0.1:0" }},
  backends = {{ lobby = "127.0.0.1:{lobby}", games = "127.0.0.1:{games}" }},
  routes = {{ public = "lobby" }},
  admin = {{ listen = "127.0.0.1:0" }},
  web = {{
    listen = "127.0.0.1:0", token_env = "RIFT_WEB_TOKEN",
    operators = {{ viewer = {{ token_env = "RIFT_VIEWER", permissions = {{ "read" }} }} }},
    {extra}
  }},
  status = {{ listen = "127.0.0.1:0", metrics = true }},
}}
"""


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


class Proxy:
    def __init__(self, binary, root, source, tls=None):
        self.binary = binary
        self.root = root
        self.source = source
        self.path = root / "rift.lua"
        self.tls = tls
        self.log = root / "run.log"
        self.ports = {}

    def start(self, *, creationflags=0):
        self.path.write_text(self.source)
        with self.log.open("wb") as stream:
            self.child = subprocess.Popen(
                [self.binary, "--config", self.path], cwd=self.root, env=os.environ | VARIABLES,
                stderr=stream, stdout=stream, creationflags=creationflags,
            )
        deadline = time.monotonic() + 10
        while True:
            text = self.log.read_text()
            for service, port in re.findall(r"rift: (admin|web|status|metrics|listening) on 127\.0\.0\.1:(\d+)", text):
                self.ports[service] = int(port)
            if {"admin", "web", "status", "listening"} <= self.ports.keys():
                # Binding the listeners precedes managed startup. Extension
                # callbacks intentionally return 503 until startup completes.
                # Some fixtures start with no healthy backend, so wait only
                # for the startup phase, not for admission to open.
                if self.http("/api/status", ADMIN, service="admin")["admission"] != "startup":
                    return
            assert self.child.poll() is None and time.monotonic() < deadline, text
            time.sleep(.025)

    def cli(self, *args, success=True, env=None, raw=False):
        result = subprocess.run(
            [self.binary, "admin", "--address", f"127.0.0.1:{self.ports['admin']}", *args],
            env=os.environ | VARIABLES | (env or {}), capture_output=True, timeout=10, text=True,
        )
        assert (result.returncode == 0) == success, (args, result.stderr, result.stdout)
        if not success:
            assert ADMIN not in result.stderr
            return result.stderr
        return result.stdout if raw else json.loads(result.stdout)

    def http(self, route, token=WEB, *, service="web", method="GET", body=None, headers=None, expected=200, timeout=5):
        if service == "web" and self.tls:
            conn = http.client.HTTPSConnection("127.0.0.1", self.ports[service], timeout=timeout, context=self.tls)
        else:
            conn = http.client.HTTPConnection("127.0.0.1", self.ports[service], timeout=timeout)
        with contextlib.closing(conn):
            fields = {} if token is None else {"Authorization": "Bearer " + token}
            if isinstance(body, str):
                body = body.encode()
            conn.request(method, route, body=body, headers=fields | (headers or {}))
            response = conn.getresponse()
            data = response.read()
            assert response.status == expected, (method, route, response.status, data[:256])
            assert response.getheader("X-Content-Type-Options") == "nosniff"
            assert response.getheader("Cache-Control") == "no-store"
            if route == "/" and expected == 200:
                assert "frame-ancestors 'none'" in response.getheader("Content-Security-Policy")
                # Safari and Firefox send a null origin on POST under no-referrer.
                assert response.getheader("Referrer-Policy") == "same-origin"
            if expected == 204:
                assert not data and not response.getheader("Content-Length")
                assert not response.getheader("Transfer-Encoding")
            if method == "HEAD":
                assert not data
                return int(response.getheader("Content-Length"))
            if data and response.getheader("Content-Type").startswith("application/json"):
                return json.loads(data)
            return data.decode()

    def command(self, line, token=WEB, expected=200):
        return self.http("/api/command", token, method="POST", body=line, expected=expected)

    def metrics(self, **labels):
        samples = self.http("/api/metrics.json")["samples"]
        return {s["metric"]: s["value"] for s in samples if s["labels"] == labels}

    def save(self, source, tag, *, expected=200):
        return self.http("/api/config", method="PUT", body=source,
                         headers={"If-Match": f'"{tag}"'}, expected=expected)


@contextlib.contextmanager
def run(binary, root, source, tls=None):
    proxy = Proxy(binary, root, source, tls)
    try:
        proxy.start()
        yield proxy
    finally:
        if proxy.child.poll() is None:
            proxy.child.terminate()
            try:
                proxy.child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proxy.child.kill()
                proxy.child.wait()
        if proxy.child.returncode:
            raise AssertionError(proxy.log.read_text())


def validation(binary, root):
    source = configuration()
    invalid = [
        source.replace('admin = { listen = "127.0.0.1:0"', 'admin = { listen = "0.0.0.0:0"'),
        source.replace('listen = "127.0.0.1:0", token_env', 'listen = "0.0.0.0:0", token_env'),
        source.replace('"read"', '"unsupported"'),
        source.replace('"RIFT_VIEWER"', '"RIFT_WEB_TOKEN"'),
        source.replace('"RIFT_VIEWER"', '"RIFT_MISSING_TEST_VALUE"'),
        source.replace("permissions =", "permissons ="),
        source.replace("metrics = true", 'metrics = "no"'),
        source.replace("operators =", "token = 'inline', operators ="),
        source.replace("127.0.0.1:0", "127.0.0.1:8686"),
        source.replace("status = { listen = \"127.0.0.1:0\"", 'metrics = "127.0.0.1:8675", status = { listen = "0.0.0.0:8675"'),
    ]
    path = root / "invalid.lua"
    for text in invalid:
        path.write_text(text)
        result = subprocess.run([binary, "check", path], capture_output=True,
                                env=os.environ | VARIABLES, timeout=10, text=True)
        assert result.returncode == 1, (text, result.stderr)
        assert WEB not in result.stderr
    path.write_text(source)
    for token in ("", "a" * 31, "a" * 1025, "a" * 64 + " ", "s" * 31 + "\n"):
        result = subprocess.run([binary, "check", path], capture_output=True,
                                env=os.environ | VARIABLES | {"RIFT_VIEWER": token}, timeout=10)
        assert result.returncode == 1 and b"RIFT_VIEWER" in result.stderr
    result = subprocess.run([binary, "admin", "--address", "192.0.2.1:9091", "status"],
                            capture_output=True, env=os.environ | VARIABLES, timeout=5)
    assert result.returncode == 2 and b"loopback" in result.stderr


def access(p):
    for bad in (None, ADMIN, "a" * 64):
        p.http("/api/status", bad, expected=401)
    p.http("/api/status", WEB, service="admin", expected=401)
    p.http("/api/status", service="status", expected=404)
    p.http("/api/command", service="status", method="POST", body="shutdown", expected=405)
    p.http("/api/status", headers={"Origin": "https://other.invalid"}, expected=403)
    p.http("/api/status", headers={"Origin": "null"}, expected=403)
    p.http("/api/status", headers={"Sec-Fetch-Site": "cross-site"}, expected=403)
    p.http("/api/status", headers={"Host": "other.invalid"}, expected=403)
    p.http("/api/status", headers={"Origin": f"http://127.0.0.1:{p.ports['web']}"})
    p.http("/api/status", method="POST", expected=405)
    p.http("/api/missing", expected=404)
    p.http("/api/config", OBSERVER, expected=403)
    p.http("/api/cluster/players?offset=0&limit=1", OBSERVER, expected=403)
    p.http("/api/command", OBSERVER, method="POST", body="cluster players 0 1", expected=403)
    assert p.http("/api/cluster/players?limit=1") == []
    p.http("/api/history", OBSERVER, expected=403)
    p.http("/api/history/", expected=404)
    p.http("/api/audit", OBSERVER, expected=403)
    p.http("/api/perms", OBSERVER, expected=403)
    p.http("/api/backups", OBSERVER, expected=403)
    p.http("/api/backups/lobby", OBSERVER, expected=403)
    p.http("/api/config", OBSERVER, method="PUT", body="return {}", expected=403)
    p.command("maintenance on", OBSERVER, expected=403)
    p.command("reload", OBSERVER, expected=403)
    p.command("perms listgroups", OBSERVER, expected=403)
    p.command("plugins restart missing", OBSERVER, expected=403)
    p.command("plugins restart missing", expected=404)
    p.command("plugins restart", expected=400)
    p.command("plugins run missing", OBSERVER, expected=403)
    p.command("plugins run missing", expected=404)
    p.http("/api/plugins/missing/", OBSERVER, expected=403)
    p.http("/api/plugins/missing/", expected=404)
    p.http("/api/plugins/missing/", None, expected=401)
    p.http("/api/plugins/missing/", None, service="status", expected=404)
    p.command("backup lobby", OBSERVER, expected=403)
    p.command("backups", OBSERVER, expected=403)
    p.command("restore lobby latest", OBSERVER, expected=403)
    p.command("config", OBSERVER, expected=403)
    p.command("shutdown", OBSERVER, expected=403)
    p.command("drain lobby on\nshutdown", expected=400)
    p.command(b"bad\xff", expected=400)
    p.command(b" " * 8193, expected=413)
    assert p.http("/api/access", OBSERVER) == {"name": "viewer", "permissions": ["read"]}
    assert p.http("/api/access", ADMIN, service="admin")["name"] == "admin"
    assert p.http("/api/status", OBSERVER)["maintenance"] is False
    assert "error" in p.command("kick Nobody private-test-reason", expected=404)
    assert "error" in p.command("transfer Nobody lobby", expected=404)
    p.cli("status", success=False, env={"RIFT_ADMIN_TOKEN": ""})
    p.cli("status", success=False, env={"RIFT_ADMIN_TOKEN": WEB})
    p.cli("status", success=False, env={"RIFT_ADMIN_TOKEN": "a" * 1025})
    with contextlib.ExitStack() as stack:
        # A partial request must not prevent valid control traffic.
        for _ in range(3):
            s = stack.enter_context(socket.create_connection(("127.0.0.1", p.ports["web"])))
            s.sendall(b"GET /api/status HTTP/1.1\r\n")
        assert p.http("/api/status")["backends_total"] == 2


def services(p):
    assert "Operator console" in p.http("/", None)
    script = p.http("/app.js", None)
    assert "Bearer " in script and WEB not in script
    assert p.http("/app.js", None, method="HEAD") == len(script.encode())
    assert "Network status" in p.http("/", None, service="status")
    p.http("/app.js", None, service="status", expected=404)
    p.http("/", None, service="admin", expected=404)
    public = p.http("/status", None, service="status")
    assert public["ready"] and public["players_online"] == 0 and public["backends_available"] == 2
    assert p.http("/ready", None, service="status") == {"ready": True}
    assert not {"players", "listeners", "backends", "admission", "players_reserved", "connection_limit"} & public.keys()
    assert public["health_checks_enabled"] is False
    assert "Health unknown" in p.http("/badge.svg", None, service="status")
    state = p.cli("status")
    assert state["health_checks_enabled"] is False and all(row["healthy"] is None for row in state["backends"])
    assert "rift_players_active 0" in p.http("/metrics", None, service="status")
    assert "rift_players_active 0" in p.http("/api/metrics")
    assert "rift_players_active 0" in p.command("metrics")
    samples = p.http("/api/metrics.json", OBSERVER)["samples"]
    assert {"metric": "rift_config_revision", "labels": {}, "value": 1} in samples
    assert {"metric": "rift_backend_healthy", "labels": {"backend": "lobby"}, "value": 1} in samples
    assert all(isinstance(s["value"], int) for s in samples)
    # Both interfaces use the same source, with the same labels and counts.
    def series(row):
        labels = ",".join(key + "=" + json.dumps(value) for key, value in row["labels"].items())
        return row["metric"] + ("{" + labels + "}" if labels else "")
    cli_samples = p.cli("metrics", "json")["samples"]
    series_keys = [series(row) for row in samples]
    assert series_keys == [series(row) for row in cli_samples]
    assert series_keys == [line.rsplit(" ", 1)[0] for line in p.http("/api/metrics").splitlines()
                            if line and not line.startswith("#")]
    assert not p.http("/api/backups")["enabled"]
    assert not p.cli("backups")["enabled"]
    state = p.cli("status")
    assert state["generation"] == 1 and len(state["backends"]) == 2
    assert state["admission"] == "open" and state["players_reserved"] == 0
    assert state["listeners"][0]["address"] == f"127.0.0.1:{p.ports['listening']}"
    assert "servers" in p.http("/api/servers")
    assert "groups" in p.http("/api/perms")
    assert p.http("/api/plugins", OBSERVER)["components"] == []
    assert "players" in p.http("/api/players")
    assert p.command("maintenance on")["ok"]
    assert p.cli("status")["maintenance"]
    assert p.http("/api/status")["admission"] == "maintenance"
    assert p.http("/ready", None, service="status", expected=503) == {"ready": False}
    assert "Maintenance" in p.http("/badge.svg", None, service="status")
    assert p.cli("maintenance", "off")["ok"]
    assert p.cli("drain", "games", "on")["ok"]
    assert p.http("/status", None, service="status")["backends_available"] == 1
    assert p.command("drain lobby on")["ok"]
    assert p.http("/api/status")["admission"] == "no_backend"
    assert not p.http("/ready", None, service="status", expected=503)["ready"]
    assert p.command("drain lobby off")["ok"]
    assert p.http("/ready", None, service="status")["ready"]
    assert {"metric": "rift_backend_draining", "labels": {"backend": "games"},
            "value": 1} in p.http("/api/metrics.json")["samples"]
    assert p.command("drain games off")["ok"]
    p.command("drain unknown off", expected=404)
    assert p.http("/status", None, service="status")["backends_available"] == 2
    events = p.http("/api/audit")["events"]
    assert any(e["action"] == "maintenance" and e["status"] == 403 for e in events)
    assert all(v not in json.dumps(events) for v in [WEB, ADMIN, OBSERVER, "private-test-reason"])


def edits(p):
    active = p.cli("config")
    rev = digest(p.source)
    assert active == {"source": p.source, "revision": rev}
    changed = p.source.replace('permissions = { "read" }', 'permissions = { "read", "maintenance" }')
    changed += "-- äü Network maintenance\n"
    text = p.root / "candidate.lua"
    text.write_text(changed)
    assert not p.cli("config", "validate", text)["applied"]
    assert p.cli("status")["generation"] == 1
    assert p.path.read_text() == p.source
    p.command("maintenance on", OBSERVER, expected=403)
    p.save("return { broken, ", rev, expected=400)
    with socket.create_server(("127.0.0.1", 0)) as blocked:
        rejected = p.save(p.source.replace('status = { listen = "127.0.0.1:0"',
                                          'status = { listen = "127.0.0.1:%s"' % blocked.getsockname()[1]),
                          rev, expected=400)
        assert "cannot listen for status" in rejected["error"], rejected
    assert p.path.read_text() == p.source
    assert [row["revision"] for row in p.http("/api/history")["revisions"]] == [rev]
    p.http("/api/config", method="PUT", body=changed, expected=412)
    p.http("/api/config/validate", method="POST", body=p.source.ljust(262144))
    p.http("/api/config/validate", method="POST", body=p.source.ljust(262145), expected=413)
    counters = p.metrics()
    assert counters["rift_reloads_total"] == 0
    assert counters["rift_reload_failures_total"] == 2
    status = p.save(changed, rev)
    assert status == {"revision": digest(changed), "generation": 2, "applied": True}
    assert p.path.read_text() == changed and p.command("maintenance on", OBSERVER)["ok"]
    p.save("return false", rev, expected=412)
    assert [row["revision"] for row in p.http("/api/history")["revisions"]] == [digest(changed), rev]
    assert p.http("/api/history/" + rev) == active
    p.http("/api/history/../../rift.lua", expected=404)
    assert p.cli("config", "rollback", rev, digest(changed))["applied"]
    assert p.http("/api/config") == active
    p.command("maintenance on", OBSERVER, expected=403)
    assert p.cli("config", "save", text, rev)["revision"] == digest(changed)
    p.path.write_text("invalid lua }")
    p.cli("reload", success=False)
    assert p.http("/api/status")["generation"] == 4
    p.path.write_text(p.source)
    assert p.command("reload")["ok"]
    assert p.http("/api/status")["generation"] == 5
    counters = p.metrics()
    assert counters["rift_config_revision"] == 5
    assert counters["rift_reloads_total"] == 4
    assert counters["rift_reload_failures_total"] == 3
    p.command("maintenance on", OBSERVER, expected=403)
    return digest(changed)


def records(binary, root):
    root.mkdir()
    initial = configuration()
    store = root / "rift.lua.records"
    with run(binary, root, initial) as p:
        # An ephemeral port is a real listener once bound. Both literal and
        # named targets must be checked against the live address on reload.
        for host in ("127.0.0.1", "localhost"):
            loop = f"{host}:{p.ports['listening']}"
            p.save(initial.replace("127.0.0.1:25566", loop), digest(initial), expected=400)
        assert p.path.read_text() == initial
        # Two editors start at the same revision. Only one can win.
        def save(index):
            candidate = initial + f"-- competing edit {index}\n"
            conn = http.client.HTTPConnection("127.0.0.1", p.ports["web"], timeout=5)
            with contextlib.closing(conn):
                conn.request("PUT", "/api/config", body=candidate.encode(),
                             headers={"If-Match": f'"{digest(initial)}"', "Authorization": "Bearer " + WEB})
                response = conn.getresponse()
                response.read()
                return response.status

        with ThreadPoolExecutor(2) as pool:
            results = sorted(pool.map(save, [1, 2]))
        assert results[0] == 200 and results[1] in (409, 412), results
        assert p.cli("status")["generation"] == 2
        source = p.path.read_text()
        # Changing a file in the archive invalidates both preview and restore.
        prior = digest(initial)
        archive = store / (prior + ".lua")
        archive.write_text(initial + "-- unexpected change\n")
        p.http("/api/history/" + prior, expected=409)
        p.http("/api/config/rollback", method="POST", body=prior,
               headers={"If-Match": f'"{digest(source)}"'}, expected=409)
        assert p.path.read_text() == source
        archive.write_text(initial)
        revisions = [digest(source)]
        for i in range(66):
            source = initial + f"-- archive test {i}\n"
            assert p.save(source, revisions[-1])["applied"]
            revisions.append(digest(source))
        rows = p.http("/api/history")["revisions"]
        assert [row["revision"] for row in rows] == revisions[-64:][::-1]
        assert {file.stem for file in store.glob("*.lua")} == set(revisions[-64:])
        if os.name == "posix":
            assert store.stat().st_mode & 0o077 == 0
            assert all(f.stat().st_mode & 0o077 == 0 for f in store.glob("*"))
        with (store / "audit.jsonl").open("ab") as audit:
            audit.write(b"\n" * 1048576)
        assert p.command("maintenance off")["ok"]
        assert (store / "audit.previous.jsonl").stat().st_size >= 1048576
        assert [e["action"] for e in p.http("/api/audit")["events"]] == ["maintenance"]
    with run(binary, root, source) as p:
        assert {row["revision"] for row in p.cli("history")["revisions"]} == set(revisions[-64:])
        assert p.cli("config", "rollback", revisions[-2], digest(source))["applied"]


def host_edits(binary, root):
    root.mkdir()
    initial = configuration()
    second = initial + "-- deployed by file\n"
    bad = "return { broken ="
    first_id, second_id = digest(initial), digest(second)
    with run(binary, root, initial) as p:
        # A missing archive can be reconstructed from the running source
        # even though the file on disk has already been replaced.
        archive = root / "rift.lua.records" / (first_id + ".lua")
        assert archive.read_text() == initial
        archive.unlink()
        p.path.write_text(second)
        assert p.http("/api/config") == {"source": initial, "revision": first_id, "disk_revision": second_id}
        p.save(initial, first_id, expected=412)
        assert p.path.read_text() == second
        assert p.command("reload")["ok"]
        assert archive.read_text() == initial
        assert p.command("reload")["ok"]
        assert p.cli("config") == {"source": second, "revision": second_id}
        assert [row["revision"] for row in p.cli("history")["revisions"]] == [second_id, first_id]
        assert p.http("/api/history/" + first_id)["source"] == initial
    with run(binary, root, second) as p:
        p.path.write_text(bad)
        p.cli("reload", success=False)
        rejected = p.http("/api/config")
        assert rejected == {"source": second, "revision": second_id, "disk_revision": digest(bad)}
        p.http("/api/history/" + digest(bad), expected=404)
        p.save(initial, second_id, expected=412)
        assert p.path.read_text() == bad
        assert p.cli("config", "rollback", first_id, rejected["disk_revision"])["applied"]
        assert p.path.read_text() == initial and p.cli("config")["source"] == initial
        assert [row["revision"] for row in p.cli("history")["revisions"]] == [first_id, second_id]
        p.path.unlink()
        assert p.cli("config") == {"source": initial, "revision": first_id, "disk_revision": None}
        p.save(second, first_id, expected=503)
    print("ok: file reload history, conflict detection, active source and rollback after restart")


def watch_history(binary, root):
    # No operator listeners until the third deployment. Earlier file-based
    # updates must still be available after the dashboard is enabled.
    from managed_gyr import await_condition

    root.mkdir()
    path = root / "rift.lua"
    store = root / "rift.lua.records"
    initial = configuration().split("  admin =")[0] + "}\n"
    changed = initial + "-- watched file\n"
    enabled = configuration()
    path.write_text(initial)
    with (root / "log").open("wb") as stream:
        process = subprocess.Popen([binary, "--config", path, "--watch"], cwd=root,
                                   env=os.environ | VARIABLES, stdout=stream, stderr=stream)
        try:
            def saved(source):
                assert process.poll() is None, (root / "log").read_text()
                return (store / (digest(source) + ".lua")).is_file()

            await_condition(lambda: saved(initial))
            path.write_text(changed)
            await_condition(lambda: saved(changed))
            path.write_text(enabled)
            if os.name == "posix":
                process.send_signal(signal.SIGHUP)
            await_condition(lambda: saved(enabled))
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    assert process.returncode == 0, (root / "log").read_text()
    with run(binary, root, enabled) as p:
        assert [row["revision"] for row in p.cli("history")["revisions"]] == [
            digest(enabled), digest(changed), digest(initial)]
        assert p.http("/api/history/" + digest(changed))["source"] == changed
    print("ok: watch and signal reloads preserved before enabling operator listeners")


def alternatives(binary, root):
    root.mkdir()
    source = configuration(extra="ui = false,").replace('token_env = "RIFT_WEB_TOKEN",', "")
    source = source.replace("metrics = true", "ui = false")
    source = source.replace("return {", 'return { metrics = "127.0.0.1:0",')
    with run(binary, root, source) as p:
        p.http("/", None, expected=404)
        p.http("/", None, service="status", expected=404)
        p.http("/metrics", None, service="status", expected=404)
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", p.ports["metrics"], timeout=4)) as conn:
            conn.request("GET", "/metrics")
            response = conn.getresponse()
            assert response.status == 200 and b"rift_players_active 0" in response.read()
        assert p.http("/status", None, service="status")["backends_total"] == 2
        p.http("/api/status", expected=401)
        assert p.http("/api/access", OBSERVER)["name"] == "viewer"
        assert p.cli("--token-env", "RIFT_ALT", "status", env={"RIFT_ALT": ADMIN})["generation"] == 1
        # A failed credential update leaves the live account unchanged.
        p.path.write_text(source.replace("RIFT_VIEWER", "RIFT_ADMIN_TOKEN"))
        p.cli("reload", success=False)
        assert p.http("/api/access", OBSERVER)["name"] == "viewer"
        p.path.write_text(source.replace("RIFT_VIEWER", "RIFT_VIEWER_NEXT"))
        assert p.cli("reload")["ok"]
        p.http("/api/access", OBSERVER, expected=401)
        assert p.http("/api/access", ROTATED) == {"name": "viewer", "permissions": ["read"]}


def tls(binary, root):
    if not shutil.which("openssl") or not ssl.HAS_TLSv1_3:
        return False
    cert = root / "server.pem"
    key = root / "server.key"
    conf = root / "openssl.cnf"
    conf.write_text("[req]\ndistinguished_name=dn\nprompt=no\nx509_extensions=ext\n"
                    "[dn]\nCN=localhost\n[ext]\nsubjectAltName=IP:127.0.0.1,DNS:localhost\n")

    def renew():
        subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048",
                        "-keyout", key, "-out", cert, "-days", "1", "-config", conf],
                       check=True, capture_output=True, timeout=15)
        context = ssl.create_default_context(cafile=str(cert))
        context.set_alpn_protocols(["http/1.1"])
        return context

    source = configuration(extra='tls = {certificate = "server.pem", private_key = "server.key"},')
    with run(binary, root, source, renew()) as p:
        assert p.http("/api/status")["generation"] == 1
        key.write_text("invalid key")
        p.command("reload", expected=400)
        assert p.http("/api/status")["generation"] == 1
        replacement = renew()
        assert p.command("reload")["ok"]
        p.tls = replacement
        assert p.http("/api/status")["generation"] == 2
        p.http("/api/status", "invalid", expected=401)
    return True


def extensions(binary, root):
    root.mkdir()
    base = configuration().replace("operators = {", """
        operators = {
            executor = { token_env = "RIFT_EXECUTOR", permissions = {"execute"} },
            automation = { token_env = "RIFT_HTTP", permissions = {"http"} },
            supervisor = { token_env = "RIFT_SUPERVISOR", permissions = {"plugins", "console"} },
    """)
    handlers = """
        rift.command("ops", {console = true, run = function(p)
            assert(p.console and p.actor and p.token == nil and p.headers == nil)
            if p.args == "deny" then return {deny="Operator rejected"} end
            return p.actor .. " said " .. p.args
        end})
        rift.command("avatar", function() return "player only" end)
        rift.http("reports", function(req)
            assert(req.actor and req.headers == nil and req.authorization == nil)
            assert(req.token == nil and req.cookie == nil and req.cookies == nil)
            if req.path == "/state" then
                return {status=200, content_type="application/json", body='{"ok":true}'}
            end
            if req.path == "/empty" then
                return {status=204, content_type="text/plain", body=""}
            end
            if req.path == "/invalid" then
                return {status=200, content_type="application/json", body="bad json"}
            end
            if req.path == "/html" then return {content_type="text/html", body="<b>unsafe</b>"} end
            if req.path == "/redirect" then return {status=302} end
            if req.path == "/unhandled" then return nil end
            if req.path == "/size" then
                return {status=200, content_type="text/plain", body=tostring(#req.body)}
            end
            return {status=req.method == "POST" and 201 or 200, content_type="text/plain",
                body=req.actor .. "|" .. req.method .. "|" .. req.path .. "|" .. req.query .. "|" .. req.body}
        end)
    """
    prefix = "/api/plugins/reports"
    source = handlers + base
    with run(binary, root, source) as p:
        info = p.http("/api/plugins", OBSERVER)
        assert info["console_commands"] == ["ops"] and info["http"] == ["reports"]
        assert set(info["commands"]) == {"ops", "avatar"}
        assert p.cli("plugins")["http"] == ["reports"]
        for token in (OBSERVER, SUPERVISOR, HTTP):
            p.command("plugins run ops forbidden", token, expected=403)
        for token in (OBSERVER, SUPERVISOR, EXECUTOR):
            p.http(prefix + "/", token, expected=403)
            p.http(prefix + "/", token, method="POST", body="forbidden", expected=403)
        for token in (EXECUTOR, HTTP):
            p.http("/api/status", token, expected=403)
            p.http("/api/plugins", token, expected=403)
            p.command("plugins restart guard", token, expected=403)
            p.command("console lobby stop", token, expected=403)
        p.http(prefix + "/", None, expected=401)
        p.http(prefix + "/", ADMIN, expected=401)
        p.http(prefix + "/", token=WEB, service="status", expected=404)
        p.http(prefix + "/", token=WEB, service="status", method="POST", expected=405)
        p.http(prefix + "/", HTTP, method="PUT", expected=405)
        p.http(prefix + "/", HTTP, method="HEAD", expected=405)
        p.http(prefix + "/", HTTP, headers={"Origin": "https://other.invalid"}, expected=403)
        p.http("/api/plugins/BAD/path", HTTP, expected=400)
        p.http("/api/plugins/", HTTP, expected=400)
        p.http(prefix + "/?q=" + "a" * 2045, HTTP, expected=413)
        p.http(prefix + "/size", HTTP, method="POST", body=b"bad-utf8-\xff", expected=400)
        p.http(prefix + "/size", HTTP, method="POST", body="a" * 32769, expected=413)
        assert p.http(prefix + "/size", HTTP, method="POST", body="a" * 32768) == "32768"
        p.command("plugins run", EXECUTOR, expected=400)
        p.command("plugins run avatar", EXECUTOR, expected=404)
        assert p.command("plugins run ops deny", EXECUTOR, expected=403) == {"error": "Operator rejected"}
        p.command("plugins run ops " + "x" * 1021, EXECUTOR, expected=413)
        assert p.command("plugins run ops quoted ☃", EXECUTOR) == {"ok": True, "message": "executor said quoted ☃"}
        assert p.cli("plugins", "run", "ops", "a", "message")["message"] == "admin said a message"
        assert p.http(prefix, HTTP) == "automation|GET|/||"
        assert p.http(prefix + "/state", HTTP) == {"ok": True}
        assert p.http(prefix + "/empty", HTTP, expected=204) == ""
        p.http(prefix + "/invalid", HTTP, expected=502)
        p.http(prefix + "/html", HTTP, expected=502)
        p.http(prefix + "/redirect", HTTP, expected=502)
        p.http(prefix + "/unhandled", HTTP, expected=404)
        assert p.http(prefix + "/day%2Fone?sort=a%20b&raw=+", HTTP) == "automation|GET|/day%2Fone|sort=a%20b&raw=+|"
        secret = "sensitive-" + secrets.token_hex(16)
        assert p.command("plugins run ops " + secret, EXECUTOR)["message"] == "executor said " + secret
        response = p.http(prefix + "/" + secret + "?k=" + secret, HTTP, method="POST",
                          headers={"Cookie": "example=" + secret, "X-Private": secret}, body=secret, expected=201)
        assert response == f"automation|POST|/{secret}|k={secret}|{secret}"
        assert p.cli("plugins", "http", "GET", "reports", "/state") == {"ok": True}
        upload = root / "post.txt"
        upload.write_text("test body")
        assert p.cli("plugins", "http", "POST", "reports", "/submit?a=1", upload, raw=True) == (
            "admin|POST|/submit|a=1|test body\n")
        p.cli("plugins", "http", "GET", "reports", "/bad path", success=False)
        p.cli("plugins", "http", "POST", "reports", "/path", root / "missing", success=False)

        # Concurrent invocations must retain their own principal and payload.
        def verify(index):
            payload = f"request-{index}"
            if index % 2:
                token, name = (EXECUTOR, "executor") if index % 4 == 1 else (WEB, "web")
                result = p.command("plugins run ops " + payload, token)
                assert result["message"] == f"{name} said {payload}"
            else:
                token, name = (HTTP, "automation") if index % 4 == 0 else (WEB, "web")
                result = p.http(prefix + "/batch", token, method="POST", body=payload, expected=201)
                assert result == f"{name}|POST|/batch||{payload}"

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(verify, range(24)))
        events = p.http("/api/audit")["events"]
        assert all(text not in json.dumps(events) for text in (secret, HTTP, WEB, ADMIN, EXECUTOR))
        facts = {(e["actor"], e["action"], e["target"], e["status"]) for e in events}
        assert {("executor", "plugin_command", "ops", 200), ("viewer", "plugin_command", "ops", 403),
                ("automation", "plugin_get", "reports", 200), ("admin", "plugin_post", "reports", 201),
                ("executor", "plugin_get", "reports", 403)} <= facts
        # A fresh Lua configuration withdraws both registrations.
        p.path.write_text(base)
        assert p.cli("reload")["ok"]
        assert p.http("/api/plugins", OBSERVER)["http"] == []
        p.http(prefix + "/", HTTP, expected=404)
        p.command("plugins run ops removed", EXECUTOR, expected=404)


def readiness(binary, root):
    from managed_gyr import await_condition

    root.mkdir()
    # Reserve both ports before listening so an unrelated service cannot
    # make a failed health check appear to succeed.
    with socket.socket() as lobby, socket.socket() as games:
        lobby.bind(("127.0.0.1", 0))
        games.bind(("127.0.0.1", 0))
        source = configuration(lobby.getsockname()[1], games.getsockname()[1])
        source = source.replace("return {", """return {
          limits = { max_connections = 1 },
          health = { interval_ms = 100, timeout_ms = 50, unhealthy_threshold = 1 },
        """)
        with run(binary, root, source) as p:
            await_condition(lambda: p.http("/api/status")["admission"] == "no_backend")
            assert not p.http("/ready", None, service="status", expected=503)["ready"]
            assert p.metrics(backend="lobby")["rift_backend_healthy"] == 0
            lobby.listen()
            await_condition(lambda: p.http("/api/status")["admission"] == "open")
            assert p.http("/ready", None, service="status")["ready"]
            assert p.metrics(backend="lobby")["rift_backend_healthy"] == 1
            with socket.create_connection(("127.0.0.1", p.ports["listening"])):
                await_condition(lambda: p.http("/api/status")["admission"] == "connection_limit")
                assert not p.http("/ready", None, service="status", expected=503)["ready"]
                assert p.http("/api/status")["connection_limit"] == 1
            await_condition(lambda: p.http("/api/status")["ready"])


def retire_backends(binary, root):
    from proxy import Backend, Player

    root.mkdir()
    lobby, games = Backend("lobby"), Backend("games")
    try:
        # Keep a proxy-side list once the live inventory is reduced to one.
        initial = configuration(lobby.port, games.port).replace(
            "return {", "return { network={commands={server=true}},", 1)
        spare = initial.replace('backends = {', 'backends = { spare = "127.0.0.1:1",')
        dangling = initial.replace(f'lobby = "127.0.0.1:{lobby.port}", ', "")
        retired = dangling.replace('public = "lobby"', 'public = "games"')
        with run(binary, root, spare) as p:
            port = p.ports["listening"]
            with contextlib.closing(Player(port, "Alice", 769)) as alice:
                assert alice.where() == "lobby"
                assert p.command("drain lobby on")["ok"]
                p.path.write_text(initial)
                assert p.command("reload")["ok"]
                p.command("drain spare on", expected=404)
                p.save(dangling, digest(initial), expected=400)
                assert p.path.read_text() == initial and alice.where() == "lobby"
                assert p.save(retired, digest(initial))["applied"]
                state = p.http("/api/status")
                assert state["backends_total"] == 1
                assert [b["name"] for b in state["backends"]] == ["games"]
                assert state["players"][0]["server"] == "lobby"
                assert not p.metrics(backend="lobby")
                p.command("drain lobby off", expected=404)
                alice.echo(b"still connected")
                alice.command("server")
                listing = alice.message()
                assert b"Current server: lobby. Available servers: games" in listing, listing
                with contextlib.closing(Player(port, "Bob", 769)) as bob:
                    assert bob.where() == "games"
                    # A different backend may be added while Alice still
                    # holds her old slot, then she can transfer out of it.
                    added = retired.replace("backends = {", f'backends = {{ new = "127.0.0.1:{lobby.port}",')
                    assert p.save(added, digest(retired))["applied"]
                    assert next(row for row in p.http("/api/players")["players"]
                                if row["name"] == "Alice")["server"] == "lobby"
                    with concurrent_action(p.command, "transfer Alice games") as response:
                        alice.moved()
                    assert response.result()["ok"]
                    assert alice.where() == bob.where() == "games"
                    assert p.cli("config", "rollback", digest(initial), digest(added))["applied"]
                    assert p.metrics(backend="lobby")["rift_backend_draining"] == 0
                    with concurrent_action(p.command, "transfer Alice lobby") as response:
                        alice.moved()
                    assert response.result()["ok"]
                    assert alice.where() == "lobby"
                    assert bob.where() == "games"
                # Churn more distinct destinations than fit in the table
                # while a long-lived connection holds a different slot.
                source = initial
                for batch in range(3):
                    entries = "".join(f's{batch}_{i} = "127.0.0.1:{26000+i}",' for i in range(185))
                    replacement = initial.replace("backends = {", "backends = {" + entries)
                    assert p.save(replacement, digest(source))["applied"]
                    assert p.http("/api/status")["backends_total"] == 187
                    assert alice.where() == "lobby"
                    source = replacement
                assert p.save(initial, digest(source))["applied"]
    finally:
        lobby.close()
        games.close()
    print("ok: remove, drain and reuse static backends with live players")


def retire_queue(binary, root):
    from proxy import Backend, Player

    root.mkdir()
    with contextlib.ExitStack() as stack:
        lobby = stack.enter_context(contextlib.closing(Backend("lobby")))
        games = stack.enter_context(contextlib.closing(Backend("games")))
        # A player on the retired destination still needs the proxy's /hub.
        base = configuration(lobby.port, games.port).replace(
            "return {", "return { network={commands={hub=true}},", 1)
        initial = base.replace('routes =', 'queue = { capacity = { games = 1 } }, routes =')
        retired = base.replace(f', games = "127.0.0.1:{games.port}"', "")
        p = stack.enter_context(run(binary, root, initial))
        port = p.ports["listening"]
        alice = stack.enter_context(contextlib.closing(Player(port, "Alice", 769)))
        bob = stack.enter_context(contextlib.closing(Player(port, "Bob", 769)))
        bob.command("server games")
        bob.moved()
        assert bob.where() == "games"
        alice.command("queue games")
        assert b"position 1" in alice.message()
        assert p.save(retired, digest(initial))["applied"]
        assert b"expired" in alice.message()
        assert p.metrics()["rift_players_queued"] == 0
        assert alice.where() == "lobby" and bob.where() == "games"
        bob.command("hub")
        bob.moved()
        assert bob.where() == "lobby"
        assert p.save(initial, digest(retired))["applied"]
        alice.command("server games")
        alice.moved()
        assert alice.where() == "games"
    print("ok: retired queue clears pending tickets and allows reactivation")


def retire_mixed(binary, root):
    from managed_gyr import command, free_range
    from proxy import Backend, Player

    root.mkdir()
    with contextlib.ExitStack() as stack:
        worlds = {key: stack.enter_context(contextlib.closing(Backend(key))) for key in ("lobby", "games")}
        port = free_range(2)
        group = f"service_groups = {{pool={{instances=0,port_range={{{port},{port + 1}}},{command()} }}}},"
        initial = configuration(worlds["lobby"].port, worlds["games"].port).replace("routes =", group + " routes =")
        p = stack.enter_context(run(binary, root, initial))
        # Use the first slot whatever order Lua assigned to the two keys.
        first, second = [row["name"] for row in p.http("/api/status")["backends"]]
        dynamic = initial.replace('routes = { public = "lobby" },',
                                  'routes = {}, on_initial_server=function(p) return "' + first + '" end,')
        assert p.save(dynamic, digest(initial))["applied"]
        player = stack.enter_context(contextlib.closing(Player(p.ports["listening"], "Alice", 769)))
        assert player.where() == first
        removed = re.sub(rf'{first} = "127\.0\.0\.1:{worlds[first].port}"(, )?', "", dynamic)
        removed = removed.replace(f'return "{first}"', f'return "{second}"')
        assert p.save(removed, digest(dynamic))["applied"]
        # The remaining destination precedes a fixed range of managed
        # slots. A new backend must be appended without moving that range.
        added = removed.replace("backends = {", f'backends = {{ new = "127.0.0.1:{worlds[first].port}", ')
        assert p.save(added, digest(removed))["applied"]
        assert player.where() == first
        player.command("hub")
        player.moved()
        assert player.where() == second
        player.command("server new")
        player.moved()
        assert player.where() == first
        assert p.http("/api/players")["players"][0]["server"] == "new"
        assert p.command("reload")["ok"]
        assert player.where() == first
    print("ok: dynamic hub and static backend replacements beside managed groups")


def players(binary, root):
    from minecraft import status
    from proxy import Backend, Player
    lobby, games = Backend("lobby"), Backend("games")
    try:
        source = configuration(lobby.port, games.port).replace("return {", """return {
          limits = { max_players = 1 },
          server_list = false, status_cache = { ttl_ms = 30000 },
          permissions = { access = { games = { permission = "games.enter" } } },
        """)
        with run(binary, root, source) as p:
            for payload in (31, 32):
                assert status(p.ports["listening"], ping=payload)["description"] == "lobby"
            counters = p.metrics()
            assert counters["rift_status_requests_total"] == 2
            assert counters["rift_status_cache_misses_total"] == counters["rift_status_cache_hits_total"] == 1
            with contextlib.closing(Player(p.ports["listening"], "TestUser", 769)) as player:
                assert player.where() == "lobby"
                assert not p.http("/ready", None, service="status", expected=503)["ready"]
                state = p.http("/api/status")
                assert state["admission"] == "player_limit" and state["players_reserved"] == 1
                row, = p.http("/api/players")["players"]
                assert row["name"] == "TestUser" and row["server"] == "lobby"
                assert p.command("maintenance on")["ok"]
                with contextlib.closing(Player(p.ports["listening"], "Waiting", 769)) as other:
                    assert other.kicked
                counters = p.metrics()
                assert counters["rift_players_active"] == counters["rift_players_reserved"] == 1
                assert counters["rift_player_limit"] == counters["rift_maintenance"] == 1
                assert counters["rift_logins_total"] == 2 and counters["rift_login_failures_total"] == 1
                assert counters["rift_login_duration_seconds_count"] == 1
                elapsed = counters["rift_login_duration_seconds_sum"]
                assert elapsed > 0 and elapsed == parse_metrics(p.http("/api/metrics"))["rift_login_duration_seconds_sum"]
                assert p.metrics(le="+Inf")["rift_login_duration_seconds_bucket"] == 1
                assert p.command("maintenance off")["ok"]
                assert p.command("drain games on")["ok"]
                p.command("transfer TestUser games", expected=409)
                assert player.where() == "lobby"
                assert p.command("drain games off")["ok"]
                p.command("transfer TestUser games", expected=409)
                assert p.command("perms user TestUser permission set games.enter")["ok"]
                permissions = p.http("/api/perms")
                assert permissions["ready"] and not permissions["replicated"]
                assert permissions["access"]["games"]["permission"] == "games.enter"
                assert permissions["changes"][-1]["actor"] == "operator:web"
                assert p.cli("message", "TestUser", "Welcome")["ok"]
                assert b"Welcome" in player.message()
                assert p.command("broadcast Global")["ok"]
                assert b"Global" in player.message()
                with concurrent_action(p.cli, "transfer", "#" + str(row["connection_id"]), "games") as response:
                    player.moved()
                assert response.result()["ok"]
                assert player.where() == "games"
                assert p.http("/api/status")["players"][0]["server"] == "games"
                assert p.metrics(backend="lobby")["rift_backend_players"] == 0
                assert p.metrics(backend="games")["rift_backend_players"] == 1
                assert p.metrics()["rift_switches_total"] == 1
                assert p.metrics()["rift_login_duration_seconds_sum"] == elapsed
                assert p.metrics()["rift_login_duration_seconds_count"] == 1
                assert p.command("kick " + row["uuid"] + " Disconnected")["ok"]
                _, data = player.client.receive()
                assert b"Disconnected" in data
    finally:
        lobby.close()
        games.close()


def backup_control(binary, root):
    from managed_gyr import await_condition, command as child_command, free_range

    root.mkdir()
    folder = root / "lobby"
    folder.mkdir()
    world = folder / "test-world.dat"
    world.write_bytes(b"before backup")
    port = free_range(2)
    settings = f"""
        backups = {{ directory = "snapshots", keep = 2 }},
        managed_servers = {{ lobby = {{ directory = "lobby", {child_command()} }} }},
    """
    source = configuration(port, port + 1).replace("return {", "return {" + settings)
    source = source.replace('permissions = { "read" }', 'permissions = { "backups" }')
    with run(binary, root, source) as p:
        def server():
            return p.http("/api/servers")["servers"][0]

        def catalog():
            return p.http("/api/backups/lobby", OBSERVER)["servers"][0]

        # The listeners bind before the managed supervisor finishes startup.
        # Test admission only after that independent readiness gate clears.
        await_condition(lambda: p.http("/api/status")["admission"] != "startup")
        p.http("/api/servers", OBSERVER, expected=403)
        p.command("start lobby", OBSERVER, expected=403)
        # A stopped on-demand server can wake for a new player.
        assert p.command("drain games on")["ok"]
        assert p.http("/ready", None, service="status")["ready"]
        assert p.cli("start", "lobby")["ok"]
        await_condition(lambda: server()["state"] == "running")
        assert p.command("backup lobby", OBSERVER)["ok"]
        await_condition(lambda: catalog()["job"] == "idle")
        live, = catalog()["snapshots"]
        assert live["live"] and live["flushed"]
        assert p.cli("stop", "lobby")["ok"]
        await_condition(lambda: catalog()["eligible"])
        assert not p.http("/ready", None, service="status", expected=503)["ready"]
        assert p.command("backup lobby", OBSERVER)["ok"]
        await_condition(lambda: catalog()["job"] == "idle")
        snapshots = p.cli("backups", "lobby")["servers"][0]["snapshots"]
        snapshot, = [item for item in snapshots if not item["live"]]
        assert snapshot["files"] >= 1 and snapshot["bytes"] >= len(world.read_bytes())
        world.write_bytes(b"after backup")
        assert p.cli("restore", "lobby", snapshot["id"])["ok"]
        await_condition(lambda: catalog()["job"] == "idle")
        assert not catalog()["last_error"] and world.read_bytes() == b"before backup"
        events = p.http("/api/audit")["events"]
        actual = {(e["actor"], e["action"], e["target"], e["status"]) for e in events}
        assert {("viewer", "backup", "lobby", 200), ("admin", "restore", "lobby", 200)} <= actual


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    parser.add_argument("--skip-players", action="store_true")
    args = parser.parse_args()
    binary = args.binary.resolve()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        validation(binary, root)
        with run(binary, root, configuration()) as p:
            access(p)
            services(p)
            previous = edits(p)
            assert p.cli("shutdown")["ok"]
            assert p.child.wait(timeout=5) == 0
        with run(binary, root, configuration()) as p:
            assert previous in [e["revision"] for e in p.cli("history")["revisions"]]
            assert p.http("/api/audit")["events"]
        alternatives(binary, root / "named")
        records(binary, root / "records")
        host_edits(binary, root / "host-edits")
        watch_history(binary, root / "watch-history")
        readiness(binary, root / "health")
        extensions(binary, root / "extensions")
        secure = tls(binary, root)
        if not args.skip_players:
            retire_backends(binary, root / "retire")
            retire_queue(binary, root / "retire-queue")
            retire_mixed(binary, root / "retire-mixed")
            players(binary, root)
            backup_control(binary, root / "managed")
    print("Admin CLI, dashboard API, access, status, reload, history, audit and plugin extensions passed."
          + (" HTTPS passed." if secure else " HTTPS skipped (requires OpenSSL and Python with TLS 1.3).")
          + ("" if args.skip_players else " Player, backup and restore controls passed."))


if __name__ == "__main__":
    main()
