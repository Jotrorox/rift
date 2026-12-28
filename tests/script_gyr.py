#!/usr/bin/env python3
"""Exercise the Lua host and live reload through a compiled Rift binary."""

import argparse
from contextlib import closing, contextmanager, ExitStack
from pathlib import Path
import re
import subprocess
import tempfile
import time

from proxy import Backend, Player


def check(binary, path, source, error=None):
    path.write_text(source)
    result = subprocess.run([binary, "check", path], capture_output=True, timeout=8)
    text = (result.stdout + result.stderr).decode(errors="replace")
    if error is None:
        assert result.returncode == 0 and "configuration valid" in text, text
    else:
        assert result.returncode == 1 and error in text, (source, text, result.returncode)
    return text


def modules(root):
    folder = root / "plugins" / "visits"
    (folder / "lua" / "visits").mkdir(parents=True)
    (root / "lua").mkdir()
    (root / "lua" / "settings.lua").write_text("""
        assert(... == "settings")
        local config = require("rift.config")
        config.listeners.public = "127.0.0.1:0"
        config.authentication = {allow_offline_hooks=true}
        config.translation = {detect=false}
        config.server_list = false
        return { count = 0 }
    """)
    (folder / "lua" / "visits" / "init.lua").write_text("""
        return function(name, count)
            return "Welcome " .. name .. " #" .. tostring(count)
        end
    """)
    (folder / "init.lua").write_text("""
        assert(... == "visits")
        local render = require("visits")
        local players = require("rift.players")
        local settings = require("settings")
        local permissions = require("rift.permissions")
        rift.command("visits", { permission = "visits.see", suggest = "players", run = function(p)
            assert(p.has_permission("visits.see"))
            assert(players.get(p.name).server == p.server)
            assert(players.get("Other").visible_to == "visits.see")
            assert(players.visible(p.uuid, "Other") and players.visible("Other", "Other"))
            assert(not players.visible(nil, "Other") and not players.visible("Gone", "Other"))
            assert(players.count(p.server) > 0 and #players.names() > 0)
            assert(players.list()[1].uuid ~= nil)
            assert(permissions.has(p.name, "visits.see", p.server))
            assert(permissions.in_group(p.name, "vip"))
            settings.count = settings.count + 1
            return { message = render(p.name, settings.count) .. " " .. p.args }
        end })
        rift.on("login", function(p)
            if p.name == "Blocked" then return {deny = "restricted"} end
        end)
        return { installed = true }
    """)


def source(lobby=25566, games=25567, revision=1):
    return """
        local rift = require("rift")
        assert(not load and not loadfile and not dofile and not debug and not os and not io)
        assert(require("settings") == require("settings"))
        local plugin = rift.plugin("visits")
        assert(plugin.installed and plugin == rift.plugin("visits"))
        rift.setup({backends = {
            lobby = {address = "127.0.0.1:%d"},
            games = "127.0.0.1:%d"
        }})
        rift.config.routes.public = {
            ["*"] = "lobby", ["*.example.test"] = "games",
            ["*.mine.example.test"] = "lobby", ["play.mine.example.test"] = "games"
        }
        local n = 0
        local timer = rift.every(10, function(id)
            n = n + 1
            if n == 2 then
                assert(rift.cancel(id))
                rift.after(5, function() print("timer executed", n) end)
            end
        end)
        assert(not rift.cancel(-1))
        rift.command("rev", function(p) return "revision %d: " .. p.server end)
        rift.command("go", { suggest = "servers", run = function(p) return {server=p.args} end })
        rift.command("level", { suggest = {"one", "two"}, run = function(p) return p.args end })
        rift.command("raise", function() error("intentional exception") end)
        rift.command("catch", function()
            local ok = pcall(rift.players.message, "Operator", { test = function() end })
            assert(not ok)
            return "caught"
        end)
        rift.on("transfer", function(p)
            if p.name == "Other" then return {deny="stay here"} end
        end)
        return {
            permissions = {
                users = { Operator = { inherits = {"vip"} }, Other = { meta = { ["rift.visible-to"] = "visits.see" } } },
                groups = { vip = { permissions = { ["visits.see"] = true } } }
            },
            on_login = function(p)
                assert(p.connection_id > 0 and p.default_server ~= nil)
                if p.name == "Fault" then error("intentional login error") end
                if p.name == "Guest" then return "guest denied" end
            end,
            on_leave = function(p) print("left", p.name) end
        }
    """ % (lobby, games, revision)


def validation(binary):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "rift.lua"
        modules(root)
        base = source()
        result = check(binary, path, base)
        assert "timer executed" not in result
        # Check the missing-route diagnostic without the visits plugin's login hook.
        check(binary, path, """
            return {
                listeners = {public = "127.0.0.1:0", other = "127.0.0.1:0"},
                backends = {lobby = "127.0.0.1:25566"},
                routes = {public = "lobby"},
            }
        """, "no route or routing hook for listener")
        for line, error in (
            ("rift.config.same = true", "unknown setting"),
            ("rift.config.routes.invalid = 'lobby'", "unknown listener"),
            ("rift.config.routes.public['host'] = 'absent'", "unknown backend"),
            ("rift.config.routes.public['*.EXAMPLE.TEST.'] = 'lobby'", "duplicate route hostname"),
            ("rift.config.routes.public['*.'] = 'lobby'", "invalid route hostname"),
            ("rift.config.routes.public['test:bad'] = 'lobby'", "invalid route hostname"),
            ("rift.config.routes.public['[::x]'] = 'lobby'", "invalid route hostname"),
            ("rift.config.listeners.public = '127.0.0.1:25566'", "route back"),
            ("rift.config.backends.lobby = '127.0.0.1:0'", "port zero"),
            ("rift.config.backends.lobby = '127.0.0.1:99999'", "HOST:PORT"),
            ("rift.config.on_chat = 'wrong'", "expected a function"),
            ("rift.config.on_status = 'wrong'", "expected a function"),
            ("rift.command('SERVER', function() end)", "reserved"),
            ("rift.command('HuB', function() end)", "reserved"),
            ("rift.command('x', {suggest = 'bad', run=function()end})", "suggest must"),
            ("rift.command('x', {suggest = {'a\\nb'}, run=function()end})", "without control characters"),
            ("rift.command('x', {suggest = {string.rep('x', 257)}, run=function()end})", "1 to 256"),
            ("rift.command('x', {suggest = {[2]='b'}, run=function()end})", "indices must be consecutive"),
            ("rift.command('x', {suggest = {[1025]='x'}, run=function()end})", "at most 1024"),
            ("rift.command('x', {unexpected = true, run=function()end})", "unknown command setting"),
            ("rift.command('rev', function() end)", "duplicate command"),
            ("rift.command('a', {console=1, run=function()end})", "console must be a boolean"),
            ("rift.http('reports', 'invalid')", "handler must be a function"),
            ("rift.http('admin/reports', function() end)", "invalid HTTP extension name"),
            ("rift.http('same', function() end) rift.http('same', function() end)", "duplicate HTTP extension"),
            ("rift.on('bogus', function() end)", "unknown event"),
            ("rift.every(0, function() end)", "timer out of range"),
            ("rift.broadcast('must not send')", "running hook"),
            ("rift.plugin('../test')", "invalid module or plugin name"),
            ("require('a..b')", "invalid module or plugin name"),
            ("require('missing')", "cannot load module"),
        ):
            check(binary, path, base.replace("local n = 0", line + "\nlocal n = 0"), error)
        (root / "lua" / "bad.lua").write_bytes(b"return '\xff'")
        check(binary, path, 'require("bad")', "modules must be UTF-8")
        (root / "lua" / "a.lua").write_text('return require("b")')
        (root / "lua" / "b.lua").write_text('return require("a")')
        check(binary, path, 'require("a")', "circular")
        check(binary, path, "while true do end", "limit")
        check(binary, path, "--" + " " * 262144, "256 KiB")
    print("ok: strict configuration, modules, folder plugins, sandbox, callback registration")


@contextmanager
def running(binary, path):
    with open(path.parent / "log", "w+") as output:
        proc = subprocess.Popen([binary, "--config", path, "--watch"], stdout=output, stderr=output)

        def wait(pattern):
            until = time.monotonic() + 10
            while True:
                text = Path(output.name).read_text(errors="replace")
                assert proc.poll() is None, (proc.returncode, text)
                found = re.search(pattern, text)
                if found:
                    return found
                assert time.monotonic() < until, (pattern, text)
                time.sleep(0.02)

        wait.pid = proc.pid
        wait.exit = proc.wait
        try:
            yield int(wait(r"listening on 127\.0\.0\.1:(\d+)")[1]), wait
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def live(binary):
    with ExitStack() as cleanup:
        root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        path = root / "rift.lua"
        modules(root)
        lobby, games = Backend("lobby"), Backend("games")
        for backend in (lobby, games):
            cleanup.callback(backend.close)
        # Either hook can supply the only route for a listener.
        for hook in ("on_login", "on_initial_server"):
            path.write_text("""
                return {
                    listeners = {public = "127.0.0.1:0"},
                    backends = {lobby = "127.0.0.1:%d"},
                    routes = {},
                    authentication = {allow_offline_hooks = true},
                    translation = {detect = false},
                    %s = function(p)
                        assert(p.default_server == nil)
                        return {server = "lobby"}
                    end,
                }
            """ % (lobby.port, hook))
            with running(binary, path) as (port, _), closing(Player(port, "Dynamic", 774)) as player:
                assert not player.kicked and player.where() == "lobby", (hook, player.kicked)
        original = source(lobby.port, games.port)
        path.write_text(original)
        port, wait = cleanup.enter_context(running(binary, path))

        def join(name, host="localhost"):
            player = Player(port, name, 774, host)
            cleanup.callback(player.close)
            return player

        def command(player, line, text):
            player.command(line)
            reply = player.message()
            assert text.encode() in reply, (line, reply)

        wait("timer executed\\s+2")
        assert b"restricted" in join("Blocked").kicked
        assert b"guest denied" in join("Guest").kicked
        assert join("Fault").kicked
        player = join("Operator", "Mixed.MINE.EXAMPLE.TEST.")
        other = join("Other", "PLAY.MINE.example.test")
        assert player.where() == "lobby" and other.where() == "games"
        command(player, "rev", "revision 1: lobby")
        command(player, "level two", "two")
        command(player, "visits today", "Welcome Operator #1 today")
        command(other, "visits", "permission")
        command(other, "go lobby", "stay here")
        assert other.where() == "games"
        command(player, "catch", "caught")
        player.command("raise")
        assert player.message()
        wait("intentional exception")
        command(player, "rev", "revision 1: lobby")
        player.command("go games")
        player.moved()
        assert player.where() == "games"

        # A late validation error must restore routes, command handlers,
        # timer state and the previous interpreter's private closure data.
        path.write_text(original.replace('["*"] = "lobby"', '["*"] = "missing"'))
        wait("unknown backend.*missing")
        command(player, "visits tomorrow", "Welcome Operator #2 tomorrow")
        assert join("Third").where() == "lobby"
        path.write_text("require('settings')\nrift.config.listeners.public = '127.0.0.1:1'")
        wait("listener needs a restart")
        command(player, "rev", "revision 1: games")
        for rev in range(2, 5):
            updated = source(lobby.port, games.port, rev).replace('["*"] = "lobby"', '["*"] = "games"')
            path.write_text(updated)
            wait(f"reloaded configuration, revision {rev}")
            command(player, "rev", f"revision {rev}: games")
            command(player, "visits today", "Welcome Operator #1 today")
        assert join("Fourth").where() == "games"
        assert not lobby.errors and not games.errors
    print("ok: player APIs, command permissions, decisions, timers, valid and failed reloads")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--check-only", action="store_true")
    args = parser.parse_args()
    binary = args.binary.resolve()
    validation(binary)
    if not args.check_only:
        live(binary)
    print("PASS")
