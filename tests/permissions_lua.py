"""Audit permission edits from Lua jobs, operator requests and real player sessions."""
import argparse
import os
import secrets
import time
from contextlib import ExitStack
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from host_services import service, source
from permissions_gyr import Console, proxy
from proxy import Backend, Player, offline
from script_gyr import check

HOOKS = r'''
local p = require("rift.permissions")
assert(not pcall(p.apply, {"group","startup","create"}))
assert(not pcall(p.compiled, "Alice"))
local function edit(args)
    local revision = p.revision()
    local r = p.apply(args)
    assert(r.changed and not r.queued and r.revision == revision + 1 and p.revision() == r.revision)
end
local function denied(args)
    local before = p.revision()
    local ok = pcall(p.apply, args)
    assert(not ok and before == p.revision())
end
rift.after(10, function()
    local before = p.revision()
    for i = 1,64 do assert(not pcall(p.apply, {"export", "export.json"})) end
    local ok, err = pcall(p.apply, {"group","excess","create"})
    assert(not ok and tostring(err):find("limit") and before == p.revision())
    print("budget enforced")
end)
local function validate()
    local fields = p.profile("Ada")
    assert(fields.primary_group == "member" and fields.meta.motto == 'A "quoted" path \\ ok')
    assert(p.in_group("Ada", "member") and p.meta("Ada", "motto") == fields.meta.motto)
    assert(p.track("rank")[2] == "member" and p.track("unknown") == nil)
    assert(p.compiled_group("member").entries[1] and not p.compiled_group("missing"))
    assert(p.compiled("Ada").primary_group == "member")
    assert(p.check("Ada", "kits.build", {server="lobby", region="east"}) == true)
    assert(p.has("Ada", "kits.build", {server="lobby", region={"east", "west"}}))
    assert(p.check("Ada", "kits.build", {server="lobby"}) == nil)
    assert(p.check("Ada", "kits.build", {server="staff", region="east"}) == nil)
    assert(not pcall(p.check, "Ada", "kits.build", {server=false}))
    assert(#p.nodes("user", "Ada") == 2 and #p.nodes("group", "member") == 1)
    assert(not p.nodes("user", "Gone"))
    for _,g in ipairs(p.groups()) do
        if g.name == "member" then
            assert(g.weight == 45 and g.display_name == "Member Club")
            return
        end
    end
    error("missing group")
end
rift.every("setup", 100, function(ctx)
    assert(rift.cancel(ctx.id))
    if not p.compiled_group("member") then
        denied({"group", "two words", "create"})
        denied({"export", "export.json"})
        denied({"import", "stolen.json"})
        denied({"group", "bad", "create", 2, string.rep('"', 514)})
        denied({"user", "Ada", "permission", "set", "bad\nrule", true})
        denied({"user", "Ada", "permission", "set", "a false server=games", true})
        denied({[1]="group", [3]="skip"})
        denied({x="group"})
        denied("group Wrong create")
        denied({"group", "configured", "delete"})
        edit({"group", "member", "create", 45, "Member Club"})
        edit({"group", "member", "permission", "set", "kits.build", true, "server=lobby", "region=east"})
        edit({"track", "rank", "create", "default", "member"})
        edit({"user", "Ada", "promote", "rank"})
        edit({"user", "Ada", "meta", "set", "motto", 'A "quoted" path \\ ok'})
        local same = p.apply({"user", "Ada", "meta", "set", "motto", 'A "quoted" path \\ ok'})
        assert(not same.changed and not same.queued and same.revision == p.revision())
    end
    validate()
    print("permissions ready")
end)
rift.command("alter", {console=true, run=function(ctx)
    local args = {"user", "Bob", "permission", "set", ctx.args, true}
    return pcall(p.apply, args) and "accepted" or "denied"
end})
rift.command("later", {console=true, run=function(ctx)
    local args = {"user", "Bob", "permission", "set", "delayed.edit", true}
    rift.after(10, function()
        denied(args)
        rift.cluster.lease("later", 2000, function(lease)
            assert(lease.ok)
            denied(args)
            print("deferred denied", ctx.actor or ctx.name)
        end)
    end)
    return "scheduled"
end})
rift.command("gone", function(ctx)
    rift.http.request("wait", {path="stall"}, function(reply)
        assert(reply.status == 200)
        denied({"user", "Bob", "permission", "set", "left.session", true})
        print("session ended")
    end)
    return "waiting"
end)
rift.http("award", function(req)
    local ok = pcall(p.apply, {"user", "Bob", "permission", "set", "web.edit", true})
    return ok and "accepted" or "denied"
end)
rift.on("login", function()
    denied({"user","Bob","permission","set","login.edit",true})
end)
'''


def wait(path, message):
    until = time.monotonic() + 8
    while message not in (text := path.with_suffix(".log").read_text(errors="replace")):
        assert time.monotonic() < until, (message, text)
        time.sleep(0.02)


def extension(console):
    conn = HTTPConnection("127.0.0.1", console.port, timeout=5)
    try:
        conn.request("GET", "/api/plugins/award/", headers={"Authorization": f"Bearer {console.token}"})
        result = conn.getresponse()
        text = result.read()
        assert result.status == 200, text
        return text
    finally:
        conn.close()


def command(player, line, expected):
    player.command(line)
    response = player.message()
    assert expected.encode() in response, (line, response)


def test(binary, root):
    path = root / "rift.lua"
    limited = secrets.token_urlsafe(32)
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, RIFT_WEB_TOKEN=secrets.token_urlsafe(32), RIFT_LIMITED=limited))
        lobby = Backend("lobby", -1)
        stack.callback(lobby.close)
        http = stack.enter_context(service())
        options = f'''
            web = {{
                listen="127.0.0.1:0", token_env="RIFT_WEB_TOKEN",
                operators = {{ restricted = {{token_env="RIFT_LIMITED", permissions={{"execute","http"}}}} }},
            }},
            integrations = {{ wait = {{url="http://127.0.0.1:{http.server_port}", timeout_ms=5000}} }},
            permissions = {{
                file="permissions.json",
                groups = {{ configured = {{}} }},
                users = {{ ["{offline("Alice")}"] = {{permissions = {{
                    ["rift.perms.user.permission.set"]=true, ["kits.use"]=true, ["left.session"]=true
                }} }} }},
            }},
        '''
        config = source(HOOKS, options).replace("25566", str(lobby.port))
        check(binary, path, config)
        assert not (root / "permissions.json").exists()
        with proxy(binary, path) as admin:
            wait(path, "budget enforced")
            wait(path, "permissions ready")
            assert not (root / "export.json").exists()
            restricted = Console(admin.port, limited)
            assert restricted.request("plugins run alter admin.edit")["message"] == "denied"
            assert restricted.request("plugins run later")["message"] == "scheduled"
            wait(path, "deferred denied\trestricted")
            assert extension(restricted) == b"denied"
            assert extension(admin) == b"accepted"
            assert admin.request("plugins run alter admin.edit")["message"] == "accepted"
            alice = Player(admin.listener, "Alice", 774)
            try:
                bob = Player(admin.listener, "Bob", 774)
                try:
                    command(bob, "alter kits.use", "denied")
                    command(alice, "alter forbidden.power", "denied")
                    command(alice, "alter kits.use", "accepted")
                    command(bob, "later", "scheduled")
                    wait(path, "deferred denied\tBob")
                    command(alice, "gone", "waiting")
                finally:
                    bob.close()
            finally:
                alice.close()
            # Even a new player with the same name must not authorize old work.
            replacement = Player(admin.listener, "Alice", 774)
            try:
                http.gate.set()
                wait(path, "session ended")
            finally:
                replacement.close()
            state = admin.request()
            actors = {row["actor"] for row in state["changes"]}
            assert "lua:job:setup" in actors and "lua:operator:web" in actors, actors
            assert f'lua:player:Alice:{offline("Alice")}' in actors, actors
            assert not any("restricted" in actor for actor in actors), actors
            for key in ("forbidden.power", "delayed.edit", "left.session", "login.edit"):
                assert admin.run(f"check Bob {key}").endswith(" = undefined"), key
        with proxy(binary, path) as admin:
            wait(path, "permissions ready")
            for key in ("kits.use", "web.edit", "admin.edit"):
                assert admin.run(f"check Bob {key}").endswith(" = true"), key
            assert "lua:job:setup" in admin.run("log")
    print("ok: typed permission edits and reads, persistence, player and operator grants, deferred authority and audit")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    binary = parser.parse_args().binary.resolve()
    with TemporaryDirectory() as d:
        test(binary, Path(d))


if __name__ == "__main__":
    main()
