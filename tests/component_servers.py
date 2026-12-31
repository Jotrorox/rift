#!/usr/bin/env python3
"""Run the C server-management fixture through the real component runner.

    sdk/c/build.sh tests/fixtures/guests/servers.c -o build/servers.wasm
    python tests/component_servers.py --binary ./rift --guest build/servers.wasm

Add --quic with aioquic installed to exercise a controller and two owners.
"""
import argparse
from contextlib import closing, contextmanager
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading

from managed_gyr import Proxy, await_condition, command, free_range


GRANTS = ("create", "remove", "start", "stop", "download", "control")
JAR = b"PK\x03\x04" + bytes(range(256)) * 100
DIGEST = hashlib.sha256(JAR).hexdigest()


def component(grants=GRANTS):
    imports = ",".join(f"'servers.{g}'" for g in grants) if grants is not None else ""
    allow = f",allow={{{imports}}}" if grants is not None else ""
    return f"components={{steward={{path='steward.wasm',http=true{allow}}}}},"


def invoke(node, action, body, *, ok=True):
    with closing(http.client.HTTPConnection("127.0.0.1", node.admin, timeout=6)) as connection:
        headers = {"Authorization": "Bearer " + node.env["RIFT_ADMIN_TOKEN"]}
        connection.request("POST", "/api/plugins/steward/" + action, body.encode(), headers)
        response = connection.getresponse()
        text = response.read().decode()
        assert response.status == (200 if ok else 409) and text, (action, response.status, text[:400])
        return text


def control(node, action, payload=None, *, ok=True):
    data = json.dumps({} if payload is None else payload)
    return invoke(node, "control/" + action, data, ok=ok)


def inventory(node, kind):
    return json.loads(control(node, kind))


@contextmanager
def artifact():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/game.jar":
                self.send_error(404)
                return
            self.server.requests += 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(JAR)))
            self.end_headers()
            self.wfile.write(JAR)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as mirror:
        mirror.requests = 0
        thread = threading.Thread(target=mirror.serve_forever, daemon=True)
        thread.start()
        try:
            yield mirror
        finally:
            mirror.shutdown()
            thread.join(3)


def local(binary, guest):
    with tempfile.TemporaryDirectory() as tmp, artifact() as mirror:
        root = Path(tmp)
        shutil.copyfile(guest, root / "steward.wasm")
        base = free_range(4)
        software = f"type='url',url='http://127.0.0.1:{mirror.server_port}/game.jar',sha256='{DIGEST}'"
        extra = f"""
            {component()}
            templates={{seed={{software={{{software}}}}}}},
            service_groups={{arena={{port_range={{{base+2},{base+3}}},instances=0,{command()}}}}},
        """
        proxy = Proxy(binary, root, base, "", "arena", extra)
        # No wildcard or partial grants can link the complete guest.
        for grants in [None, *[tuple(g for g in GRANTS if g != missing) for missing in GRANTS]]:
            proxy.path.write_text(proxy.source.replace(component(), component(grants)))
            result = subprocess.run([binary, "check", proxy.path], cwd=root, env=proxy.env,
                                    capture_output=True, timeout=10)
            assert result.returncode and b"linking failed" in result.stderr, result.stderr
        proxy.path.write_text(proxy.source)
        proxy.check()
        assert not mirror.requests and not list(root.rglob("starts"))
        with proxy.running():
            # The guest calls create during init. It must see a typed error
            # in both validation and startup, with no resulting allocation.
            assert inventory(proxy, "groups")["groups"][0]["instances"] == 0
            assert inventory(proxy, "servers")["servers"] == []
            assert inventory(proxy, "status")["connections"] is None
            assert "nodes" in inventory(proxy, "nodes")
            assert not inventory(proxy, "cluster")["enabled"]
            assert inventory(proxy, "plugins")["components"][0]["name"] == "steward"
            for op, args in (("maintenance", {"enabled": True}), ("drain", {"backend": "arena", "enabled": True}),
                             ("reload", {}), ("plugins", {"action": "restart", "name": "steward"})):
                assert "ungranted" in control(proxy, op, args, ok=False)
            for name in ("", "a" * 33, "arena peer", "arena\nstop", "arena/other", "arena\x00"):
                invoke(proxy, "create", name, ok=False)
            for op in ("shutdown", "console", "logs", "restore", "backup", "deploy", "reload", "permissions"):
                control(proxy, op, {"name": "arena"}, ok=False)
            for payload in ('[]', '{', '{"group":"arena","group":"arena"}', '{"group":null}',
                            '{"group":"arena","extra":false}', '{"group":"arena","peer":"bad peer"}',
                            '{"group":"arena\\u000astop"}', " " * 2049):
                invoke(proxy, "control/create", payload, ok=False)
            control(proxy, "servers", {"name": "arena"}, ok=False)
            control(proxy, "download", {"template": "seed", "refresh": "yes"}, ok=False)
            invoke(proxy, "download", "unknown", ok=False)
            assert not mirror.requests and inventory(proxy, "servers")["servers"] == []
            assert "queued" in invoke(proxy, "download", "seed")

            def downloaded():
                row = inventory(proxy, "templates")["software"][0]
                return row["job"] == "idle" and row["cached"] and row["sha256"] == DIGEST

            await_condition(downloaded)
            assert mirror.requests == 1
            assert "Created arena " in invoke(proxy, "create", "arena")
            proxy.wait("arena", "stopped")
            invoke(proxy, "start", "arena")
            old = proxy.wait("arena", "running")["pid"]
            control(proxy, "restart", {"name": "arena"})
            await_condition(lambda: proxy.state("arena").get("pid") not in (0, old))
            proxy.wait("arena", "running")
            with closing(proxy.player("Protected")) as player:
                for op in ("remove", "stop"):
                    assert "players" in invoke(proxy, op, "arena", ok=False)
                assert player.where() == "arena"
            await_condition(lambda: proxy.state("arena")["reservations"] == 0)
            invoke(proxy, "stop", "arena")
            proxy.wait("arena", "stopped")
            control(proxy, "group-stop", {"group": "arena"})
            invoke(proxy, "start", "arena", ok=False)
            control(proxy, "group-start", {"group": "arena"})
            proxy.wait("arena", "running")
            invoke(proxy, "remove", "arena")
            await_condition(lambda: not proxy.state("arena"))
            assert inventory(proxy, "groups")["groups"][0]["instances"] == 0
            # Additional control rights do not require new WIT imports.
            grants = (*GRANTS, "maintenance", "drain")
            proxy.path.write_text(proxy.source.replace(component(), component(grants)))
            proxy.request("reload")
            assert control(proxy, "maintenance", {"enabled": True}) == "true"
            assert inventory(proxy, "status")["maintenance"]
            assert control(proxy, "maintenance", {"enabled": False}) == "true"
            assert control(proxy, "drain", {"backend": "arena", "enabled": True}) == "true"
            assert control(proxy, "drain", {"backend": "arena", "enabled": False}) == "true"
            assert json.loads(invoke(proxy, "control/status", " " * 8190 + "{}"))["players"] == 0
            invoke(proxy, "control/status", " " * 8191 + "{}", ok=False)
    print("ok explicit server grants, inactive component denial, control schemas, installer and live supervision", flush=True)


def distributed(binary, guest):
    from bus_gyr import network
    from managed_groups import configs, operation, wait_for_slots
    from managed_peers import online, state
    from proxy import Backend

    with network(binary, ["alpha", "bravo", "charlie"]) as nodes, closing(Backend("lobby")) as lobby:
        alpha, bravo, charlie = nodes
        shutil.copyfile(guest, alpha.root / "steward.wasm")
        config = configs(nodes, free_range(4), lobby.port)
        # The same explicitly granted guest runs on two primary proxies.
        # Only alpha is a controller on the remote game owner.
        for node in (alpha, bravo):
            config[node] = config[node].replace("return {", "return {" + component())
        for node in nodes:
            node.start(config[node])
        wait_for_slots(alpha, "inactive")
        online(bravo, "inactive", "arena-2")
        target = {"group": "arena", "peer": "charlie"}
        control(bravo, "create", target, ok=False)
        control(alpha, "create", target)
        operation(alpha, "arena-2", "create")
        invoke(bravo, "start", "arena-2", ok=False)
        invoke(alpha, "start", "arena-2")
        operation(alpha, "arena-2", "start")
        state(charlie, "running", "arena-2")
        assert not (alpha.root / "alpha/arena-2").exists()
        control(alpha, "group-stop", target)
        operation(alpha, "arena-2", "group stop")
        state(charlie, "stopped", "arena-2")
        invoke(alpha, "remove", "arena-2")
        operation(alpha, "arena-2", "remove")
        assert inventory(alpha, "groups")["groups"][0]["instances"] == 0
    print("ok component controller grants and remote lifecycle receipts over QUIC", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--guest", type=Path, required=True)
    parser.add_argument("--quic", action="store_true", help="also test distributed host controls")
    args = parser.parse_args()
    local(args.binary.resolve(), args.guest.resolve())
    if args.quic:
        distributed(args.binary.resolve(), args.guest.resolve())
