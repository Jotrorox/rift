#!/usr/bin/env python3
"""Exercise the permission engine through a live proxy's authenticated HTTP API.

    python3 tests/permissions_gyr.py --binary ./rift
"""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import gzip
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
from tempfile import TemporaryDirectory
import time

FIXTURES = Path(__file__).parent / "fixtures" / "permissions"


def lua(value):
    if isinstance(value, dict):
        return "{" + ",".join(f"[{lua(k)}]={lua(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "{" + ",".join(map(lua, value)) + "}"
    return json.dumps(value, ensure_ascii=False)


def configure(path, permissions, service_groups=None):
    config = {
        "listeners": {"local": "127.0.0.1:0"},
        "backends": {"test": "127.0.0.1:29666"},
        "routes": {"local": "test"},
        "web": {"listen": "127.0.0.1:0", "token_env": "RIFT_WEB_TOKEN"},
        "permissions": permissions,
    }
    if service_groups:
        config["service_groups"] = service_groups
    path.write_text("return " + lua(config), encoding="utf-8")


class Console:
    def __init__(self, port, token):
        self.port = port
        self.token = token

    def request(self, action=None, success=True, *, endpoint="/api/perms"):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "text/plain"}
        try:
            if action is None:
                conn.request("GET", endpoint, headers=headers)
            else:
                conn.request("POST", "/api/command", action.encode("utf-8"), headers)
            response = conn.getresponse()
            result = json.loads(response.read())
        finally:
            conn.close()
        if success is None:
            assert response.status == 200 or 400 <= response.status < 500, (action, response.status, result)
        elif success:
            assert response.status == 200, (action, response.status, result)
        else:
            assert 400 <= response.status < 500, (action, response.status, result)
        return result

    def metrics(self):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", "/api/metrics", headers={"Authorization": f"Bearer {self.token}"})
            response = conn.getresponse()
            assert response.status == 200
            lines = response.read().decode().splitlines()
        finally:
            conn.close()
        return {key: int(count) for key, count in (line.split() for line in lines
                if line.startswith("rift_permissions_"))}

    def run(self, line, success=True):
        reply = self.request("perms " + line, success)
        return reply["message" if success else "error"]


@contextmanager
def proxy(binary, path):
    token = secrets.token_urlsafe(32)
    log = path.with_suffix(".log")
    with log.open("wb") as stream:
        process = subprocess.Popen(
            [binary, "--config", path], cwd=path.parent, stdout=stream, stderr=stream,
            env={**os.environ, "RIFT_WEB_TOKEN": token},
        )
        try:
            deadline = time.monotonic() + 10
            while True:
                text = log.read_text(encoding="utf-8", errors="replace")
                port = re.search(r"rift: web on 127\.0\.0\.1:(\d+)", text)
                if port and "listening on" in text:
                    # The web listener opens before the operator API accepts plugin commands.
                    console = Console(int(port[1]), token)
                    if console.request(endpoint="/api/status")["admission"] != "startup":
                        break
                assert process.poll() is None and time.monotonic() < deadline, text
                time.sleep(0.01)
            console.listener = int(re.search(r"listening on 127\.0\.0\.1:(\d+)", text)[1])
            yield console
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise
            assert process.returncode == 0, log.read_text(errors="replace")


def contexts(row):
    return "".join(" " + lua(f"{k}={part}") for k, v in row.get("contexts", {}).items()
                   for part in (v if isinstance(v, list) else [v]))


def shift_expiries(value, epoch):
    """Run historical cases on the real clock, leaving a minute per fixture second."""
    if isinstance(value, dict):
        return {k: epoch + v * 60 if k in ("exp", "expires_at") else shift_expiries(v, epoch)
                for k, v in value.items()}
    if isinstance(value, list):
        return [shift_expiries(v, epoch) for v in value]
    return value


def resolve_case(binary, case):
    runs = defaultdict(list)
    for row in case["checks"]:
        command = f"check {row['user']} {lua(row['node'])}{contexts(row)}"
        pattern = r"(?:(?:[a-zA-Z0-9_:-]+)\.)*(?:[a-zA-Z0-9_:-]+|\*)"
        kind = "check" if re.fullmatch(pattern, row["node"]) else "invalid"
        runs[row.get("now", case["now"])].append((kind, command, row["expect"]))
    for row in case.get("meta", []):
        command = f"meta {row['user']}{contexts(row)}"
        runs[row.get("now", case["now"])].append(("meta", command, row["expect"]))
    for user, expected in case["compiled"].items():
        runs[case["now"]].append(("compiled", f"compiled {user}", expected))
    for at, commands in runs.items():
        epoch = int(time.time()) - at * 60 - 1
        config = shift_expiries({k: case[k] for k in ("users", "groups")}, epoch)
        with TemporaryDirectory() as root:
            path = Path(root) / "rift.lua"
            configure(path, config)
            with proxy(binary, path) as console:
                for kind, line, expected in commands:
                    if kind == "invalid":
                        # The command surface is strict about malformed names.
                        assert expected is None
                        assert "Invalid permission node" in console.run(line, False)
                        continue
                    if kind == "check":
                        actual = console.run(line).rsplit(" = ", 1)[-1]
                        expected = "undefined" if expected is None else str(expected).lower()
                    else:
                        actual = json.loads(console.run(line))
                        expected = shift_expiries(expected, epoch)
                    assert actual == expected, (case["name"], line, actual, expected)


def import_cases(binary):
    count = 0
    with TemporaryDirectory() as root:
        path = Path(root) / "rift.lua"
        configure(path, {}, {"lobby": {"command": ["unused"], "port_range": [29601, 29602]}})
        with proxy(binary, path) as console:
            for fixture in sorted(FIXTURES.glob("luckperms-*.json")):
                count += 1
                case = json.loads(fixture.read_text())
                if "expiry" in case["node"]:
                    case["node"]["expiry"] = int(time.time()) + 600
                    case["expect"][0]["expires_at"] = case["node"]["expiry"]
                data = {"groups": {"example": {"nodes": [case["node"]]}}}
                with gzip.open(path.with_name("import.json.gz"), "wt") as stream:
                    json.dump(data, stream)
                if "error" in case:
                    before = console.request()
                    console.run("import import.json.gz --replace", False)
                    assert console.request() == before, case["name"]
                    continue
                console.run("import import.json.gz --replace")
                group = console.request()["groups"]["example"]
                if case["expect"][0]["kind"] == "weight":
                    assert group["weight"] == case["expect"][0]["weight"]
                else:
                    assert group["nodes"] == case["expect"], (case["name"], group, case["expect"])
            console.run("export exported.json.gz")
            console.run("export exported.json.gz", False)
            with gzip.open(path.with_name("exported.json.gz"), "rt") as stream:
                assert "example" in json.load(stream)["groups"]
            console.run("import exported.json.gz --replace")
            console.run("import ../outside.json", False)
            console.run("export ../outside.json", False)
    return count


def upload(console, document, *, replace=False, status=200, declared=None):
    endpoint = "/api/perms/import" + ("?replace=true" if replace else "")
    headers = {"Authorization": f"Bearer {console.token}", "Content-Type": "application/octet-stream"}
    if declared is not None:
        headers["Content-Length"] = str(declared)
    if not isinstance(document, bytes):
        document = json.dumps(document).encode()
    conn = HTTPConnection("127.0.0.1", console.port, timeout=30)
    try:
        conn.request("POST", endpoint, document, headers)
        response = conn.getresponse()
        result = json.loads(response.read())
        assert response.status == status, (response.status, result)
        return result
    finally:
        conn.close()


def mixed_import(binary):
    raw = (FIXTURES.parent / "luckperms-export.json").read_bytes()
    jeb = "853c80ef-3c37-49fd-aa49-938b674adae6"
    with TemporaryDirectory() as root:
        path = Path(root) / "rift.lua"
        configure(path, {"file": "permissions.json"})
        with proxy(binary, path) as console:
            revision = console.request()["revision"]
            result = upload(console, gzip.compress(raw))
            assert result["revision"] == revision + 1 and result["ops"] > 0, result
            assert (result["groups"], result["users"], result["tracks"]) == (4, 2, 1)
            assert result["nodes"] == 27 and result["expired"] == 1
            skipped = result["skipped"]
            assert [(s["subject"], s["key"]) for s in skipped] == [
                ("group:mod", r"R=essentials\.warp\..*"),
                ("user:not-a-uuid", ""),
                ("user:" + jeb, "old.reward"),
            ], skipped
            for entry, reason in zip(skipped, ["regex", "invalid UUID", "expiry"]):
                assert reason in entry["reason"], entry
            for query, answer in [
                ("Notch anything.at.all", "true"), ("Notch essentials.ban", "false"),
                ("jeb_ essentials.fly", "undefined"), ("jeb_ essentials.fly server=survival", "true"),
                ("jeb_ kit.vip server=creative", "true"), ("jeb_ essentials.sethome", "true"),
                (f"{jeb} worldedit.wand world=creative_world", "true"), ("jeb_ old.reward", "undefined"),
            ]:
                assert console.run("check " + query).endswith(" = " + answer), query
            again = upload(console, raw)
            assert again["revision"] == result["revision"] and again["ops"] == 0
            assert again["skipped"] == skipped
            path.with_name("mixed.json").write_bytes(raw)
            summary = console.run("import mixed.json")
            for fragment in ("Skipped 3", "regex", "invalid UUID", "old.reward"):
                assert fragment in summary, summary
            assert console.request()["revision"] == result["revision"]

            # A skip is never an excuse to drop a live denial, malformed
            # document or incomplete expansion during replacement.
            before = console.request()
            for invalid in [
                {"key": "r=deny.*", "value": False},
                {"type": "regex_permission", "key": "blocked", "value": False},
                {"type": "regex_permission", "key": "r=test", "value": "false"},
                {"type": "regex_permission", "value": True},
                {"key": "valid", "context": {"world": []}},
                {"key": "valid", "context": {"region": list(map(str, range(257)))}},
                {"key": "prefix.1.bad", "value": False},
                {"key": "unclosed.{a,b"},
            ]:
                doc = {"groups": {"new": {"nodes": [{"key": "*"}, invalid]}}}
                upload(console, doc, replace=True, status=400)
            for invalid in [
                b'{"groups":{"default":{"nodes":[{"key":"*","value":true,"value":false}]}}}',
                {"users": {"invalid": {"nodes": "wrong"}}},
                {"groups": {"empty": {"nodes": [{"key": "R=only"}]}}},
                gzip.compress(raw)[:-4],
            ]:
                upload(console, invalid, replace=True, status=400)
            assert console.request() == before

            # The command and HTTP paths must make the same atomic edit.
            console.run(f"user {jeb} permission set keep.runtime")
            replacement = {"groups": {"bad name": {}, "default": {"nodes": [
                {"key": "new.valid", "expiry": None}, {"key": "r=old.*"},
                {"type": "regex_permission", "key": "typed"}, {"key": "old.zero", "expiry": 0},
            ]}}, "users": {jeb: {"nodes": [{"key": "weight.1"}]}}, "tracks": {"bad name": {"groups": []}}}
            result = upload(console, replacement, replace=True)
            assert len(result["skipped"]) == 6 and result["expired"] == 1, result
            assert console.run("check jeb_ old.zero").endswith(" = undefined")
            assert console.run("check jeb_ keep.runtime").endswith(" = true")
            assert console.run("check jeb_ essentials.nick").endswith(" = undefined")
            assert console.run("check jeb_ new.valid").endswith(" = true")
            summary = console.run("import mixed.json --replace")
            assert "Skipped 3" in summary and "invalid UUID" in summary, summary
        with proxy(binary, path) as console:
            assert console.run("check jeb_ keep.runtime").endswith(" = true")
            assert console.run("check jeb_ essentials.nick").endswith(" = true")
            assert console.run("check jeb_ new.valid").endswith(" = undefined")


def import_sizes(binary):
    mib = 1024 * 1024
    document = b'{"groups":{"default":{"nodes":[{"key":"bound.test"}]}}}'
    with TemporaryDirectory() as root:
        path = Path(root) / "rift.lua"
        configure(path, {})
        with proxy(binary, path) as console:
            result = upload(console, document.ljust(32 * mib))
            assert result["skipped"] == [] and result["nodes"] == 1
            before = console.request()
            upload(console, b"", declared=32 * mib + 1, status=413)
            # Concatenated gzip members must share a single decompressed
            # budget. Reuse padding to avoid allocating 256 MiB in Python.
            padding = gzip.compress(b" " * mib)
            packed = padding * 255 + gzip.compress(document.ljust(mib))
            assert upload(console, packed)["ops"] == 0
            upload(console, packed + gzip.compress(b" "), replace=True, status=413)
            path.with_name("large.json").write_bytes(document.ljust(33 * mib))
            console.run("import large.json")
            path.with_name("large.json.gz").write_bytes(padding * 32 + gzip.compress(document))
            console.run("import large.json.gz")
            assert console.request() == before


def import_identities(binary):
    # A LuckPerms user can have a login name without any direct nodes.
    by_api = "12345678-4321-1234-3210-abcdefabcdef"
    by_file = "12345678-4321-1234-3210-000000000001"
    with TemporaryDirectory() as root:
        path = Path(root) / "rift.lua"
        configure(path, {"file": "permissions.json"})
        incoming = {"users": {by_api: {"username": "Alex", "nodes": []}}}
        other = {"users": {by_file: {"username": "Blair"}}}
        path.with_name("aliases.json").write_text(json.dumps(other))
        with proxy(binary, path) as console:
            revision = console.request()["revision"]
            result = upload(console, incoming)
            assert result["revision"] == revision and result["ops"] == 0
            assert upload(console, incoming)["revision"] == revision
            console.run("import aliases.json")
            assert "No changes." in console.run("import aliases.json")
            assert console.request()["revision"] == revision
            # A stale file must also roll back a name-only import.
            before = console.request()
            store = path.with_name("permissions.json")
            store.write_bytes(store.read_bytes() + b"\n")
            upload(console, {"users": {"a" * 32: {"username": "Ignored"}}}, status=409)
            assert console.request() == before
        with proxy(binary, path) as console:
            for name, uid in [("Alex", by_api), ("Blair", by_file)]:
                console.run(f"user {name} permission set grant.{name}")
                assert console.run(f"check {uid} grant.{name}").endswith(" = true")


def lifecycle(binary):
    with TemporaryDirectory() as root:
        path = Path(root) / "rift.lua"
        store = path.with_name("permissions.json")
        settings = {"file": store.name, "groups": {"default": {"permissions": {"read": True}}}}
        configure(path, settings)
        with proxy(binary, path) as console:
            assert not store.exists(), "configuration validation must not create a store"
            console.run("group staff create 20 Server Staff")
            console.run("group staff permission set admin.*")
            console.run("group staff permission set admin.stop false")
            console.run('group staff meta setprefix 42 "[On duty] "')
            console.run("track ranks create default staff")
            console.run("user Alice promote ranks server=hq")
            assert console.run("check Alice admin.kick server=hq").endswith(" = true")
            assert console.run("check Alice admin.stop server=hq").endswith(" = false")
            assert console.run("check Alice admin.kick server=lobby").endswith(" = undefined")
            assert json.loads(console.run("meta Alice server=hq"))["prefix"] == "[On duty] "
            before = console.request()
            console.run("group staff permission set admin.*")
            console.run("group default delete", False)
            assert console.request() == before
            assert store.is_file()
            if os.name == "posix":
                assert store.stat().st_mode & 0o077 == 0

        with proxy(binary, path) as console:
            assert console.run("check Alice admin.kick server=hq").endswith(" = true")
            assert console.request()["changes"] == before["changes"]
            configure(path, {"file": store.name, "access": {"test": {"typo": True}}})
            console.request("reload", False)
            assert console.run("check Alice read").endswith(" = true")
            configure(path, {"file": store.name})
            console.request("reload")
            assert console.run("check Alice read").endswith(" = undefined")
            assert console.run("check Alice admin.kick server=hq").endswith(" = true")
            console.run("user Alice demote ranks server=hq")
            assert console.run("check Alice admin.kick server=hq").endswith(" = undefined")

        # A failed atomic replacement must leave memory at the previous revision.
        store.unlink()
        with proxy(binary, path) as console:
            before = console.request()
            store.mkdir()
            console.run("user Bob permission set fly", False)
            assert console.request() == before
            assert console.metrics()["rift_permissions_save_failures_total"] == 1
            store.rmdir()
        store.write_text('{"version":1,"groups":{}}')
        result = subprocess.run([binary, "check", path], env={**os.environ, "RIFT_WEB_TOKEN": secrets.token_hex(32)},
                                capture_output=True, timeout=10)
        assert result.returncode == 1 and b"permission store" in result.stderr, result.stderr


def writers(binary):
    with TemporaryDirectory() as root:
        path = Path(root) / "first.lua"
        other = path.with_name("second.lua")
        store = path.with_name("grants.json")
        for cfg in (path, other):
            configure(cfg, {"file": store.name})
        with proxy(binary, path) as first, proxy(binary, other) as second, ThreadPoolExecutor(4) as pool:
            # Both processes loaded a missing store. The second writer must
            # never replace the first writer's grant with its stale snapshot.
            actions = ("perms user Alice permission set first", "perms user Bob permission set second")
            tasks = [pool.submit(c.request, line, None) for c, line in zip((first, second), actions)]
            results = [task.result() for task in tasks]
            assert sum(r.get("ok", False) for r in results) == 1, results
            loser = 1 if results[0].get("ok") else 0
            stale = (first, second)[loser]
            assert "changed on disk" in stale.request(actions[loser], False)["error"]
            stale.request("reload")
            stale.request(actions[loser])
            assert stale.run("check Alice first").endswith(" = true")
            assert stale.run("check Bob second").endswith(" = true")
            # Even a same-revision external replacement must be noticed.
            store.write_bytes(store.read_bytes() + b"\n")
            assert "changed on disk" in stale.run("user Bob permission set changed", False)
            stale.request("reload")
            before = stale.request()["revision"]
            # Concurrent edits and a reload must preserve every acknowledged edit.
            jobs = [pool.submit(stale.run, f"user Bob permission set kit.{i}") for i in range(32)]
            reload = pool.submit(stale.request, "reload")
            for job in jobs:
                assert "Updated permissions" in job.result()
            reload.result()
            now = stale.request()
            # Reloading the identical policy has no permission revision.
            assert now["revision"] == before + 32, now["revision"]
            nodes = now["users"]["Bob"]["nodes"]
            assert {n["key"] for n in nodes} == {"second"} | {f"kit.{i}" for i in range(32)}
            metrics = stale.metrics()
            assert metrics["rift_permissions_revision"] == now["revision"]
            assert metrics["rift_permissions_nodes"] == 34
            assert metrics["rift_permissions_saves_total"] == 33
            assert metrics["rift_permissions_save_failures_total"] == 3
            assert metrics["rift_permissions_ready"] == 1
            assert metrics["rift_permissions_replicated"] == 0
            assert all("{" not in key for key in metrics)
        with proxy(binary, path) as console:
            assert console.request()["users"] == now["users"]
            assert console.request()["changes"] == now["changes"]


def session_access(binary):
    """Run login, player commands and backend changes through the same authority."""
    from proxy import Backend, Player, configuration, offline, string, varint

    lobby, staff = Backend("lobby", -1), Backend("staff")
    try:
        with TemporaryDirectory() as root:
            path = Path(root) / "rift.lua"
            settings = {
                "file": "permissions.json",
                "groups": {
                    "helper": {
                        "permissions": {
                            "rift.perms.check": True,
                            "rift.perms.user.permission.set": True,
                            "staff.enter": True,
                            "staff.stop": False,
                        },
                        "prefix": "[Helper] ",
                    },
                },
                "users": {str(offline("Alice")): {"inherits": ["helper"]}},
                "access": {
                    "staff": {"permission": "staff.enter"},
                    "lobby": {"deny": [str(offline("Denied"))]},
                },
            }
            hooks = """
                web = {listen="127.0.0.1:0",token_env="RIFT_WEB_TOKEN"},
                on_login = function(p)
                    local perms = require("rift.permissions")
                    if p.name == "Alice" then
                        assert(perms.in_group(p.name, "helper"))
                        assert(perms.has(p.uuid, "staff.enter"))
                        assert(perms.check(p.name, "staff.stop") == false)
                        assert(perms.check(p.name, "staff.unknown") == nil)
                        assert(perms.meta(p.name, "prefix") == "[Helper] ")
                    end
                end,
            """
            path.write_text(configuration(lobby, staff, extra=hooks + "permissions=" + lua(settings)))
            with proxy(binary, path) as console:
                console.run("user Bob permission set prelogin")
                blocked = Player(console.listener, "Denied", 774)
                assert blocked.kicked and "Denied" not in lobby.players
                blocked.close()
                alice = Player(console.listener, "Alice", 774)
                assert not alice.kicked, alice.kicked
                bob = Player(console.listener, "Bob", 774)
                assert not bob.kicked, bob.kicked
                assert bob.where() == "lobby"
                persisted = json.loads(path.with_name("permissions.json").read_text())
                assert persisted["users"][offline("Bob").hex]["name"] == "Bob"
                assert "Bob" not in persisted["users"]
                assert console.request()["access"]["staff"]["permission"] == "staff.enter"
                console.run("user Bob permission set flight dimension=minecraft:the_end gamemode=creative")
                assert console.run("check Bob flight").endswith(" = undefined")

                def backend_packet(packet_id, body):
                    # The last uncompressed lobby connection belongs to Bob.
                    packet = varint(packet_id) + body
                    lobby.sockets[-1].sendall(varint(len(packet)) + packet)
                    assert bob.client.receive() == (packet_id, body)

                # Protocol 774 Respawn and Change Game Mode, observed in play.
                spawn = b"\x02" + string("minecraft:the_end") + bytes(8) + bytes([1, 255, 0, 0, 0, 0, 63, 1])
                backend_packet(80, spawn)
                assert console.run("check Bob flight").endswith(" = true")
                backend_packet(38, b"\x03" + bytes(4))
                assert console.run("check Bob flight").endswith(" = undefined")
                backend_packet(38, b"\x03\x3f\x80\x00\x00")
                assert console.run("check Bob flight").endswith(" = true")
                bob.command("perms user Bob permission set staff.enter")
                assert b"do not have permission" in bob.message()
                bob.command("server staff")
                assert b"cannot join" in bob.message() and bob.where() == "lobby"
                alice.command("perms user Bob permission set staff.stop")
                assert b"cannot grant" in alice.message()
                alice.command("perms user Bob permission set staff.enter server=lobby")
                assert b"Updated permissions" in alice.message()
                assert "user Bob permission set staff.enter" in console.run("log --actor Alice")
                bob.command("server staff")
                bob.moved()
                assert bob.where() == "staff"
                assert console.run("check Bob flight").endswith(" = undefined")
                alice.command("perms check Bob staff.enter")
                assert b" = undefined" in alice.message()
                console.request("reload")
                assert console.run("check Alice staff.enter").endswith(" = true")
                bob.close()
                alice.close()
            with proxy(binary, path) as console:
                assert console.run(f"check {offline('Bob')} prelogin").endswith(" = true")
                assert console.run("check Bob staff.enter server=lobby").endswith(" = true")
            assert not lobby.errors and not staff.errors, (lobby.errors, staff.errors)
    finally:
        lobby.close()
        staff.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    binary = parser.parse_args().binary.resolve()
    cases = sorted(FIXTURES.glob("resolve-*.json"))
    assert cases
    for fixture in cases:
        resolve_case(binary, json.loads(fixture.read_text()))
    print(f"Passed {len(cases)} permission resolution fixtures.")
    imports = import_cases(binary)
    assert imports
    print(f"Passed {imports} LuckPerms fixtures and gzip export.")
    mixed_import(binary)
    import_sizes(binary)
    import_identities(binary)
    print("Passed mixed LuckPerms imports, atomic replacements, upload limits and name bindings.")
    lifecycle(binary)
    print("Passed permission commands, reload, restart, audit and I/O rollback.")
    writers(binary)
    print("Passed competing writers, stale-file detection, concurrent edits and metrics.")
    session_access(binary)
    print("Passed Lua login, UUID binding, world contexts, in-game permissions and backend access.")


if __name__ == "__main__":
    main()
