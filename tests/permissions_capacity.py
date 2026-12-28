#!/usr/bin/env python3
"""Exercise permission capacities and lossless LuckPerms interchange on a live proxy."""
import argparse
from contextlib import closing
import gzip
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import quote
from uuid import UUID

from permissions_history import api, config, proxy

USER = "00112233445566778899aabbccddeeff"
LIMITS = dict(groups=65536, tracks=4096, group_nodes=65536, user_nodes=65536,
              parents=65536, contexts=256, compiled_entries=65536)


def check_limit(binary, path, limits, valid):
    config(path, "memory", rules={"limits": limits})
    result = subprocess.run([binary, "check", path], cwd=path.parent, capture_output=True,
                            timeout=20, env={**os.environ, "RIFT_WEB_TOKEN": "a" * 64})
    assert (result.returncode == 0) == valid, (limits, result.stderr)


def resource(client, method, path, body=None, status=200):
    with closing(HTTPConnection("127.0.0.1", client.port, timeout=20)) as connection:
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + client.token}
        connection.request(method, "/api/perms/" + path, data, headers)
        response = connection.getresponse()
        raw = response.read()
        assert response.status == status, (method, path, response.status, raw[:400])
        return json.loads(raw)


def apply(client, node, status=200):
    return api(client, "apply", {"change": {"op": "set_node", "subject": {"user": USER}, "node": node}}, status)


def trace(client, node, contexts, status=200):
    return api(client, "trace", {"user": USER, "node": node, "contexts": contexts}, status)


def directory(binary, path):
    check_limit(binary, path, LIMITS, True)
    for name, value in LIMITS.items():
        check_limit(binary, path, {name: value + 1}, False)
    config(path, "memory")
    # Keep the Lua source short while actually creating every group, link and track.
    path.write_text("local c = " + path.read_text().removeprefix("return ") + """
local groups, parents, tracks = {}, {}, {}
for i=1,65535 do
    local name = "g" .. i
    groups[name], parents[i] = {}, name
end
for i=1,4096 do tracks["t" .. i] = {"default", "g" .. i} end
c.permissions = {groups=groups,tracks=tracks,users={["%s"]={inherits=parents}}}
return c
""" % USER)
    with proxy(binary, path) as client:
        value = api(client, f"users/{USER}/compiled")
        entries = value["subject"]["entries"]
        assert len(entries) == len(value["groups"]) == 65536
        assert entries[-1]["key"] == "default" and entries[-1]["rank"] == 65536
        assert {e["key"] for e in entries} == {"default", *(f"g{i}" for i in range(1, 65536))}
        assert trace(client, "group.g65535", {})["result"] is True
        groups = api(client, "groups")["groups"]
        assert len(groups) == 65536
        assert len(next(g for g in groups if g["name"] == "default")["tracks"]) == 4096
        assert next(g for g in groups if g["name"] == "g4096")["tracks"] == ["t4096"]
        assert len(api(client, "tracks")["tracks"]) == 4096
        before = api(client, "revision")["revision"]
        api(client, "groups", {"name": "overflow"}, status=409)
        resource(client, "PUT", "tracks/overflow", {"groups": ["default", "g1"]}, 409)
        assert before == api(client, "revision")["revision"]
        assert trace(client, "group.g65535", {})["result"] is True


def lua_values(binary, path):
    value = "é" * 512
    config(path, "memory", rules={"users": {USER: {
        "meta": {"motto": value},
        "permissions": {"dock.enter": {
            "value": True, "contexts": {"game:zone": "North Shore", "region": "x" * 256, "tag": "y" * 256},
        }},
    }}})
    with proxy(binary, path) as client:
        assert api(client, f"users/{USER}/compiled")["meta"]["meta"]["motto"] == value
        assert trace(client, "dock.enter", {"game:zone": "north shore", "region": "x" * 256, "tag": "y" * 256})["result"]
        path.write_text(path.read_text().replace(value, value + "x"))
        client.request("reload", success=False)
        assert api(client, f"users/{USER}/compiled")["meta"]["meta"]["motto"] == value


def direct(binary, path):
    config(path, "file")
    imported = {"users": {USER: {"nodes": [{"key": f"slot.{i}"} for i in range(65535)]}}}
    with proxy(binary, path) as client:
        assert api(client, "import", imported)["nodes"] == 65535
        entries = api(client, f"users/{USER}/compiled")["subject"]["entries"]
        assert len(entries) == 65536 and entries[-2]["key"] == "slot.65534"
        assert entries[-1]["key"] == "default"
        assert trace(client, "slot.65534", {})["result"] is True
    with proxy(binary, path) as client:
        assert trace(client, "slot.65534", {})["result"] is True
        # The synthetic default group also counts toward the compilation limit.
        final = {"kind": "permission", "key": "slot.65535", "value": True}
        revision = apply(client, final)["revision"]
        trace(client, "slot.65534", {}, 409)
        apply(client, {**final, "key": "slot.65536"}, 409)
        assert api(client, "revision")["revision"] == revision
        resource(client, "DELETE", f"users/{USER}/nodes/permission%3Aslot.65535")
        assert trace(client, "slot.65534", {})["result"] is True


def aggregate(binary, path):
    config(path, "memory")
    path.write_text("local c = " + path.read_text().removeprefix("return ") + """
local grant = {}
for i=1,65536 do grant["slot." .. i] = true end
c.permissions = {groups={full={permissions=grant}},users={["%s"]={permissions=grant}}}
return c
""" % USER)
    with proxy(binary, path) as client:
        # Both subjects reach their own limit. The second subject's entire
        # chain is beyond the range of a 16-bit node index.
        holders = api(client, "search?node=slot.65536")["holders"]
        assert [h["subject"] for h in holders] == [{"group": "full"}, {"user": USER}]
        assert "131072 nodes" in client.run("doctor")
        before = api(client, "revision")["revision"]
        extra = {"kind": "permission", "key": "extra", "value": True}
        api(client, "apply", {"change": {"op": "set_node", "subject": {"group": "default"}, "node": extra}}, 409)
        assert api(client, "revision")["revision"] == before


def inheritance(binary, path):
    # Each edge fits its direct-node quota. Their overlapping requirements
    # are deduplicated and all 511 distinct pairs must survive compilation.
    tags = [f"value {i:03d}" for i in range(511)]
    parent = {"value": True, "contexts": {"game:tag": tags[:256]}}
    child = {"value": True, "contexts": {"game:tag": tags[255:]}}
    config(path, "memory", rules={
        "groups": {"club": {"permissions": {"club.enter": child}}},
        "users": {USER: {"inherits": {"club": parent}}},
    })
    with proxy(binary, path) as client:
        active = {"game:tag": tags}
        result = trace(client, "club.enter", active)
        assert result["result"] is True and result["winner"]["contexts"] == active
        assert trace(client, "club.enter", parent["contexts"])["result"] is None
        assert trace(client, "club.enter", child["contexts"])["result"] is None


def repeated_context(binary, path):
    pairs = {f"x:{i}": "v" * 256 for i in range(256)}
    config(path, "memory", rules={
        "groups": {"club": {"permissions": {f"club.p{i}": True for i in range(4096)}}},
        "users": {USER: {"inherits": {"club": {"value": True, "contexts": pairs}}}},
    })
    with proxy(binary, path) as client:
        # A compact parent reference would expand to over 256 MiB in
        # the full report. Single-rule lookups still work.
        api(client, f"users/{USER}/compiled", status=409)
        assert trace(client, "club.p4095", pairs)["result"] is True
        assert trace(client, "club.p4095", {})["result"] is None


def contexts(binary, path, kind):
    config(path, kind)
    # Every pair reaches both UTF-8 byte limits. The resource must remain
    # addressable even when a readable ID would be too long for a URL.
    pairs = {f"x:{i:03d}" + "k" * 59: "v" * 256 for i in range(256)}
    large = {"kind": "permission", "key": "full.set", "value": True, "contexts": pairs}
    long_text = r"m.\!" * 256
    assert len(long_text.encode()) == 1024
    meta = {"kind": "meta", "key": "motto", "value": long_text, "contexts": {"game:zone": "North Shore"}}
    with proxy(binary, path) as client:
        apply(client, meta)
        result = resource(client, "PUT", f"users/{USER}/nodes", large)
        assert len(result["id"]) < 1024
        slot = f"users/{USER}/nodes/" + quote(result["id"], safe="")
        assert api(client, slot)["node"]["contexts"] == pairs
        assert trace(client, "full.set", pairs)["result"] is True
        assert trace(client, "full.set", dict(list(pairs.items())[1:]))["result"] is None
        apply(client, {**large, "contexts": {**pairs, "one": "too many"}}, 400)
        for key, value in [("k" * 65, "ok"), ("k", "x" * 257), ("k", "a;b"),
                           ("k", "a=b"), ("k", "a\x85b"), ("bad key", "ok")]:
            apply(client, {**large, "contexts": {key: value}}, 400)
        apply(client, {**meta, "value": long_text + "x"}, 400)
        assert api(client, "revision")["revision"] == result["revision"]
    with proxy(binary, path) as client:
        assert api(client, slot)["node"]["contexts"] == pairs
        assert trace(client, "full.set", pairs)["result"] is True
        profile = api(client, f"users/{USER}/compiled?game%3Azone=north+shore")
        assert profile["meta"]["meta"]["motto"] == long_text
        events = api(client, "audit?since=0")["events"]
        assert events[-1]["ops"][0]["after"]["contexts"] == pairs
        assert events[-2]["ops"][0]["after"]["value"] == long_text
        resource(client, "DELETE", slot)
        assert trace(client, "full.set", pairs)["result"] is None


def interchange(binary, path):
    config(path, "memory")
    ctx = {"game:zone": ["north shore", "west pier"], "tag": ["blue", "red"]}
    text = r"m.\!" * 256
    with proxy(binary, path) as client:
        apply(client, {"kind": "permission", "key": "zone.enter", "value": True, "contexts": ctx})
        apply(client, {"kind": "meta", "key": "team.name", "value": text, "contexts": ctx})
        exported = api(client, "export")
        assert "broaden access" in exported["riftWarning"]
        nodes = exported["users"][str(UUID(USER))]["nodes"]
        assert len(nodes) == 2
        assert all(n["context"] == ctx and n["riftContextMode"] == "all" for n in nodes)
        api(client, "export?strict=true", status=409)
        assert "cannot represent" in client.run("export strict.json --strict", success=False)
        assert not path.with_name("strict.json").exists()
        assert "broaden access" in client.run("export extended.json")
        assert json.loads(path.with_name("extended.json").read_text()) == exported
    with proxy(binary, path) as client:
        assert api(client, "import", exported)["nodes"] == 2
        assert api(client, "export") == exported
        assert trace(client, "zone.enter", ctx)["result"] is True
        partial = {**ctx, "game:zone": "north shore"}
        assert trace(client, "zone.enter", partial)["result"] is None
        nodes[0]["riftContextMode"] = "invalid"
        api(client, "import?replace=true", exported, status=400)
        assert trace(client, "zone.enter", partial)["result"] is None
        # Ordinary LuckPerms arrays still express alternatives.
        for n in nodes:
            del n["riftContextMode"]
        assert api(client, "import?replace=true", exported)["nodes"] == 8
        assert trace(client, "zone.enter", partial)["result"] is True
        assert "riftWarning" not in api(client, "export?strict=true")


def wide_export(binary, path):
    config(path, "memory")
    values = [f"sector {n:03d} " + "x" * 245 for n in range(256)]
    required = {"rift:sector": values}
    with proxy(binary, path) as client:
        apply(client, {"kind": "permission", "key": "enter.full", "value": True, "contexts": required})
        api(client, "export?strict=true&gzip=true", status=409)
        assert "broaden access" in client.run("export sectors.json.gz")
        document = json.loads(gzip.decompress(path.with_name("sectors.json.gz").read_bytes()))
        node, = document["users"][str(UUID(USER))]["nodes"]
        assert node["riftContextMode"] == "all" and node["context"] == required
    with proxy(binary, path) as client:
        client.run("import sectors.json.gz")
        assert api(client, "export") == document
        assert trace(client, "enter.full", required)["result"] is True
        assert trace(client, "enter.full", {"rift:sector": values[:-1]})["result"] is None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    binary = parser.parse_args().binary.resolve()
    for test, args in [(directory, ()), (lua_values, ()), (direct, ()), (aggregate, ()), (inheritance, ()), (repeated_context, ()),
                       (contexts, ("file",)), (contexts, ("sqlite",)), (interchange, ()), (wide_export, ())]:
        with TemporaryDirectory() as root:
            test(binary, Path(root) / "rift.lua", *args)
            print("Passed permission capacity test", test.__name__, *args)


if __name__ == "__main__":
    main()
