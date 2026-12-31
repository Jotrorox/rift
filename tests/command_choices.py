"""Exercise fixed and dynamic completions through both Lua runtimes."""

from contextlib import closing
import io
from pathlib import Path
import tempfile

from minecraft import read_varint, string, varint
from network_gyr import settings_id
from network_wire import Backend, NetworkClient, read_string
from operations import config
from presentation_gyr import component, plain
from script_gyr import running


COMMANDS = r"""
local rift = require("rift")
local function run() return true end

-- The encoded list is larger than a single plugin control frame.
local fixed = {}
for i=1,1024 do fixed[1025-i] = "word-" .. i .. "-" .. string.rep("x", 72) end
fixed[1023] = "A Duplicate"
fixed[1024] = "A Duplicate"
fixed[1020], fixed[1021], fixed[1022] = "z first", "Z FIRST", "z first"
rift.command("fixed", {run=run, suggest=fixed})
rift.command("choice", {run=run, suggest=function(ctx)
    local prefix = ctx.word
    ctx.word = "ignored"
    if prefix == "bad" then return {"bad", "bad\ncontrol"} end
    if prefix == "gap" then return {[2]="gap"} end
    if prefix == "wide" then return {"wide"..string.rep("x",253)} end
    if prefix == "over" then return {[1025]="overflow"} end
    if prefix == "nov" then return {"nov", "skip"..string.char(255)} end
    if prefix == "c1" then return {"c1", "skip"..string.char(194,130)} end
    if prefix == "plain" then return {{text=prefix,tooltip=string.rep("x",257)}} end
    if prefix == "flag" then return {{text=prefix,tooltip=false}} end
    if prefix == "else" then return {{text=prefix,unknown="invalid"}} end
    if prefix == "limit" or prefix == "large" then
        -- The JSON object adds eleven bytes around the text.
        local n = prefix == "limit" and 32757 or 32758
        return {{text=prefix,tooltip={text=string.rep("x",n)}}}
    end
    local output = {}
    if prefix == "all" then
        for i=1,150 do
            output[i] = {text="all-"..i,tooltip=string.rep("t",256)}
        end
        return output
    end
    if prefix == "many" or prefix == "huge" then
        local title = string.rep("r", prefix == "many" and 1024 or 30000)
        for i=1,100 do
            output[i] = {text=prefix.."-"..i,tooltip={text=title,color="green"}}
        end
        return output
    end
    for i=1,1020 do output[i] = "skip-"..i end
    output[1021] = {text="Blue Moon",tooltip={text="After 1020",color="gold"}}
    output[1022] = "Blue Moon"
    output[1023] = {text="BLUE Moon",tooltip="mini:<red>Literal"}
    output[1024] = "Blue"..string.rep("x",252)
    return output
end})
"""


def choices(client, text):
    client.send(settings_id(client.protocol) + 1, varint(86) + string(text))
    packet_id, payload = client.receive()
    assert packet_id == 15
    body = io.BytesIO(payload)
    prefix, _, current = text.rpartition(" ")
    assert read_varint(body) == 86
    assert read_varint(body) == len((prefix + " ").encode("utf-16-le")) // 2
    assert read_varint(body) == len(current.encode("utf-16-le")) // 2
    pairs = []
    for _ in range(read_varint(body)):
        word = read_string(body)
        has_tip = body.read(1)
        assert has_tip in (b"\x00", b"\x01")
        pairs.append((word, component(body, client.protocol) if has_tip == b"\x01" else None))
    assert not body.read()
    return pairs


def check_choices(binary, plugin=False):
    with tempfile.TemporaryDirectory() as directory, closing(Backend("lobby", 11)) as lobby:
        path = Path(directory) / "rift.lua"
        ports = {"lobby": lobby.port}
        if plugin:
            worker = path.parent / "plugins" / "choices" / "init.lua"
            worker.parent.mkdir(parents=True)
            worker.write_text(COMMANDS)
            path.write_text(config(ports, 'components={choices={path="plugins/choices/init.lua", trusted=true}}'))
        else:
            path.write_text(COMMANDS + config(ports))
        with running(binary, path) as (port, wait), NetworkClient(port) as client:
            client.joined("lobby")
            page = choices(client, "/fixed ")
            expected = ["A Duplicate"] + sorted("word-%d-" % i + "x" * 72 for i in range(6, 1025))
            assert page == [(word, None) for word in expected[:100]], page[:4]
            assert choices(client, "/fixed WoRd-1024-") == [("word-1024-" + "x" * 72, None)]
            assert choices(client, "/fixed WoRd-6-") == [("word-6-" + "x" * 72, None)]
            assert choices(client, "/fixed z") == [("z first", None), ("Z FIRST", None)]
            matches = choices(client, "/choice \U0001f950 bl")
            assert [w for w, _ in matches] == ["Blue Moon", "BLUE Moon", "Blue" + "x" * 252], matches
            assert plain(matches[0][1]) == "After 1020" and matches[0][1]["color"] == "gold"
            assert plain(matches[1][1]) == "mini:<red>Literal" and matches[2][1] is None
            matches = choices(client, "/choice all")
            assert len(matches) == 100
            for i, (word, tip) in enumerate(matches, start=1):
                assert word == f"all-{i}" and plain(tip) == "t" * 256
            matches = choices(client, "/choice many")
            assert len(matches) == 100
            for i, (word, tip) in enumerate(matches, start=1):
                assert word == f"many-{i}" and plain(tip) == "r" * 1024 and tip["color"] == "green"
            if not plugin:
                # Three MiB fits when compressed. A client with a higher
                # threshold still gets all 100 words in a valid packet.
                rich = choices(client, "/choice huge")
                assert len(rich) == 100 and all(plain(tip) == "r" * 30000 for _, tip in rich)
                lobby.threshold = 8_000_000
                with NetworkClient(port, "Uncompressed") as raw:
                    raw.joined("lobby")
                    assert choices(raw, "/choice huge") == [(word, None) for word, _ in rich]
                    raw.probe("lobby")
            matches = choices(client, "/choice limit")
            assert len(matches) == 1 and plain(matches[0][1]) == "x" * 32757
            for bad in ("bad", "gap", "over", "wide", "nov", "c1", "flag", "plain", "else", "large"):
                assert choices(client, "/choice " + bad) == []
            assert choices(client, "/fixed a") == [("A Duplicate", None)]

            # A rejected load must keep every published fixed list alive.
            # Worker registrations are reused across a later valid reload.
            updated = path.read_text().replace("A Duplicate", "A Changed") + "\n-- reload"
            path.write_text(updated.replace('public = "lobby"', 'public = "missing"'))
            wait("unknown backend.*missing")
            assert choices(client, "/fixed a") == [("A Duplicate", None)]
            path.write_text(updated)
            wait("reloaded configuration, revision 2")
            expected = "A Duplicate" if plugin else "A Changed"
            assert choices(client, "/fixed a") == [(expected, None)]
            client.probe("lobby")
    print("ok: 1024 candidates, 100 matches, UTF-16 ranges, fixed lists and rich tooltips",
          "in LuaJIT" if plugin else "in configuration Lua")
