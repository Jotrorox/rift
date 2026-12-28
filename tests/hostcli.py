#!/usr/bin/env python3
"""Exercise the launcher, host preflight and process protection over real sockets."""
import asyncio
from contextlib import closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

from bus_gyr import HOST, Proxy, addresses, binary_argument, network, service

VARS = ("RIFT_DEV_TOKEN", "RIFT_ADMIN_TOKEN", "RIFT_WEB_TOKEN")
BASE = {k: v for k, v in os.environ.items() if k not in (*VARS, "RIFT_DUMPABLE", "RIFT_PEER")}


def invoke(binary, root, *args, env=BASE, ok=True):
    result = subprocess.run([binary, *args], cwd=root, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, timeout=20)
    assert result.returncode in ((0,) if ok else (1, 2)), (args, result.returncode, result.stdout)
    return result.stdout


@contextmanager
def process(binary, root, *args, env=BASE):
    log = root / "startup.log"
    with log.open("wb") as stream:
        p = subprocess.Popen([binary, *args], cwd=root, env=env, stdout=stream, stderr=stream)
        try:
            yield p, log
        finally:
            terminate = p.poll() is None
            if terminate:
                p.terminate()
            try:
                code = p.wait(timeout=12)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
                raise
            # Windows terminate() uses TerminateProcess with exit code 1.
            expected = 1 if os.name == "nt" else -15
            assert code == 0 or terminate and code == expected, (code, log.read_text())


def wait_for(p, log, predicate):
    until = time.monotonic() + 15
    while time.monotonic() < until and p.poll() is None:
        text = log.read_text(errors="replace")
        if predicate(text):
            return text
        time.sleep(.025)
    raise AssertionError((p.poll(), log.read_text(errors="replace")))


def status(addr, token, expected=200):
    with closing(http.client.HTTPConnection(addr, timeout=3)) as c:
        c.request("GET", "/api/status", headers={"Authorization": f"Bearer {token}"})
        result = c.getresponse()
        data = result.read()
        assert result.status == expected, (result.status, data[:256])
        if expected == 200:
            assert json.loads(data)["generation"] >= 1


async def client(binary, cfg, token):
    # The independent QUIC stack verifies the leaf against the generated CA.
    root = Path(cfg["ca"]).parent
    node = Proxy(binary, root, cfg["server"], (0, 0), (int(cfg["address"].split(":")[-1]), 0))
    node.env["RIFT_DEV_TOKEN"] = token
    async with node.client("RIFT_DEV_TOKEN") as conn:
        assert isinstance(await service(conn, "rift.perms.revision"), int)
        assert await service(conn, "rift.players.list") == []
        assert isinstance(await service(conn, "rift.control.status"), dict)


def development(binary, root):
    root.mkdir()
    folder = root / ('custom "directory"' if os.name == "posix" else "custom directory")
    folder.mkdir()
    marker = folder / "key.pem"
    marker.write_text("unrelated credential")
    args = ("dev", "--listen", f"{HOST}:0", "--admin", f"{HOST}:0", "--bus", f"{HOST}:0",
            "--dir", folder, "--server", "demo-1")
    assert "--backend" in invoke(binary, root, "dev", "--help")
    for extra in (("--admin", "0.0.0.0:0"), ("--web", "0.0.0.0:0"), ("--unknown", "bad"),
                  ("--server", 'evil"}'), ("--server", "a", "--server", "b"), ("--bus",)):
        invoke(binary, root, "dev", *extra, ok=False)
    for invalid in ("x" * 31, "x" * 1025, "a" * 36 + "\n"):
        out = invoke(binary, root, *args, env=dict(BASE, RIFT_DEV_TOKEN=invalid), ok=False)
        assert "RIFT_DEV_TOKEN" in out and invalid not in out
    duplicate = secrets.token_hex(24)
    out = invoke(binary, root, *args, env=dict(BASE, RIFT_ADMIN_TOKEN=duplicate, RIFT_DEV_TOKEN=duplicate), ok=False)
    assert "distinct" in out and duplicate not in out
    previous = None
    for web in (True, False):
        supplied = {} if web else {k: secrets.token_hex(24) for k in VARS[:2]}
        env = dict(BASE, **supplied)
        with process(binary, root, *args, "--web", f"{HOST}:0" if web else "off", env=env) as (p, log):
            text = wait_for(p, log, lambda s: ("rift dev: open http://" if web else "perms help") in s)
            exports = dict(re.findall(r"^rift dev: export (\w+)=([0-9a-f]{64})$", text, re.M))
            assert set(exports) == (set(VARS) if web else set())
            assert len(set(exports.values())) == len(exports)
            assert all(value not in text for value in supplied.values())
            tokens = {**supplied, **exports}
            cfg = json.loads(re.search(r"plugin configuration: (.*)", text)[1])
            assert cfg["token_env"] == "RIFT_DEV_TOKEN" and cfg["server"] == "demo-1"
            assert cfg["server_name"] == "localhost" and "server.demo-1" in text
            ca = Path(cfg["ca"])
            assert ca.is_absolute() and ca.parent.parent == folder.resolve()
            assert ca.read_bytes() != previous
            previous = ca.read_bytes()
            assert (ca.parent / "key.pem").is_file()
            if os.name == "posix":
                assert ca.parent.stat().st_mode & 0o077 == 0
                for path in ca.parent.iterdir():
                    assert path.stat().st_mode & 0o077 == 0, path
            assert not any(v in (ca.parent / "rift.lua").read_text() for v in tokens.values())
            admin = re.search(r"rift admin --address (\S+)", text)[1]
            status(admin, tokens["RIFT_ADMIN_TOKEN"])
            status(admin, tokens["RIFT_DEV_TOKEN"], 401)
            if web:
                web_addr = re.search(r"open http://([^/]+)/", text)[1]
                status(web_addr, tokens["RIFT_WEB_TOKEN"])
                status(web_addr, tokens["RIFT_ADMIN_TOKEN"], 401)
            else:
                assert "rift dev: open http://" not in text
            invoke(binary, root, "admin", "--address", admin, "perms", "help", env=dict(BASE, **tokens))
            asyncio.run(client(binary, cfg, tokens["RIFT_DEV_TOKEN"]))
        assert marker.read_text() == "unrelated credential"
        if os.name == "posix":
            assert list(folder.iterdir()) == [marker], list(folder.iterdir())


def source(listener=0, extra="", second=True):
    games = ', games="127.0.0.1:25567"' if second else ""
    return f'''return {{
      listeners={{public="{HOST}:{listener}"}},
      backends={{lobby="{HOST}:25566"{games}}}, routes={{public="lobby"}},
      {extra}
    }}'''


def local(binary, root):
    root.mkdir()
    path = root / "rift.lua"
    env = dict(BASE, RIFT_ADMIN_TOKEN=secrets.token_hex(24), RIFT_WEB_TOKEN=secrets.token_hex(24))
    path.write_text(source())
    invoke(binary, root, "check", "--strict")
    invoke(binary, root, "check", path, "--strict")
    invoke(binary, root, "check", "--strict", "--strict", ok=False)
    invoke(binary, root, "check", "--typo", ok=False)
    assert list(root.iterdir()) == [path]
    path.write_text(source(extra='forwarding={mode="velocity"}'))
    for token in ("z" * 1025, "x" * 40 + "\n"):
        out = invoke(binary, root, "check", "--strict", env=dict(BASE, RIFT_FORWARDING_SECRET=token), ok=False)
        assert "forwarding secret" in out and token.strip() not in out
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        sock.listen()
        blocked = sock.getsockname()[1]
        variants = [source(blocked), source(extra=f'metrics="{HOST}:{blocked}"')]
        variants += [source(extra=f'{field}={{listen="{HOST}:{blocked}"}}')
                     for field in ("admin", "web", "status")]
        for text in variants:
            path.write_text(text)
            invoke(binary, root, "check", path, env=env)
            out = invoke(binary, root, "check", "--strict", path, env=env, ok=False)
            assert "cannot bind TCP" in out and str(blocked) in out
    path.write_text(source(extra=f'admin={{listen="{HOST}:0"}}'))
    records = root / "rift.lua.records"
    audit = records / "audit.jsonl"
    audit.mkdir(parents=True)
    invoke(binary, root, "check", env=env)
    assert "operator records" in invoke(binary, root, "check", "--strict", env=env, ok=False)
    audit.rmdir()
    invoke(binary, root, "check", "--strict", env=env)
    records.rmdir()
    # A missing but creatable store is valid. A directory at its lock path is not.
    path.write_text(source(extra='permissions={file="permissions.json"}, storage={path="lua.db"}'))
    invoke(binary, root, "check", "--strict")
    assert list(root.iterdir()) == [path]
    for name in ("permissions.json", "lua.db"):
        side = root / (name + ".lock")
        side.mkdir()
        assert "cannot write or lock" in invoke(binary, root, "check", "--strict", ok=False)
        side.rmdir()
        store = root / name
        store.write_text("invalid")
        invoke(binary, root, "check", "--strict", ok=False)
        store.unlink()
    for a, b in (("same", "./same"), ("same.lock", "same"), ("same", "same.lock")):
        path.write_text(source(extra=f'permissions={{file="{a}"}}, storage={{path="{b}"}}'))
        assert "different files" in invoke(binary, root, "check", "--strict", ok=False)
    path.write_text(source(extra='database={backend="sqlite",file="db"}, storage={path="db-wal"}'))
    assert "different files" in invoke(binary, root, "check", "--strict", ok=False)
    path.write_text(source(extra='database={backend="sqlite",file="nested/db.sqlite"}'))
    invoke(binary, root, "check", "--strict")
    assert list(root.iterdir()) == [path]
    db = root / "nested/db.sqlite"
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE unrelated(n INTEGER)")
        conn.commit()
    before = db.read_bytes()
    assert "SQLite database checked" in invoke(binary, root, "check", "--strict")
    assert db.read_bytes() == before and list(db.parent.iterdir()) == [db]
    # Destroy the unrelated table's root page. A scan of Rift rows alone
    # would still report an empty instance database.
    corrupt = bytearray(before)
    size = int.from_bytes(corrupt[16:18], "big")
    corrupt[size] = 0xff
    db.write_bytes(corrupt)
    invoke(binary, root, "check", "--strict", ok=False)
    assert db.read_bytes() == corrupt


def reloads(binary, root):
    root.mkdir()
    path = root / "rift.lua"
    env = dict(BASE, RIFT_ADMIN_TOKEN=secrets.token_hex(24))
    front, changed, admin = addresses(3)
    services = f'admin={{listen="{HOST}:{admin}"}}, database={{backend="sqlite"}}'
    initial = source(front, services)
    path.write_text(initial)
    record = root / "rift.lua.records/deployment"
    def strict(ok=True):
        return invoke(binary, root, "check", path, "--strict", env=env, ok=ok)
    with process(binary, root, "--config", path, env=env) as (p, log):
        wait_for(p, log, lambda s: record.is_file())
        assert env["RIFT_ADMIN_TOKEN"].encode() not in record.read_bytes()
        assert "running deployment" in strict()
        path.write_text(initial.replace(":25566", ":25568"))
        strict()
        path.write_text(source(front, services, False))
        strict()
        path.write_text(source(changed, services))
        assert "listeners" in strict(False)
        path.write_text(initial)
        with socket.socket() as sock:
            sock.bind((HOST, 0))
            sock.listen()
            path.write_text(initial.replace(f":{admin}", f":{sock.getsockname()[1]}"))
            assert "cannot bind TCP" in strict(False)
        # A successful live reload advances the baseline. A rejected one
        # leaves the accepted backend set unchanged.
        original = record.read_bytes()
        path.write_text(initial.replace("backends={", f'backends={{land="{HOST}:25569",'))
        strict()
        invoke(binary, root, "admin", "--address", f"{HOST}:{admin}", "reload", env=env)
        current = record.read_bytes()
        assert current != original
        strict()
        path.write_text(initial.replace('public="lobby"', 'public="land"'))
        strict(False)
        invoke(binary, root, "admin", "--address", f"{HOST}:{admin}", "reload", env=env, ok=False)
        assert record.read_bytes() == current
        path.write_text(initial)
        strict()
        invoke(binary, root, "admin", "--address", f"{HOST}:{admin}", "reload", env=env)
        assert record.read_bytes() == original
        path.write_text(source(changed, services))
    assert "warning" in strict() and "restart" in strict()
    record.write_bytes(b"corrupt")
    assert "corrupt deployment" in strict(False)
    invoke(binary, root, "check", env=env)


def broker(binary):
    with network(binary, ["dev"]) as nodes:
        node = nodes[0]
        def strict(ok=True, **extra):
            return invoke(binary, node.root, "check", "--strict", node.config, env={**node.env, **extra}, ok=ok)
        node.config.write_text(node.source())
        strict()
        with socket.socket(type=socket.SOCK_DGRAM) as sock:
            sock.bind((HOST, node.bus))
            assert "cannot bind UDP" in strict(False)
        token = "z" * 1025
        assert token not in strict(False, RIFT_TEST_BUS=token)
        node.start(node.source())
        assert "running deployment" in strict()
        assert "restart" in strict(False, RIFT_TEST_BUS=secrets.token_hex(24))
        node.stop()


def cluster(binary):
    from managed_peers import membership

    def strict(node, ok=True, **extra):
        return invoke(binary, node.root, "check", "--strict", node.config, env={**node.env, **extra}, ok=ok)

    # An offline preflight validates a saved checkpoint and leaves a new
    # directory untouched. A corrupt one must never be treated as a new group.
    with network(binary, ["solo"]) as nodes:
        node = nodes[0]
        store = node.root / "state"
        store.mkdir()
        config = node.source(cluster=membership(node, nodes, "", 'storage_path="state",bootstrap=true,'))
        node.config.write_text(config)
        strict(node)
        assert not list(store.iterdir())
        with socket.socket(type=socket.SOCK_DGRAM) as sock:
            sock.bind((HOST, node.peer))
            assert "cluster.listen cannot bind UDP" in strict(node, False)
        for token in ("z" * 1025, "x" * 40 + "\n"):
            assert token not in strict(node, False, RIFT_CLUSTER_TOKEN=token)
        node.start(config)
        state = store / "raft.state"
        wait_for(node.process, node.log, lambda _: state.is_file())
        node.stop()
        node.config.write_text(config.replace("bootstrap=true", "bootstrap=false"))
        assert "checkpoint validated" in strict(node)
        state.write_bytes(b"damaged")
        assert "incompatible Raft checkpoint" in strict(node, False)
        assert state.read_bytes() == b"damaged"

    with network(binary, ["alpha", "bravo"]) as nodes:
        left, right = nodes
        left.start(left.source(cluster=membership(left, nodes, "")))
        assert "unreachable" in strict(left, False)
        right.start(right.source(cluster=membership(right, nodes, "")))
        until = time.monotonic() + 15
        while True:
            result = subprocess.run([binary, "check", "--strict", left.config], cwd=left.root,
                                    env=left.env, text=True, capture_output=True, timeout=10)
            if result.returncode == 0:
                break
            assert "unreachable" in result.stderr and time.monotonic() < until, result
            time.sleep(.15)
        assert "running deployment" in result.stdout
        assert "restart" in strict(left, False, RIFT_CLUSTER_TOKEN=secrets.token_hex(24))


def protected_environment(binary, root):
    root.mkdir()
    path = root / "rift.lua"
    game = root / "managed"
    game.mkdir()
    port, backend = addresses(2)
    admin = f"{HOST}:{port}"
    env = dict(BASE, JAVA_HOME=secrets.token_hex(24), RIFT_ADMIN_TOKEN=secrets.token_hex(24))
    # A custom operator token can have the same name as a normally inherited
    # launcher variable. Dropping the reference on reload must keep it private.
    code = ('import os,sys,pathlib;pathlib.Path("observed").write_text('
            '"leaked" if "JAVA_HOME" in os.environ else "private");sys.stdin.readline()')
    command = ",".join(json.dumps(arg) for arg in (sys.executable, "-c", code))
    settings = f'''admin={{listen="{admin}",token_env="JAVA_HOME"}},
        managed_servers={{lobby={{directory="managed",command={{{command}}},stop_timeout_ms=300}}}}'''
    config = source(extra=settings, second=False).replace(":25566", f":{backend}")
    path.write_text(config)
    with process(binary, root, "--config", path, env=env) as (p, log):
        wait_for(p, log, lambda _: (root / "rift.lua.records/deployment").is_file())
        path.write_text(config.replace(',token_env="JAVA_HOME"', ""))
        invoke(binary, root, "admin", "--address", admin, "--token-env", "JAVA_HOME", "reload", env=env)
        invoke(binary, root, "admin", "--address", admin, "start", "lobby", env=env)
        observed = game / "observed"
        wait_for(p, log, lambda _: observed.exists() and observed.stat().st_size > 0)
        assert observed.read_text() == "private"


def replaced_instance(binary, root):
    from managed_gyr import Proxy as Controller, free_range

    root.mkdir()
    base = free_range(3)
    spec = f'''service_groups={{arena={{instances=0,port_range={{{base + 2},{base + 2}}},
        directory="worlds/{{name}}",command={{"unstarted"}}}}}}'''
    proxy = Controller(binary, root, base, "", "arena", spec)
    with proxy.running():
        proxy.request("create arena")
        proxy.request("remove arena")
        proxy.request("create arena")
        replacement, = proxy.request()["servers"]
        assert replacement["name"] == "arena-2", replacement
        proxy.request("reload")
        out = invoke(binary, root, "check", "--strict", env=proxy.env)
        assert "running deployment" in out
        proxy.path.write_text(proxy.source.replace("worlds/", "other/"))
        out = invoke(binary, root, "check", "--strict", env=proxy.env, ok=False)
        assert "managed server identity" in out


def limits(binary, root):
    if not sys.platform.startswith("linux"):
        return
    root.mkdir()
    (root / "managed").mkdir()
    path = root / "rift.lua"

    def configure(parent):
        extra = f'''managed_servers={{lobby={{directory="managed",command={{"unstarted"}},
            limits={{cgroup={json.dumps(str(parent))},memory_mb=128,pids=64}}}}}}'''
        path.write_text(source(extra=extra))
        invoke(binary, root, "check")

    # A writable directory with the right controller names does not imply
    # that children receive the requested controls. Remove the probe leaf.
    fake = root / "plain"
    fake.mkdir()
    marker = fake / "cgroup.controllers"
    marker.write_text("memory pids\n")
    configure(fake)
    assert "delegated cgroup" in invoke(binary, root, "check", "--strict", ok=False)
    assert list(fake.iterdir()) == [marker]
    if base := os.getenv("TEST_RIFT_CGROUP_PARENT"):
        parent = Path(base)
        configure(parent)
        before = set(parent.iterdir())
        enabled = (parent / "cgroup.subtree_control").read_bytes()
        invoke(binary, root, "check", "--strict")
        assert before == set(parent.iterdir())
        assert enabled == (parent / "cgroup.subtree_control").read_bytes()


def hardening(binary, root):
    if not sys.platform.startswith("linux") or os.getuid() == 0:
        return
    root.mkdir()
    (root / "rift.lua").write_text(source())
    # Compare with an ordinary child under the same kernel access policy.
    # Containers can restrict /proc even for a dumpable process.
    def readable(child):
        try:
            Path(f"/proc/{child.pid}/environ").read_bytes()
        except PermissionError:
            return False
        return True

    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as ordinary:
        unrestricted = readable(ordinary)
        ordinary.communicate(b"\n", timeout=5)
    for value in ("1", "10", None):
        env = BASE if value is None else dict(BASE, RIFT_DUMPABLE=value)
        with process(binary, root, env=env) as (p, log):
            text = wait_for(p, log, lambda s: "listening on" in s)
            assert ("RIFT_DUMPABLE=1" in text) == (value == "1")
            assert readable(p) == (unrestricted and value == "1")

    # A worker's exec resets Linux process flags. Hold the private input
    # pipe open, before any credential can be sent, and verify its own guard.
    workers = [("rift-database", ["--serve"]), ("rift-component", ["--serve", "unused.wasm"])]
    if binary.with_name("rift-luajit").is_file():
        workers.append(("rift-luajit", ["-e", "io.read('*l')"]))
    for name, args in workers:
        worker = binary.with_name(name)
        child = subprocess.Popen([worker, *args], env=dict(BASE, RIFT_DUMPABLE="1"),
                                 cwd=root, stdin=subprocess.PIPE)
        try:
            until = time.monotonic() + 5
            while True:
                assert child.poll() is None
                if not readable(child):
                    break
                assert time.monotonic() < until, f"unprotected {name}"
                time.sleep(.025)
        finally:
            child.stdin.close()
            child.wait(timeout=5)


def main():
    binary = binary_argument()
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        development(binary, root / "development")
        local(binary, root / "local")
        reloads(binary, root / "reload")
        broker(binary)
        cluster(binary)
        protected_environment(binary, root / "managed")
        replaced_instance(binary, root / "replaced")
        limits(binary, root / "limits")
        hardening(binary, root / "linux")
    print("Development launch, TLS broker, preflight, SQLite, live reload and host protection passed.")


if __name__ == "__main__":
    main()
