#!/usr/bin/env python3
"""Check listener handover, rollback and group boundaries on the live HTTP API."""
from contextlib import closing
import argparse
import http.client
import json
from pathlib import Path
import socket
import tempfile

from admin_gyr import ADMIN, OBSERVER, WEB, configuration, digest, run
from managed_gyr import await_condition, command as child_command, free_range
from minecraft import concurrent_action
from proxy import Player


def listening(port):
    with socket.socket() as test:
        test.settimeout(1)
        return test.connect_ex(("127.0.0.1", port)) == 0


def rebind(binary, root):
    root.mkdir()
    original = configuration()
    with run(binary, root, original) as p:
        old = p.ports.copy()
        services = p.cli("status")["services"]
        for name in ("web", "status", "admin"):
            assert services[name] == f"127.0.0.1:{old[name]}"
        assert services["metrics"] is None
        first = free_range(4)
        candidate = original.replace('listen = "127.0.0.1:0", token_env', f'listen = "127.0.0.1:{first}", token_env')
        candidate = candidate.replace('listen = "127.0.0.1:0", metrics', f'listen = "127.0.0.1:{first+1}", metrics')
        candidate = candidate.replace("return {", f'return {{ metrics = "127.0.0.1:{first+2}",')
        p.http("/api/config/validate", method="POST", body=candidate)
        assert not listening(first) and p.cli("status")["services"] == services
        # The first new endpoint can bind, but the last one cannot. The
        # operator should receive a useful error from the original endpoint.
        with socket.create_server(("127.0.0.1", first + 2)):
            result = p.save(candidate, digest(original), expected=400)
            assert "cannot listen for metrics" in result["error"], result
            assert p.path.read_text() == original and p.cli("status")["services"] == services
            assert p.http("/status", None, service="status")["ready"]
            await_condition(lambda: not listening(first) and not listening(first + 1))
        # A request queued against a retired socket must not reach a new role.
        with socket.create_connection(("127.0.0.1", old["web"]), timeout=2) as stale:
            stale.sendall(b"GET /api/status HTTP/1.1\r\nHost: localhost\r\n")
            assert p.save(candidate, digest(original))["applied"]
            try:
                stale.sendall(("Authorization: Bearer " + WEB + "\r\n\r\n").encode())
                assert b"200 OK" not in stale.recv(2048)
            except (ConnectionResetError, BrokenPipeError):
                pass
        p.ports.update(web=first, status=first + 1, metrics=first + 2)
        assert p.http("/api/status")["generation"] == 2
        assert p.http("/status", None, service="status")["ready"]
        with closing(http.client.HTTPConnection("127.0.0.1", first + 2, timeout=4)) as conn:
            conn.request("GET", "/metrics")
            assert b"rift_players_active 0" in conn.getresponse().read()
        await_condition(lambda: not listening(old["web"]) and not listening(old["status"]))
        assert p.cli("status")["listeners"][0]["address"] == f"127.0.0.1:{old['listening']}"
        assert p.ports["admin"] == old["admin"]
        changed = candidate.replace(f":{first}\"", ':{swap}"').replace(f":{first+1}\"", f":{first}\"").replace(':{swap}"', f":{first+1}\"")
        assert p.save(changed, digest(candidate))["applied"]
        p.ports.update(web=first + 1, status=first)
        p.http("/api/status", None, service="status", expected=404)
        assert p.http("/api/access")["name"] == "web"
        reduced = 'return { listeners={public="127.0.0.1:0"},backends={lobby="127.0.0.1:25566",games="127.0.0.1:25567"},routes={public="lobby"},admin={listen="127.0.0.1:0"} }'
        assert p.save(reduced, digest(changed))["applied"]
        await_condition(lambda: not any(listening(first + i) for i in range(3)))
        assert p.cli("status")["services"]["web"] is None
        result = p.http("/api/config", ADMIN, service="admin", method="PUT", body=original,
                        headers={"If-Match": f'"{digest(reduced)}"'})
        assert result["applied"]
        addresses = p.cli("status")["services"]
        p.ports.update({key: int(value.rsplit(":", 1)[1]) for key, value in addresses.items() if value})
        assert p.http("/api/status")["generation"] == 5
    print("ok: bind preflight, rollback, stale clients, role swap, disable and re-enable on live services")


def scopes(binary, root):
    root.mkdir()
    base = free_range(5)
    extra = f"""service_groups={{
        red={{instances=2,port_range={{{base+2},{base+3}}},{child_command()}}},
        blue={{instances=1,port_range={{{base+4},{base+4}}},{child_command()}}}
    }},backups={{directory="backups"}}, """
    allowed = '"read","servers","console","logs","audit","transfer","drain","backups","files"'
    source = configuration(base, base+1).replace("return {", "return {" + extra)
    source = source.replace('permissions = { "read" }', 'groups={"red"},permissions={' + allowed + '}')
    source = source.replace('public = "lobby"', 'public = {["*"]="red", ["blue.test"]="blue"}')
    with run(binary, root, source) as p:
        def read(name):
            return p.http("/api/" + name, OBSERVER)

        assert read("access")["groups"] == ["red"]
        assert read("files") == {"templates": False, "servers": ["red", "red-2"]}
        for missing in ("lobby", "unknown", "red-2"):
            p.http("/api/config/validate", method="POST", body=source.replace('groups={"red"}', 'groups={"'+missing+'"}'), expected=400)
        p.http("/api/config/validate", method="POST", body=source.replace(allowed, '"config"'), expected=400)
        for endpoint in ("status", "servers", "groups", "templates", "metrics.json", "metrics", "backups"):
            text = json.dumps(read(endpoint))
            assert "blue" not in text and "lobby" not in text, (endpoint, text)
        state = read("status")
        assert not state["routes"] and state["listeners"][0]["default_backend"] is None
        assert not {"fallbacks", "hubs", "initial"} & state.keys()
        assert p.command("templates", OBSERVER) == read("templates") == {"sources": [], "software": [], "templates": []}
        assert {s["name"] for s in state["backends"]} == {"red", "red-2"}
        assert {s["name"] for s in read("servers")["groups"]} == {"red"}
        assert p.command("drain red-2 on", OBSERVER)["ok"]
        assert p.command("drain red-2 off", OBSERVER)["ok"]
        for line in ("stop blue", "start lobby", "drain blue on", "console blue op somebody",
                     "group stop blue", "group mode blue dev", "create blue", "remove blue", "logs blue",
                     "backup blue", "backups forget blue all", "restore blue", "backups blue", "move blue peer",
                     "node drain peer", "broadcast hello", "nodes", "warm", "download missing", "directory", "plugins"):
            p.command(line, OBSERVER, expected=403)
        for endpoint in ("nodes", "directory", "directory/X", "plugins", "backups/blue",
                         "files/servers/blue/", "files/templates/"):
            p.http("/api/" + endpoint, OBSERVER, expected=403)
        with closing(Player(p.ports["listening"], "OperatorTest", 769)) as player:
            assert player.where() == "red"
            assert read("players")["players"][0]["name"] == "OperatorTest"
            p.command("transfer OperatorTest blue", OBSERVER, expected=403)
            with concurrent_action(p.command, "transfer OperatorTest red-2", OBSERVER) as response:
                player.moved()
            assert response.result()["ok"]
            assert player.where() == "red-2"
            await_condition(lambda: read("players")["players"][0]["server"] == "red-2")
            with concurrent_action(p.command, "transfer OperatorTest blue") as response:
                player.moved()
            assert response.result()["ok"]
            assert player.where() == "blue"
            await_condition(lambda: not read("players")["players"])
            p.command("transfer OperatorTest red", OBSERVER, expected=403)
            p.command("message OperatorTest no", OBSERVER, expected=403)
            p.command("kick OperatorTest no", OBSERVER, expected=403)
        events = read("audit")["events"]
        assert events and all(e["actor"] == "viewer" for e in events)
        assert any(e["status"] == 403 for e in events)
        none = source.replace('groups={"red"}', 'groups={}')
        assert p.save(none, digest(source))["applied"]
        assert read("access")["groups"] == [] and read("servers") == {"groups": [], "servers": []}
        assert read("status")["backends"] == []
        p.command("stop red", OBSERVER, expected=403)
    print("ok: operator group boundaries on reads, actions, metrics, files, audit and both ends of a transfer")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as work:
        rebind(args.binary.resolve(), Path(work) / "live")
        scopes(args.binary.resolve(), Path(work) / "scopes")
