"""Exercise the component permission imports against a live, audited store."""

import argparse
import asyncio
import json
import os
import secrets
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from permissions_gyr import Console, lua, proxy
from proxy import Backend
from script_gyr import check

UUID = "4fb287f30cff4fcba247b788d3486f1c"
EXPIRY = 4294967400
VALUE = 'a "quoted" \\ value'
READS = ["permissions.has", "permissions.meta", "permissions.groups", "permissions.list-groups"]
WRITES = ["permissions.set", "permissions.add-group", "permissions.remove-group", "permissions.set-meta"]


def source(allow=None, large=False):
    component = {"path": "permissions.wasm"}
    if allow is not None:
        component["allow"] = allow
    groups = {
        "member": {"permissions": {"probe.use": True}},
        "builder": {"inherits": ["member"], "weight": 20, "display_name": "Builder"},
    }
    if large:
        groups["member"]["permissions"].update({f"large.node.{i}": True for i in range(1000)})
        # A single large node can span two component frames.
        groups["member"]["permissions"]["large.context"] = {
            "value": True, "contexts": {f"rift:key{i}": "x" * 256 for i in range(256)}}
    return "return " + lua({
        "authentication": {"allow_offline_hooks": True},
        "listeners": {"main": "127.0.0.1:0"},
        "backends": {"test": "127.0.0.1:29666"},
        "routes": {"main": "test"},
        "web": {
            "listen": "127.0.0.1:0", "token_env": "RIFT_WEB_TOKEN",
            "operators": {"inspector": {"token_env": "RIFT_INSPECTOR", "permissions": ["perms", "execute"]}},
        },
        "components": {"ranker": component},
        "permissions": {
            "file": "permissions.json",
            "groups": groups,
            "users": {UUID: {"permissions": {"probe.locked": False}}},
        },
    })


def run(console, arg):
    return console.request("plugins run permprobe " + arg)["message"]


def nodes(console, key):
    return [n for n in console.request()["users"][UUID]["nodes"] if n.get("key", n.get("group")) == key]


def membership(console, *expected):
    groups = run(console, "groups").split(",")
    assert len(set(groups)) == len(groups) and set(groups) == {"default", *expected}, groups


def exercise(binary, guest, root):
    os.environ["RIFT_WEB_TOKEN"] = secrets.token_urlsafe(32)
    os.environ["RIFT_INSPECTOR"] = secrets.token_urlsafe(32)
    path = root / "rift.lua"
    shutil.copyfile(guest, root / "permissions.wasm")
    check(binary, path, source(), "linking failed")
    for grant in WRITES:
        check(binary, path, source(READS + [g for g in WRITES if g != grant]), "linking failed")
    check(binary, path, source(READS + WRITES))
    assert not (root / "permissions.json").exists()

    with proxy(binary, path) as admin:
        state = admin.request()
        assert not state["changes"] and not nodes(admin, "probe.init"), state
        inspector = Console(admin.port, os.environ["RIFT_INSPECTOR"])
        assert json.loads(run(inspector, "directory")) == state["groups"]
        assert run(inspector, "grant").startswith("error ")
        assert not nodes(admin, "probe.use")
        assert json.loads(run(admin, "directory")) == state["groups"]
        membership(admin)
        for arg in ("locked", "invalid", "badnode", "badctx", "expired", "unknown"):
            result = run(admin, arg)
            assert result.startswith("error ") and len(result) > 6, (arg, result)
        assert not admin.request()["changes"]
        assert run(admin, "grant") == "changed"
        assert run(admin, "has") == "yes"
        assert run(admin, "deny") == "changed"
        assert run(admin, "has") == "no"
        assert nodes(admin, "probe.use")[0]["value"] is False
        assert run(admin, "unset") == "changed"
        assert not nodes(admin, "probe.use")
        assert run(admin, "join") == "changed"
        assert run(admin, "join") == "unchanged"
        assert nodes(admin, "builder")[0]["expires_at"] == EXPIRY
        assert run(admin, "extend") == "changed"
        assert nodes(admin, "builder")[0]["expires_at"] == EXPIRY + 99
        membership(admin, "builder", "member")
        assert run(admin, "has") == "yes"
        assert run(admin, "empty") == "changed"
        assert nodes(admin, "badge")[0]["value"] == ""
        assert run(admin, "meta") == "changed"
        assert run(admin, "meta") == "unchanged"
        assert run(admin, "scoped") == "changed"
        scoped = next(n for n in nodes(admin, "badge") if "contexts" in n)
        assert scoped["contexts"] == {"server": "lobby", "region": ["eu", "west"]}, scoped
        assert scoped["expires_at"] == EXPIRY and scoped["value"] == VALUE, scoped
        assert run(admin, "read") == VALUE
        changes = admin.request()["changes"]
        assert len(changes) == 8 and {row["actor"] for row in changes} == {"component:ranker"}, changes
        assert all(row["command"].startswith("user " + UUID + " ") for row in changes), changes

    with proxy(binary, path) as admin:
        assert admin.request()["changes"] == changes
        membership(admin, "builder", "member")
        assert run(admin, "permanent") == "changed"
        assert "expires_at" not in nodes(admin, "builder")[0]
        assert run(admin, "read") == VALUE
        assert run(admin, "remove-scoped") == "changed"
        assert len(nodes(admin, "badge")) == 1
        assert run(admin, "clear") == "changed"
        assert run(admin, "clear") == "unchanged"
        assert run(admin, "read") == "absent"
        assert run(admin, "leave") == "changed"
        assert run(admin, "leave") == "unchanged"
        assert run(admin, "has") == "no"
        membership(admin)

    # A single group spans multiple protocol frames. Compare both byte
    # count and a position-weighted sum to the operator snapshot.
    path.write_text(source(READS + WRITES, large=True))
    with proxy(binary, path) as admin:
        image = json.dumps(admin.request()["groups"], separators=(",", ":")).encode()
        assert len(image) > 65535
        total = sum(i * b for i, b in enumerate(image, 1)) & 0xFFFFFFFF
        assert run(admin, "directory") == f"bytes {len(image)} sum {total}"
    # 2047 maximal names plus default require three membership pages.
    settings = source(READS + WRITES).removeprefix("return ")
    path.write_text("local config = " + settings + """
local groups, parents = {}, {}
for i = 1, 2047 do
    local name = string.rep('x', 60) .. string.format('%%04d', i)
    groups[name], parents[i] = {}, name
end
config.permissions = {groups=groups, users={["%s"]={inherits=parents}}}
return config
""" % UUID)
    expected = f"groups 2048 bytes {2047 * 64 + len('default')}"
    with proxy(binary, path) as admin:
        assert run(admin, "membership-size") == expected
    if binary.with_name("rift-luajit" + binary.suffix).is_file() or os.getenv("RIFT_LUAJIT"):
        plugin = root / "plugins" / "ranker"
        plugin.mkdir(parents=True)
        (plugin / "init.lua").write_text("""
rift.command("permprobe", {console=true, run=function()
    local groups = rift.permissions.groups("%s")
    return "groups " .. #groups .. " bytes " .. #table.concat(groups)
end})
""" % UUID)
        path.write_text(path.read_text().replace("return config", """
config.components.ranker = {path="plugins/ranker/init.lua", trusted=true}
return config
"""))
        with proxy(binary, path) as admin:
            assert run(admin, "membership-size") == expected
    print("ok: WIT permission grants, audit, inheritance, expiry, context edits, restart and large directory")


async def clustered(nodes, guest, backend):
    from permissions_gyr_bus import RULES, committed, config, console, elect, ready

    shutil.copyfile(guest, nodes[0].root / "permissions.wasm")
    extra = f'components = {{ ranker={{ path="permissions.wasm", allow={lua(READS + WRITES)} }} }},'
    # Persistent plugin initialization reads the replicated store before
    # binding administration. Start peers together so they can elect a leader.
    await asyncio.gather(*(asyncio.to_thread(node.start, config(node, nodes, backend, True, RULES + extra))
                           for node in nodes))
    for node in nodes:
        await ready(node)
    leader = await elect(nodes)
    await committed(nodes, 1)
    others = [n for n in nodes if n is not leader]
    for revision, op in enumerate(("grant", "join", "meta", "scoped"), 2):
        assert run(console(others[revision % len(others)]), op) == "changed", op
        await committed(nodes, revision)
    for node in nodes:
        admin = console(node)
        assert run(admin, "has") == "yes"
        assert run(admin, "read") == VALUE
        membership(admin, "builder")
        state = admin.request()
        assert {log["actor"] for log in state["changes"]} == {"component:ranker"}
        assert len(state["users"][UUID]["nodes"]) == 4
    leader.stop()
    successor = await elect(others, leader.name)
    assert run(console(successor), "leave") == "changed"
    await committed(others, 6)
    for node in others:
        membership(console(node))
    print("ok: WIT permission replication, follower writes, promotion and actor audit")


async def stale_peer(peers, guest):
    from cluster_configuration import applied, edit, source as deployment
    from cluster_gyr import eventually
    from permissions_gyr_bus import committed, console, elect, ready

    root = peers[0].root
    shutil.copyfile(guest, root / "permissions.wasm")
    modules = root / "lua"
    modules.mkdir()
    for peer in peers:
        peer.env["RIFT_PEER"] = peer.name
        (root / ("state-" + peer.name)).mkdir()
        (modules / f"initial_{peer.name}.lua").write_text("return true")
    setup = f"""
  database = {{backend="sqlite", permissions=false, file="db-" .. rift.peer .. ".sqlite3"}},
  components = {{ranker={{path="permissions.wasm", allow={lua(READS + WRITES)}}}}},
"""
    original = deployment(peers, 123).replace("return {", "return {" + setup, 1).replace(
        "configuration = true", "configuration = true, permissions = true")
    await asyncio.gather(*(asyncio.to_thread(peer.start, original) for peer in peers))
    for peer in peers:
        (modules / f"initial_{peer.name}.lua").write_text("return false")
        await ready(peer)
    await applied(peers, original, 123)
    leader = await elect(peers)
    others = [peer for peer in peers if peer is not leader]
    leader.stop()
    for peer in others:
        await eventually(lambda: peer.command("cluster"),
                         lambda s: s["state"]["ready"] and s["state"]["leader"] != leader.name and
                         not next(p for p in s["peers"] if p["name"] == leader.name)["connected"])
    assert run(console(others[0]), "grant") == "changed"
    await committed(others, 2)
    updated = original.replace("max_players = 123", "max_players = 72")
    assert edit(others[1], updated)["applied"]
    await applied(others, updated, 72)
    # The guest calls permissions.set in init and requires an error.
    # Waiting for the new deployment here would deadlock startup, since
    # the interpreter must finish initialization before it can install it.
    leader.start(original)
    await ready(leader)
    await applied(peers, updated, 72)
    await committed(peers, 2)
    admin = console(leader)
    assert not nodes(admin, "probe.init")
    assert run(admin, "has") == "yes"
    assert run(admin, "unset") == "changed"
    await committed(peers, 3)
    print("ok: rejected init write, stale deployment catch-up and active WIT permission callbacks")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--guest", required=True, type=Path)
    parser.add_argument("--cluster", action="store_true", help="also exercise three QUIC peers with aioquic")
    args = parser.parse_args()
    binary, guest = args.binary.resolve(), args.guest.resolve()
    with TemporaryDirectory() as directory:
        exercise(binary, guest, Path(directory))
    if args.cluster:
        from bus_gyr import network

        backend = Backend("lobby")
        try:
            with network(binary, ["alpha", "bravo", "charlie"]) as nodes:
                asyncio.run(asyncio.wait_for(clustered(nodes, guest, backend), 70))
        finally:
            backend.close()
        with network(binary, ["alpha", "bravo", "charlie"]) as peers:
            asyncio.run(asyncio.wait_for(stale_peer(peers, guest), 60))


if __name__ == "__main__":
    main()
