#!/usr/bin/env python3
"""Reload, admission and session hooks with independent protocol-774 peers."""

import argparse
from contextlib import ExitStack, closing
import io
import os
from pathlib import Path
import signal
import socket
import subprocess
import tempfile
import threading
import time

from admin_gyr import VARIABLES, configuration, run
from minecraft import Client, login_start, read_varint, status, string
from network_wire import Backend, NetworkClient
from proxy import Backend as Server, offline


def eventually(read, valid, timeout=6):
    end = time.monotonic() + timeout
    while True:
        value = read()
        if valid(value):
            return value
        assert time.monotonic() < end, value
        time.sleep(.025)


def source(lobby, games, extra=""):
    return configuration(lobby.port, games.port).replace("return {", """return {
    translation = {detect=false},
    network = { initial={"lobby"}, hubs={"lobby"} },
    """ + extra, 1)


class Discovery(Server):
    def session(self, sock):
        client = Client.__new__(Client)
        client.socket, client.reader, client.threshold = sock, sock.makefile("rb"), None
        client.deadline = time.monotonic() + 6
        with client.reader:
            handshake = io.BytesIO(client.receive()[1])
            protocol = read_varint(handshake)
            handshake.read(read_varint(handshake) + 2)
            state = read_varint(handshake)
            self.handshakes.append((state, protocol))
            assert client.receive()[0] == 0
            if state == 1:
                client.send(0, string('{"description":"backend","version":{"protocol":767,"name":"1.21.1"}}'))
                client.send(*client.receive())
            else:
                assert state == 2
                client.send(0, string('{"text":"End of protocol probe"}'))


def defaults(binary, root, lobby, games):
    with closing(Discovery("probe")) as backend, run(binary, root, configuration(backend.port)) as proxy:
        port = proxy.ports["listening"]
        with Client(port, 2, 774) as client:
            client.send(0, login_start("Example", offline("Example"), 774))
            assert client.receive()[0] == 0
        assert backend.handshakes == [(1, 774), (2, 767)], (backend.handshakes, backend.errors)
        response = status(port)
        assert response["version"] == {"name": "Rift", "protocol": 774}, response
        assert response["players"]["online"] == 0 and len(backend.handshakes) == 2


def protections(binary, root, lobby, games):
    path = root / "rift.lua"
    local = configuration(lobby.port, games.port)
    normal = local.replace("authentication = {allow_offline_hooks = true},", "")

    def rejected(cfg, expected, **settings):
        path.write_text(cfg)
        check = subprocess.run([binary, "check", path], cwd=root, env=os.environ | VARIABLES | settings,
                               capture_output=True, timeout=10, text=True)
        assert check.returncode != 0 and expected in check.stderr, (check.returncode, check.stderr)

    rejected('rift.on("join",function(p) end)\n' + normal, "authentication.online_mode")
    rejected(local.replace('public = "127.0.0.1:0"', 'public = "0.0.0.0:25565"'), "loopback game listeners")
    rejected(normal.replace("return {", 'return {maintenance_permission="staff.*",'), "single permission")
    online = normal.replace("return {", 'return {authentication={online_mode=true},forwarding={mode="velocity"},')
    rejected(online, "session-test build", RIFT_TEST_SESSION_URL="http://127.0.0.1:23456/check",
             RIFT_FORWARDING_SECRET="a" * 64)
    for hook, setting, limited in (("route", "", True), ("status", "", True), ("route", "rate_limit=false,", False)):
        text = f'rift.on("{hook}",function(ctx) end)\n' + normal.replace("return {", "return {" + setting)
        with run(binary, root, text) as proxy, ExitStack() as stack:
            for _ in range(80):
                stack.enter_context(socket.create_connection(("127.0.0.1", proxy.ports["listening"]), timeout=2))
            metrics = eventually(proxy.metrics, lambda m: m["rift_connections_total"] >= 80)
            assert (metrics["rift_rate_limited_total"] > 0) == limited, (hook, setting, metrics)


def reload_and_admission(binary, root, lobby, games):
    cfg = source(lobby, games, """
    maintenance_permission="staff.maintenance",
    permissions={users={Admin={permissions={["staff.*"]=true}}}},
    """)
    with run(binary, root, cfg) as proxy:
        def reload(text, generation):
            proxy.path.write_text(text)
            if hasattr(signal, "SIGHUP"):
                proxy.child.send_signal(signal.SIGHUP)
            else:
                proxy.command("reload")
            return eventually(lambda: proxy.http("/api/status"), lambda s: s["generation"] == generation)

        proxy.command("maintenance on")
        proxy.command("drain games on")
        assert reload(cfg + "\n--generation two", 2)["maintenance"]
        assert proxy.metrics(backend="games")["rift_backend_draining"] == 1
        with NetworkClient(proxy.ports["listening"], "Admin") as client:
            client.joined("lobby")
        with NetworkClient(proxy.ports["listening"], "Guest") as client:
            assert b"maintenance" in client.until("disconnect")
        proxy.command("maintenance off")
        proxy.command("drain games off")
        assert not reload(cfg.replace("return {", 'return {maintenance=true, draining={"games"},', 1), 3)["maintenance"]
        assert proxy.metrics(backend="games")["rift_backend_draining"] == 0
        with NetworkClient(proxy.ports["listening"], "Guest") as client:
            client.joined("lobby")


HOOKS = """
local events, route, host = "", "", ""
rift.on("route", function(c)
    assert(c.hostname == "" and c.protocol == 0)
    assert(c.peer_addr == c.peer_ip .. ":" .. c.peer_port)
    assert(c.local_addr == c.local_ip .. ":" .. c.local_port)
    route = c.listener .. " " .. c.peer_addr .. " " .. c.local_addr
end)
rift.on("handshake", function(c)
    host = c.hostname .. " " .. tostring(c.protocol)
end)
rift.on("login", function(p)
    if p.name == "Blocked" then return {deny="Login refused"} end
end)
rift.on("join", function(p)
    events = events .. "join:" .. p.name .. ":" .. p.server .. "|"
end)
rift.on("before_transfer", function(p)
    events = events .. "before:" .. p.server .. ":" .. p.target .. ":" .. p.reason .. "|"
    if p.target == "blocked" then return {deny="No access to this hub."} end
end)
rift.on("after_transfer", function(p)
    assert(p.previous_server == p.server)
    events = events .. "after:" .. p.server .. ":" .. p.target .. ":" .. p.reason .. ":" .. tostring(p.success) .. "|"
end)
rift.on("disconnect", function(p)
    events = events .. "left:" .. p.name .. ":" .. p.reason .. "|"
end)
rift.command("events", {console=true,run=function(ctx) return "log " .. events end})
rift.command("routed", {console=true,run=function(ctx) return "route " .. route .. " handshake " .. host end})
"""


def pending_world(binary, root, lobby, games):
    """Keep the original transfer outcome intact until its world is usable."""
    first, second = threading.Event(), threading.Event()
    lobby.before_join = lambda: first.wait(10)
    games.before_join = lambda: second.wait(10)
    with run(binary, root, HOOKS + source(lobby, games)) as proxy, ExitStack() as stack:
        client = stack.enter_context(NetworkClient(proxy.ports["listening"], "Waiting"))
        stack.callback(first.set)
        stack.callback(second.set)
        client.read_timeout = 4

        def finish_configuration(transitions):
            while client.phase != "play" or client.transitions < transitions:
                assert client.next_packet()[0] != "disconnect"
            assert client.joins == ([11] if transitions else [])

        def events():
            return proxy.command("plugins run events")["message"].strip()

        finish_configuration(0)
        proxy.command("transfer Waiting games")
        client.until("message", b"world to load")
        assert events() == "log" and not games.connections
        first.set()
        client.joined("lobby")
        client.command("server games")
        finish_configuration(1)
        client.command("server lobby")
        client.until("message", b"world to load")
        expected = "log join:Waiting:lobby|before:lobby:games:command|"
        assert events() == expected and len(lobby.connections) == 1
        second.set()
        client.joined("games")
        client.probe("games")
        assert events() == expected + "after:lobby:games:command:true|"


def sessions(binary, root, lobby, games):
    cfg = source(lobby, games).replace('hubs={"lobby"}', 'hubs={"blocked","lobby"}')
    cfg = cfg.replace("backends = {", f'backends = {{ blocked = "127.0.0.1:{lobby.port}",')
    with run(binary, root, HOOKS + cfg) as proxy:
        def output(command="events"):
            return proxy.command("plugins run " + command)["message"].strip()

        port = proxy.ports["listening"]
        with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
            address = f"127.0.0.1:{sock.getsockname()[1]}"
            expected = f"route public {address} 127.0.0.1:{port} handshake"
            eventually(lambda: output("routed"), lambda s: s == expected)

        with NetworkClient(port, "Blocked") as client:
            assert b"Login refused" in client.until("disconnect")
        expected = "log left:Blocked:session_closed|"
        eventually(output, lambda s: s == expected)
        lobby.config_ban = "Rejected during configuration"
        with NetworkClient(port, "NoWorld") as client:
            assert b"Rejected during configuration" in client.until("disconnect")
        lobby.config_ban = None
        expected += "left:NoWorld:session_closed|"
        eventually(output, lambda s: s == expected)
        with NetworkClient(port, "Tester") as client:
            client.joined("lobby")
            expected += "join:Tester:lobby|"
            eventually(output, lambda s: s == expected)
            assert output("routed").endswith("handshake localhost 774")
            games.login_ban = "Full"
            client.command("server games")
            client.until("message", b"refused")
            client.probe("lobby")
            expected += "before:lobby:games:command|after:lobby:games:command:false|"
            assert output() == expected
            games.login_ban = None
            client.command("server games")
            client.joined("games")
            expected += "before:lobby:games:command|after:lobby:games:command:true|"
            eventually(output, lambda s: s == expected)
            # A manual denial stops the command before any reservation.
            # Recovery below may skip that same hub and use the next one.
            client.command("hub")
            client.until("message", b"No access to this hub.")
            client.probe("games")
            expected += "before:games:blocked:command|"
            assert output() == expected
            proxy.command("transfer Tester lobby")
            client.joined("lobby")
            expected += "before:games:lobby:admin|after:games:lobby:admin:true|"
            eventually(output, lambda s: s == expected)
            client.command("server blocked")
            client.until("message", b"No access to this hub.")
            client.probe("lobby")
            expected += "before:lobby:blocked:command|"
            assert output() == expected
            client.command("server games")
            client.joined("games")
            client.send(0x15, string("rift:ban"))
            client.joined("lobby")
            expected += "before:lobby:games:command|after:lobby:games:command:true|"
            expected += "before:games:blocked:kick|before:games:lobby:kick|after:games:lobby:kick:true|"
            eventually(output, lambda s: s == expected)
            client.command("server games")
            client.joined("games")
            client.send(0x15, string("rift:fail"))
            client.joined("lobby")
            expected += "before:lobby:games:command|after:lobby:games:command:true|"
            expected += "before:games:blocked:recovery|before:games:lobby:recovery|after:games:lobby:recovery:true|"
            eventually(output, lambda s: s == expected)
            games.config_ban = "Policy"
            client.command("server games")
            client.until("disconnect")
            expected += "before:lobby:games:command|after:lobby:games:command:false|"
        eventually(output, lambda s: s == expected + "left:Tester:session_closed|")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    binary = parser.parse_args().binary.resolve()
    for test in (defaults, protections, reload_and_admission, pending_world, sessions):
        with (tempfile.TemporaryDirectory(prefix="rift-session-") as root,
              closing(Backend("lobby", 11)) as lobby,
              closing(Backend("games", 22)) as games):
            test(binary, Path(root), lobby, games)
            print("ok:", test.__name__, flush=True)


if __name__ == "__main__":
    main()
