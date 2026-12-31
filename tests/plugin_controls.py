#!/usr/bin/env python3
"""Exercise asynchronous Lua receipts and operator controls on a persistent primary."""
import argparse
from contextlib import closing
import http.client
import json
from pathlib import Path
import tempfile

from managed_gyr import Proxy, await_condition, command, free_range
from proxy import Backend


SCRIPT = r'''
local servers = require("rift.servers")
local started = rift.clock()
assert(started >= 0 and rift.time() > 1700000000)
local ok, count = rift.try(function(x) return x + 1 end, 2)
assert(ok and count == 3 and not rift.try(servers.create, "arena"))
local replies = {}
rift.on("message", function(m)
    if m.subject == "test.lifecycle" then
        servers.stop("missing", "_INBOX.callback")
        return
    end
    replies[m.subject] = m.payload
end)
rift.command("receipt", {console=true,run=function(ctx)
    return replies[ctx.args] or "pending"
end})
rift.command("submit", {console=true,run=function(ctx)
    assert(rift.enabled and rift.clock() > started)
    local op = ctx.args
    if op == "bad" then return servers.start("arena peer") end
    if op == "flags" then
        assert(servers.download("missing") == false)
        assert(servers.sync("missing") == false)
        return "ok"
    end
    if op == "download" then return servers.download("missing", "_INBOX.download") end
    if op == "remove" then return servers.remove("arena", "_INBOX.removed") end
    if op == "full" then
        local last
        for i = 1, 64 do last = servers.stop("missing") end
        local accepted, why = rift.try(servers.create, "arena")
        assert(not accepted and why:find("queue is full"))
        return last
    end
    if op == "burst" then
        local first = servers.create("arena")
        local second = servers.create("arena")
        assert(first ~= second)
        return first .. " " .. second
    end
    if op == "create" or op == "start" or op == "stop" then return servers[op]("arena") end
    return servers.create("arena", op)
end})
'''


def script(binary):
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        port = free_range(3)
        p = Proxy(binary, root, port, "", "arena", f"""
          authentication={{allow_offline_hooks=true}},
          messaging={{subscriptions={{{{subject='_INBOX.>',scope='local'}},{{subject='test.lifecycle'}}}}}},
          service_groups={{arena={{port_range={{{port+2},{port+2}}},instances=0,{command()}}}}},
        """)
        source = SCRIPT + p.source
        for op in ("create", "start", "remove", "stop"):
            p.path.write_text(f'rift.servers.{op}("arena")\n' + source)
            p.check(False)
        # A protected call cannot reset or swallow the interpreter budget.
        p.path.write_text('rift.try(function() while true do end end)\n' + source)
        p.check(False)
        p.path.write_text(source)
        p.check()
        assert not list(root.rglob("starts"))

        def submit(op):
            return p.request("plugins run submit " + op)["message"]

        def receipt(address, ok=True):
            def check():
                result = p.request("plugins run receipt " + address)["message"]
                if result == "pending":
                    return None
                body = json.loads(result)
                assert body["ok"] is ok, body
                return body["data" if ok else "error"]
            return await_condition(check)

        with p.running():
            for value in ("bad", "rift.control.reload", "_INBOX.*", "_INBOX.a..b", "_INBOX.decision.1",
                          "_INBOX." + "a" * 250):
                p.request("plugins run submit " + value, success=False)
            assert submit("flags") == "ok" and not p.state("arena")
            p.request("bus publish test.lifecycle")
            assert receipt("_INBOX.callback", ok=False)
            assert receipt(submit("full"), ok=False) and not p.state("arena")
            assert "Unknown" in receipt(submit("download"), ok=False)
            first, second = submit("burst").split()
            assert first.startswith("_INBOX.rift.lua.") and second.startswith("_INBOX.rift.lua.")
            assert "Created arena " in receipt(first)
            assert "No free" in receipt(second, ok=False)
            p.wait("arena", "stopped")
            assert "Start" in receipt(submit("start"))
            p.wait("arena", "running")
            with closing(p.player("Visitor")):
                assert "players" in receipt(submit("stop"), ok=False)
            await_condition(lambda: p.state("arena")["reservations"] == 0)
            assert receipt(submit("stop"))
            p.wait("arena", "stopped")
            address = submit("remove")
            assert address == "_INBOX.removed" and receipt(address)
            await_condition(lambda: not p.state("arena"))
            entries = [json.loads(line) for line in (root / "rift.lua.records/audit.jsonl").read_text().splitlines()]
            assert any(r["actor"] == "lua:operator:admin" and r["action"] == "control.create"
                       and r["target"] == "arena" and r["status"] == 200 for r in entries)
    print("ok Lua lifecycle receipts, failure reasons, reply validation and callback isolation", flush=True)


PLUGIN = r'''
assert(rift.enabled)
assert(not pcall(rift.servers.control, "status", {}))
rift.on("http", function(ctx)
    local op = ctx.path:sub(2)
    if op == "direct" then return {json={receipt=rift.servers.create("arena")}} end
    local ok, value = pcall(rift.servers.control, op, ctx.body)
    if not ok then return {status=409, body=value} end
    return {json=value}
end)
'''


def call(p, op, payload=None, *, ok=True):
    with closing(http.client.HTTPConnection("127.0.0.1", p.admin, timeout=5)) as connection:
        data = payload if isinstance(payload, str) else json.dumps(payload or {})
        connection.request("POST", "/api/plugins/steward/" + op, data,
                           {"Authorization": "Bearer " + p.env["RIFT_ADMIN_TOKEN"]})
        response = connection.getresponse()
        text = response.read().decode()
        assert response.status == (200 if ok else 409), (op, response.status, text)
        return json.loads(text) if ok else text


def component(binary, *, restricted=False):
    with tempfile.TemporaryDirectory() as folder, closing(Backend("lobby")) as lobby:
        root = Path(folder)
        plugin = root / "plugins/steward"
        plugin.mkdir(parents=True)
        (plugin / "init.lua").write_text(PLUGIN)
        port = free_range(3)
        grants = ("servers.control", "servers.create", "servers.start", "servers.stop", "servers.remove",
                  "servers.drain", "servers.maintenance", "servers.reload", "players.transfer",
                  "players.list", "servers.cluster", "servers.plugin-logs", "servers.plugin-restart")
        imports = ",".join(repr(g) for g in grants)
        p = Proxy(binary, root, port, f"lobby='127.0.0.1:{lobby.port}'", "lobby", f"""
          authentication={{allow_offline_hooks=true}},
          service_groups={{arena={{port_range={{{port+2},{port+2}}},instances=0,{command()}}}}},
          components={{steward={{path='plugins/steward/init.lua',trusted=true,http=true,allow={{{imports}}}}}}},
        """)
        if restricted:
            p.path.write_text(SCRIPT + p.source.replace("admin={", "admin={permissions={'read','execute','http','shutdown'},"))
            with p.running():
                assert call(p, "status")["players"] == 0
                for op, args in (("nodes", {}), ("maintenance", {"enabled": True}),
                                 ("drain", {"backend": "lobby", "enabled": True}),
                                 ("reload", {}), ("create", {"group": "arena"}),
                                 ("plugins", {"action": "restart", "name": "steward"})):
                    assert "operator" in call(p, op, args, ok=False)
                p.request("plugins run submit create", success=False)
                assert not call(p, "servers")["servers"]
            print("ok authenticated operator grants also constrain extensions", flush=True)
            return
        p.path.write_text(p.source.replace(imports, "'servers.drain'"))
        p.check(False)
        p.path.write_text(p.source.replace(imports, "'servers.control'"))
        p.check()
        with p.running():
            assert call(p, "status")["connections"] is None
            assert "nodes" in call(p, "nodes")
            assert not call(p, "cluster")["enabled"]
            assert call(p, "plugins", {"action": "status", "name": "steward"})["running"]
            for op, args in (("reload", {}), ("create", {"group": "arena"}), ("maintenance", {"enabled": True}),
                             ("drain", {"backend": "lobby", "enabled": True}),
                             ("transfer", {"target": "Visitor", "backend": "lobby"}),
                             ("cluster", {"command": "remove", "args": ["other"]}),
                             ("cluster", {"command": "players"}),
                             ("plugins", {"action": "logs", "name": "steward"}),
                             ("plugins", {"action": "restart", "name": "steward"})):
                assert "ungranted" in call(p, op, args, ok=False)
            p.path.write_text(p.source)
            p.request("reload")
            for op, args in (("status", {"extra": True}), ("nodes", {"name": "local"}),
                             ("status", '{"limit":1,"limit":2}'),
                             ("cluster", '{"command":"status","command":"remove"}'),
                             ("plugins", '{"action":"status","action":"restart","name":"steward"}'),
                             ("drain", {"backend": "lobby", "enabled": "true"}),
                             ("maintenance", {"enabled": True, "extra": 0}), ("reload", {"force": True}),
                             ("cluster", {"command": "backup", "args": ["file"]}),
                             ("cluster", {"command": "add", "args": ["two words"]}),
                             ("plugins", {"action": "list", "name": "steward"}),
                             ("plugins", {"action": "restart"}), ("shutdown", {})):
                call(p, op, args, ok=False)
            assert call(p, "maintenance", {"enabled": True})
            assert call(p, "status")["maintenance"]
            assert call(p, "maintenance", {"enabled": False})
            assert call(p, "drain", {"backend": "lobby", "enabled": True})
            assert call(p, "status")["backend_states"][0]["state"] == "draining"
            assert call(p, "drain", {"backend": "lobby", "enabled": False})
            assert "Created arena " in call(p, "direct")["receipt"]
            assert "Start" in call(p, "start", {"name": "arena"})
            p.wait("arena", "running")
            with closing(p.player("Visitor")) as player:
                assert player.where() == "lobby"
                row, = call(p, "status", {"limit": 1})["connections"]
                assert row["name"] == "Visitor"
                assert call(p, "transfer", {"backend": "arena", "connection_id": row["connection_id"]})
                player.moved()
                assert player.where() == "arena"
            await_condition(lambda: p.state("arena")["reservations"] == 0)
            assert call(p, "stop", {"name": "arena"})
            p.wait("arena", "stopped")
            assert call(p, "remove", {"name": "arena"})
            await_condition(lambda: not p.state("arena"))
            assert "lines" in call(p, "plugins", {"action": "logs", "name": "steward"})
            # Neither operation can wait for this same HTTP callback.
            before = call(p, "status")["generation"]
            assert call(p, "reload")
            await_condition(lambda: p.request(endpoint="/api/status")["generation"] > before)
            assert call(p, "plugins", {"action": "restart", "name": "steward"})
            def restarted():
                row, = p.request(endpoint="/api/plugins")["components"]
                return row["running"] and row["restarts"] >= 2
            await_condition(restarted)
            assert not call(p, "status")["maintenance"]
            entries = [json.loads(line) for line in (root / "rift.lua.records/audit.jsonl").read_text().splitlines()]
            assert any(r["actor"] == "plugin:steward" and r["action"] == "control.drain"
                       and r["target"] == "lobby" and r["status"] == 200 for r in entries)
    print("ok LuaJIT control grants, inventory, drain, transfer, receipts, reload and self restart", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    binary = parser.parse_args().binary.resolve()
    script(binary)
    component(binary)
    component(binary, restricted=True)
