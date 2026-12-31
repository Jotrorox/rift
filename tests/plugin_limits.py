#!/usr/bin/env python3
"""Exercise per-primary resource limits and full-sized settings over live pipes."""
import argparse
import os
from pathlib import Path
import secrets
import shutil
import tempfile

from plugins_persistent import (
    FIXTURE, check, config, console, eventually, extension, inventory, operator, ready_operator, running,
)


PRIMARY = r"""
local name, settings = ...
assert(type(settings) == "string" and #settings == 65534)
local other = name == "first" and "second" or "first"
local timed = "pending"
local function later(m)
    if m.reply then
        rift.after(520, function()
            assert(rift.publish(m.reply, name .. m.payload) == 1)
            if m.payload == "timer" then timed = "sent" end
        end)
    end
end
local seen = 0
assert(not pcall(rift.subscribe, string.rep("x", 1025), later))
local first = rift.subscribe("limits.shared", "workers", function() seen = seen + 1 end)
local s, t
for i = 2, 256 do
    s = rift.subscribe(i == 2 and string.rep("x", 1024) or name .. "." .. i, later)
end
local ok, failure = pcall(rift.subscribe, name .. ".over", later)
assert(not ok and failure:find("256"), tostring(failure))
assert(rift.unsubscribe(s) and not rift.unsubscribe(s))
assert(rift.subscribe(name .. ".256", later) ~= s)
assert(not rift.unsubscribe(s))
for i = 1, 1024 do
    t = rift.after(300000, function() error("unexpected timer") end)
end
ok, failure = pcall(rift.after, 1000)
assert(not ok and failure:find("1024"), tostring(failure))
assert(rift.cancel(t) and not rift.cancel(t))
local done = "pending"
if name == "first" then
    rift.on("http", function()
        rift.after(400, function() timed = rift.request("second.256", "timer", 60000) end)
        return "scheduled"
    end)
end
rift.on("reload", function(value)
    assert(#value == 65534)
    if value:sub(-1) == "z" then return "refused" end
    settings = value
end)
rift.command(name, {console = true, run = function(ctx)
    if ctx.args == "request" then
        assert(not pcall(rift.request, other .. ".256", "", 0))
        assert(not pcall(rift.request, other .. ".256", "", 60001))
        return rift.request(other .. ".256", "!", 60000)
    elseif ctx.args == "publish" then
        assert(rift.publish("limits.shared", "one") == 1)
        assert(rift.publish("limits.shared", "two") == 1)
        return "published"
    elseif ctx.args == "seen" then return tostring(seen)
    elseif ctx.args == "timed" then return timed
    elseif ctx.args == "reuse" then
        assert(rift.unsubscribe(first))
        local new = rift.subscribe(name .. ".new", later)
        assert(not rift.unsubscribe(first))
        assert(not pcall(rift.subscribe, name .. ".over", later))
        assert(rift.unsubscribe(new))
        return "ok"
    elseif ctx.args == "job" then
        done = "pending"
        rift.background.run("?", function(value, reason) done = value or reason end)
        return "queued"
    elseif ctx.args == "result" then return done end
    return tostring(#settings) .. settings:sub(-1)
end})
"""


WORKER = r"""
local name, settings = ...
assert(name == "second" and #settings == 65534 and (settings:sub(-1) == "s" or settings:sub(-1) == "n"))
local ok, failure = pcall(rift.request, "first.256", "init", 60000)
assert(not ok and failure:find("active"), tostring(failure))
rift.on("work", function(input)
    return rift.request("first.256", input, 60000) .. settings:sub(-1)
end)
"""


def quoted(char, size=65536):
    return f"""'"' .. string.rep("{char}", {size - 2}) .. '"'"""


def settings(char="a", secondary="s"):
    plugins = f"""
        first={{path="plugins/first/init.lua", trusted=true, memory_limit_mb=0, hot_reload=true,
                http=true, timeout_ms=62000, deadlines={{command=2500,http=250}}, config_json={quoted(char)}}},
        second={{path="plugins/second/init.lua", trusted=true, memory_limit_mb=32,
                background={{workers=2}}, hot_reload=true, deadlines={{command=2500,work=62000}},
                config_json={quoted(secondary)}}}
    """
    grants = '''allow={"timers.after","timers.cancel","bus.publish","bus.subscribe","bus.unsubscribe",
                     "bus.request","background.run"},'''
    return config(25566, plugins.replace("trusted=true,", "trusted=true," + grants))


def exercise(binary):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "rift.lua"
        for name in ("first", "second"):
            folder = root / "plugins" / name
            folder.mkdir(parents=True)
            (folder / "init.lua").write_text(PRIMARY)
        (folder / "worker.lua").write_text(WORKER)

        shutil.copy(FIXTURE.with_name("jobs.wasm"), root / "jobs.wasm")
        guest = 'wasm={path="jobs.wasm", background=true, memory_limit_mb=64, config_json=%s}'
        check(binary, path, config(25566, guest % quoted("x", 65537)), "64 KiB")
        for value in (0, 64, 4096):
            component = (guest % quoted("x")).replace("mb=64", f"mb={value}")
            assert f"memory_limit_mb={value}" in check(binary, path, config(25566, component))
        check(binary, path, config(25566, (guest % quoted("x")).replace("mb=64", "mb=4097")), "4096")
        # A dense JSON array needs more parser nodes than a single long string.
        check(binary, path, config(25566, guest % """'[' .. string.rep('0,', 32766) .. '0]'"""))
        check(binary, path, settings().replace("mb=32", "mb=65537"), "65536")
        check(binary, path, settings().replace("components =", "messaging={max_subject_bytes=512}, components ="),
              "invalid subject or group")
        path.write_text(settings())
        with running(binary, path) as (_, wait):
            admin = ready_operator(wait)
            assert inventory(admin)["second"]["workers_running"] == 2
            assert operator(admin, "/api/command", "plugins status second")["capabilities"]["memory_limit_mb"] == 32
            assert console(admin, "first") == "65534a" and console(admin, "second") == "65534s"
            assert console(admin, "first request") == "second!"
            assert console(admin, "second request") == "first!"
            # The timer runs after the originating HTTP deadline. The
            # completed HTTP request must not shorten the timer's budget.
            assert extension(admin, "first", "/timer") == "scheduled"
            eventually(lambda: console(admin, "second timed"), lambda timed: timed == "sent")
            assert console(admin, "first timed") == "secondtimer"
            assert console(admin, "first publish") == "published"
            for name in ("first", "second"):
                eventually(lambda: console(admin, name + " seen"), lambda seen: seen == "1")
            assert console(admin, "first reuse") == "ok"
            assert console(admin, "first publish") == "published"
            eventually(lambda: console(admin, "second seen"), lambda seen: seen == "3")
            assert console(admin, "second job") == "queued"
            eventually(lambda: console(admin, "second result"), lambda result: result == "first?s")
            path.write_text(settings("b", "n"))
            wait("reloaded configuration, revision 2")
            assert console(admin, "first") == "65534b"
            assert console(admin, "second") == "65534n"
            assert console(admin, "second job") == "queued"
            eventually(lambda: console(admin, "second result"), lambda result: result == "first?s")
            operator(admin, "/api/command", "plugins restart second")
            eventually(lambda: inventory(admin)["second"],
                       lambda state: state["running"] and state["restarts"] == 1 and state["workers_running"] == 2)
            assert console(admin, "second job") == "queued"
            eventually(lambda: console(admin, "second result"), lambda result: result == "first?n")
            path.write_text(settings("z", "n"))
            wait("refused")
            assert console(admin, "first") == "65534b"
            assert inventory(admin)["first"]["restarts"] == 0
            assert console(admin, "first request") == "second!"
    print("ok per-plugin subscription and timer limits, long requests, 64 KiB settings, workers and reloads")


def capacity(binary):
    """Fill all component slots and the separately configured broker filters."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "rift.lua"
        entries = []
        names = [f"p{i}" for i in range(1, 33)]
        for name in names:
            entries.append(f'''{name}={{path="plugins/{name}/init.lua", trusted=true,
                timeout_ms=10000, allow={{"timers.after","bus.subscribe","bus.publish"}}}}''')
            folder = root / "plugins" / name
            folder.mkdir(parents=True)
            (folder / "init.lua").write_text("""
                local name = ...
                local seen = "none"
                local function message(m) seen = m.payload end
                for i = 1, 256 do rift.subscribe(name .. "." .. i, message) end
                assert(not pcall(rift.subscribe, name .. ".extra", message))
                for i = 1, 1024 do rift.after(60000, function() end) end
                assert(not pcall(rift.after, 1000))
                rift.command(name, {console=true,run=function(ctx)
                    if ctx.args == "send" then
                        for i = 1, 32 do assert(rift.publish("p" .. i .. ".256", "hit") == 1) end
                        return "sent"
                    end
                    return seen
                end})
            """)
        source = config(25566, ",\n".join(entries)).replace(
            "components =", "messaging={subscriptions=configured}, components =")
        path.write_text("""
            local configured = {}
            for i = 1, 1024 do configured[i] = {subject="extra." .. i} end
        """ + source)
        with running(binary, path) as (_, wait):
            admin = ready_operator(wait)
            assert len(inventory(admin)) == len(names)
            assert console(admin, "p1 send") == "sent"
            for name in names:
                eventually(lambda: console(admin, name), lambda result: result == "hit")
    print("ok 32 plugins, 8,192 active subscriptions, 1,024 configured filters and 32,768 timers")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--capacity", action="store_true", help="run just the 32-plugin capacity test")
    args = parser.parse_args()
    os.environ["RIFT_ADMIN_TOKEN"] = secrets.token_hex(24)
    (capacity if args.capacity else exercise)(args.binary.resolve())
