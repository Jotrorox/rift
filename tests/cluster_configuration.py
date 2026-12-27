#!/usr/bin/env python3
"""Exercise shared Lua deployments through real Raft, HTTP and file reloads."""
import asyncio
import hashlib
import json
from pathlib import Path
import shutil
import socket

from bus_gyr import HOST, binary_argument, network
from cluster_gyr import eventually, ready


def fingerprint(text):
    return hashlib.sha256(text.encode()).hexdigest()


def source(nodes, limit):
    rows = ", ".join(f'{n.name} = {{ game = {n.game}, admin = {n.admin}, peer = {n.peer} }}' for n in nodes)
    return f'''local nodes = {{ {rows} }}
local me = nodes[rift.peer]
local peers = {{}}
for name, node in pairs(nodes) do
    if name ~= rift.peer then peers[name] = "{HOST}:" .. node.peer end
end
return {{
  authentication = {{allow_offline_hooks = true}},
  listeners = {{ public = "{HOST}:" .. me.game }},
  backends = {{ lobby = "{HOST}:25566" }},
  routes = {{ public = "lobby" }},
  limits = {{ max_players = {limit} }},
  admin = {{ listen = "{HOST}:" .. me.admin }},
  cluster = {{
    peer = rift.peer, listen = "{HOST}:" .. me.peer, peers = peers,
    certificate = rift.peer .. ".pem", private_key = rift.peer .. ".key", ca = "ca.pem",
    storage_path = "state-" .. rift.peer, bootstrap = require("initial_" .. rift.peer),
    configuration = true,
  }},
}}
'''


def edit(node, source, expected=200, *, rollback=False, revision=None):
    original = revision or fingerprint(node.config.read_text())
    client = node.admin_client()
    client.timeout = 16
    client.sock.settimeout(16)
    try:
        client.request("POST" if rollback else "PUT", "/api/config/rollback" if rollback else "/api/config",
                       source.encode(), {"Authorization": "Bearer " + node.env["RIFT_ADMIN_TOKEN"],
                                         "Content-Type": "text/plain", "If-Match": '"' + original + '"'})
        reply = client.getresponse()
        data = json.loads(reply.read())
        assert reply.status == expected, (node.name, data, reply.status, node.log.read_text())
        return data
    finally:
        client.close()


async def applied(nodes, text, limit):
    revisions = set()
    for node in nodes:
        report = await eventually(lambda: node.command("cluster configuration"),
                                  lambda c: c["ready"] and c["revision"] == fingerprint(text))
        assert not report["conflict"] and not report["failed"], report
        assert report["index"] == report["installed"] and report["index"] > 0
        assert report["local"] == report["revision"] and node.config.read_text() == text
        assert node.command("status")["max_players"] == limit
        assert node.metrics()["rift_cluster_configuration_ready"] == 1
        revisions.add(report["index"])
    assert len(revisions) == 1, revisions


def start(nodes, original):
    modules = nodes[0].root / "lua"
    modules.mkdir()
    for n in nodes:
        n.env["RIFT_PEER"] = n.name
        (n.root / ("state-" + n.name)).mkdir()
        init = modules / f"initial_{n.name}.lua"
        init.write_text("return true")
        n.check(original.replace("configuration = true", 'configuration = "on"'), False)
        n.check(original.replace("peer = rift.peer,", 'peer = "different",'), False)
        n.start(original)
        init.write_text("return false")


async def run(nodes):
    original = source(nodes, 123)
    start(nodes, original)
    state = await ready(nodes[0])
    await applied(nodes, original, 123)
    leader = next(n for n in nodes if n.name == state["state"]["leader"])
    left, right = [n for n in nodes if n is not leader]

    # Rejection on only one remote peer must not change any active VM.
    broken = source(nodes, f'(rift.peer == "{right.name}" and 0 or 321)')
    edit(left, broken, 400)
    await applied(nodes, original, 123)
    first = source(nodes, 321)
    assert edit(left, first)["applied"]
    await applied(nodes, first, 321)
    edit(leader, original, 412, revision=fingerprint(original))
    for n in nodes:
        assert n.command("history")["revisions"][0]["revision"] == fingerprint(original)
    assert edit(right, fingerprint(original), rollback=True)["applied"]
    await applied(nodes, original, 123)
    print("ok: remote preflight, follower save, stale editor and rollback")

    # A hand edit blocks a different deployment. Reloading that file
    # explicitly proposes its contents to the other proxies.
    right.config.write_text(source(nodes, 654))
    edit(left, first, 400)
    assert right.config.read_text() == source(nodes, 654)
    right.command("reload")
    await applied(nodes, source(nodes, 654), 654)
    leader.stop()
    for survivor in (left, right):
        await eventually(lambda: survivor.command("cluster"),
                         lambda c: c["state"]["ready"] and c["state"]["leader"] != leader.name and
                         not next(p for p in c["peers"] if p["name"] == leader.name)["connected"])
    large = source(nodes, 77).ljust(262144)
    assert edit(left, large)["applied"]
    await applied([left, right], large, 77)
    for i in range(70):
        left.command(f"cluster set revision step-{i}")
        if i % 8 == 7 or i == 69:
            await eventually(lambda: right.command("cluster get revision"), lambda c: c["value"] == f"step-{i}")
    leader.start(leader.config.read_text())
    await ready(leader)
    await applied(nodes, large, 77)
    print("ok: hand edits, new leader, 256 KiB source and catch-up from checkpoint")

    leader.stop()
    manual = source(nodes, 82)
    leader.start(manual)
    await ready(leader)
    await eventually(lambda: leader.command("cluster configuration"),
                     lambda c: c["conflict"] and c["failed"] and not c["ready"])
    assert leader.config.read_text() == manual
    leader.command("config adopt " + fingerprint(manual), ok=False)
    leader.command("config adopt " + fingerprint(large))
    await applied(nodes, large, 77)
    assert leader.command("history")["revisions"][0]["revision"] == fingerprint(manual)
    left.stop()
    right.stop()
    await eventually(lambda: leader.command("cluster"), lambda c: not c["state"]["ready"])
    edit(leader, first, 400)
    assert leader.config.read_text() == large
    print("ok: unknown source preserved, explicit adoption archives it and no minority writes")


async def partial_mesh(nodes):
    # During startup both followers can receive commits from the leader
    # before their own link comes up. Hold that topology throughout this
    # test by pointing the two follower routes at an unresponsive socket.
    hub, writer, validator = nodes
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as blocked:
        blocked.bind((HOST, 0))
        address = f"{HOST}:{blocked.getsockname()[1]}"

        def candidate(limit):
            routes = f'''if rift.peer == "bravo" then peers.charlie = "{address}" end
if rift.peer == "charlie" then peers.bravo = "{address}" end
return {{'''
            return (source(nodes, limit)
                    .replace("return {", routes, 1)
                    .replace("configuration = true,", 'configuration = true, learners = {"bravo", "charlie"},'))

        original = candidate(123)
        start(nodes, original)
        await ready(hub)
        await applied(nodes, original, 123)
        # Elect the hub first, then exercise the normal three-voter group.
        for n in (writer, validator):
            await eventually(lambda: hub.command("cluster members")["members"],
                             lambda rows: all(row.get("lag") == 0 for row in rows))
            assert hub.command("cluster promote " + n.name)["queued"]
            await eventually(lambda: hub.command("cluster"),
                             lambda c: not c["state"]["changing"] and
                             next(p for p in c["peers"] if p["name"] == n.name)["voter"])
        for n in nodes:
            await eventually(lambda: n.command("cluster"),
                             lambda s: s["state"]["ready"] and s["state"]["voters"] == [1, 2, 3])
        assert not next(p for p in writer.command("cluster")["peers"] if p["name"] == validator.name)["connected"]

        broken = candidate('(rift.peer == "charlie" and 0 or 321)')
        refused = edit(writer, broken, 400)
        assert validator.name in refused["error"], refused
        assert "max_players" in validator.log.read_text()
        await applied(nodes, original, 123)
        valid = candidate(321)
        assert edit(writer, valid)["applied"]
        await applied(nodes, valid, 321)

        validator.stop()
        await eventually(lambda: hub.command("cluster"), lambda c: c["state"]["ready"] and
                         not next(p for p in c["peers"] if p["name"] == validator.name)["connected"])
        offline = candidate(456)
        assert edit(writer, offline)["applied"]
        await applied([hub, writer], offline, 456)
        validator.start(validator.config.read_text())
        await applied(nodes, offline, 456)
        print("ok: follower edit preflights through the leader, disconnected voter catches up")


async def component_catchup(nodes):
    """A returning peer may learn of a deployment before its first worker starts."""
    root = nodes[0].root
    shutil.copyfile(Path(__file__).resolve().parents[1] / "components/tests/guard.wasm", root / "guard.wasm")
    modules = root / "lua"
    modules.mkdir()
    for node in nodes:
        node.env["RIFT_PEER"] = node.name
        (root / ("state-" + node.name)).mkdir()
        (modules / f"initial_{node.name}.lua").write_text("return true")

    def candidate(limit):
        setup = """
local store = require("rift.store")
rift.command("probe", {console = true, run = function(p)
  if p.args == "tick" then store.increment("example", "visits", 1) end
  return "visits/" .. (store.get("example", "visits") or "0")
end})
return {
  database = { backend = "sqlite", permissions = false, file = "db-" .. rift.peer .. ".sqlite3" },
  storage = { database = true },
  components = { guard = {path = "guard.wasm"} },
"""
        return source(nodes, limit).replace("return {", setup, 1)

    original = candidate(123)
    await asyncio.gather(*(asyncio.to_thread(n.start, original) for n in nodes))
    for n in nodes:
        (modules / f"initial_{n.name}.lua").write_text("return false")
    state = await ready(nodes[0])
    await applied(nodes, original, 123)
    leader = next(n for n in nodes if n.name == state["state"]["leader"])
    survivors = [n for n in nodes if n is not leader]
    assert leader.command("plugins run probe tick") == "visits/1"
    leader.stop()
    for n in survivors:
        await eventually(lambda: n.command("cluster"),
                         lambda s: s["state"]["ready"] and s["state"]["leader"] != leader.name and
                         not next(p for p in s["peers"] if p["name"] == leader.name)["connected"])
    update = candidate(72)
    assert edit(survivors[0], update)["applied"]
    await applied(survivors, update, 72)
    assert survivors[1].command("plugins run probe tick") == "visits/2"
    leader.start(original)
    await ready(leader)
    await applied(nodes, update, 72)
    # A stuck reload can report the new source as installed while both
    # interpreters still believe they own startup. Exercise both callbacks
    # immediately, then require another deployment from the returning peer.
    assert leader.command("plugins run probe show") == "visits/2"
    assert leader.command("plugins run greet online") == "online"
    latest = candidate(95)
    assert edit(leader, latest)["applied"]
    await applied(nodes, latest, 95)
    for n in nodes:
        assert n.command("plugins run probe show") == "visits/2"
    print("ok: SQLite mirrors, Wasm and Lua callbacks and redeployment after a leader missed an edit")


if __name__ == "__main__":
    binary = binary_argument()
    for case in (run, partial_mesh, component_catchup):
        with network(binary, ["alpha", "bravo", "charlie"]) as proxies:
            try:
                asyncio.run(case(proxies))
            except BaseException:
                for proxy in proxies:
                    if proxy.log.exists():
                        print(proxy.name, proxy.log.read_text()[-2048:])
                raise
