#!/usr/bin/env python3
"""Exercise durable shared state across three real Rift processes and an offline voter."""

import asyncio
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile

from bus_gyr import binary_argument, network, publish, read_frame, service, subscribe, unpack_message
from cluster_configuration import applied, edit, fingerprint, source, start
from cluster_gyr import eventually, ready
from proxy import Backend, Player
from templates_gyr import commit, repository


def settings(nodes, backend, repo, *, record_ip=True, generation=0):
    base = source(nodes, 123).replace(":25566", f":{backend.port}")
    ports = ", ".join(f"{n.name} = {n.bus}" for n in nodes)
    extra = f"""
  players = {{record_ip = {str(record_ip).lower()}}},
  messaging = {{
    listen = "127.0.0.1:" .. ({{ {ports} }})[rift.peer],
    certificate = rift.peer .. ".pem", private_key = rift.peer .. ".key",
    principals = {{
      {{name="directory", token_env="RIFT_TEST_SERVICE", players=true,
        publish={{"rift.players.lookup", "rift.players.set_language"}}, subscribe={{"_INBOX.>"}}}}
    }},
  }},
  template_storage = "templates-" .. rift.peer,
  template_sources = {{ world = {{ git = "{repo.as_uri()}", ref = "main" }} }},
  on_join = function(ctx)
    local p = assert(rift.players.lookup(ctx.uuid))
    if not p.language then assert(rift.players.set_language(ctx.uuid, "fr_CA")) end
  end,
"""
    return f"-- generation {generation}\n" + """
rift.command("counter", {console=true, run=function(p)
  local store = rift.store
  if p.args == "increment" then return "count/" .. store.increment("game", "score", 1) end
  if p.args == "decrement" then return "count/" .. store.increment("game", "score", -1) end
  if p.args == "delete" then return tostring(store.delete("game", "score")) end
  if p.args == "bad" then
    store.set("game", "raw", "text")
    assert(not pcall(store.increment, "game", "raw", 1))
    assert(store.get("game", "raw") == "text")
    store.set("game", "max", "9007199254740991")
    assert(not pcall(store.increment, "game", "max", 1))
    return "kept/" .. store.get("game", "max")
  end
  if p.args == "put" then
    store.set("game", "large", string.rep("a", 65536))
    return "written"
  end
  if p.args == "size" then return "size/" .. #store.get("game", "large") end
  return "count/" .. tostring(store.get("game", "score"))
end})
""" + base.replace("  listeners =", extra + "  listeners =")


def http(node, route, method="GET", body=None, *, status=200):
    conn = node.admin_client()
    try:
        conn.sock.settimeout(35)
        conn.request(method, "/api/" + route, body, {
            "Authorization": "Bearer " + node.env["RIFT_ADMIN_TOKEN"],
            "Content-Type": "application/octet-stream", "Connection": "close"})
        reply = conn.getresponse()
        data = reply.read()
        assert reply.status == status, (node.name, method, route, reply.status, data[:256], node.log.read_text())
        content = reply.getheader("Content-Type", "")
        if "application/octet-stream" in content or "text/plain" in content:
            return data
        return json.loads(data)
    finally:
        conn.close()


def tree(node):
    return node.root / ("templates-" + node.name)


def counter(node, op="get"):
    return node.command("plugins run counter " + op)


def directory(node):
    return http(node, "directory")["players"]


def ledgers(nodes):
    return [http(n, "audit")["events"] for n in nodes]


async def audit_outage(nodes):
    original = """
local function increment()
  return tostring(rift.store.increment("isolated", "count", 1))
end
rift.command("isolation", {console=true, run=function(p)
  if p.args == "get" then return "stored/" .. tostring(rift.store.get("isolated", "count")) end
  if p.args == "protected" then
    local ok = pcall(increment)
    if not ok then return "handled/" .. tostring(rift.store.get("isolated", "count")) end
    return "unexpected success"
  end
  return increment()
end})
rift.http("commit", function(p)
  if p.path == "/broken" then error("private details") end
  return increment()
end)
""" + source(nodes, 123)
    start(nodes, original)
    leader = await converged(nodes)
    await applied(nodes, original, 123)
    origin = next(n for n in nodes if n is not leader)
    others = [n for n in nodes if n is not origin]
    root = origin.root / ("state-" + origin.name)

    def targets(peer):
        events = http(peer, "audit")["events"]
        return [e["target"] for e in events if e["action"] == "sync"]

    # Identical requests are distinct actions even within the same second.
    accepted = ["missing"] * 4
    for name in accepted:
        origin.command("sync " + name, ok=False)
    for peer in nodes:
        await eventually(lambda: targets(peer), lambda values: values == accepted)
    for peer in others:
        peer.stop()
    await eventually(lambda: origin.command("cluster"), lambda row: not row["state"]["ready"])
    # More than one disk page and several consensus batches, all while the
    # issuer is isolated. These denied actions must remain visible as such.
    backlog = [f"absent{i}" for i in range(270)]
    for name in backlog:
        origin.command("sync " + name, ok=False)
    assert targets(origin) == accepted
    metrics = origin.metrics()
    assert metrics["rift_cluster_audit_outbox_ready"] == 1
    assert metrics["rift_cluster_audit_outbox_entries"] == len(backlog)
    # A callback may handle its own failure and return an ordinary answer.
    # An unhandled timeout instead advertises an uncertain commit without
    # exposing arbitrary script errors to the operator.
    caught = http(origin, "command", "POST", b"plugins run isolation protected")
    assert caught["message"] == "handled/nil", caught
    failed = http(origin, "command", "POST", b"plugins run isolation raw", status=503)
    assert "unconfirmed" in failed["error"], failed
    assert b"unconfirmed" in http(origin, "plugins/commit/write", status=503)
    assert b"private details" not in http(origin, "plugins/commit/broken", status=502)
    origin.process.kill()
    origin.process.wait(timeout=5)
    origin.process = None
    pages = sorted(root.glob("audit.outbox.*"))
    assert len(pages) == 2, pages
    completed = pages[0].read_bytes()
    with pages[-1].open("ab") as stream:
        stream.write(b"interrupted write")
    for peer in nodes:
        peer.start(peer.config.read_text())
    leader = await converged(nodes)
    expected = accepted + backlog
    for peer in nodes:
        await eventually(lambda: targets(peer), lambda values: values == expected, timeout=25)
        assert all(e["status"] >= 400 for e in http(peer, "audit")["events"] if e["action"] == "sync")
    assert origin.metrics()["rift_cluster_audit_outbox_entries"] == 0
    for peer in nodes:
        assert peer.command("plugins run isolation get") == "stored/nil"
    await eventually(pages[0].exists, lambda exists: not exists)

    # After log compaction a stale local copy of a committed page must be
    # discarded by the replicated member cursor, never replayed as new.
    for i in range(70):
        leader.command(f"cluster set auditbarrier tick-{i}")
        if i % 12 == 11 or i == 69:
            await eventually(lambda: origin.command("cluster get auditbarrier"), lambda value: value["value"] == f"tick-{i}")
    origin.stop()
    pages[0].write_bytes(completed)
    origin.start(origin.config.read_text())
    await converged(nodes)
    origin.command("sync final", ok=False)
    for peer in nodes:
        await eventually(lambda: targets(peer), lambda values: values == expected + ["final"])
    assert not pages[0].exists()
    print("ok: isolated audit replay, partial tail repair and duplicate suppression after compaction", flush=True)


async def converged(nodes):
    state = await asyncio.gather(*(ready(n) for n in nodes))
    return next(node for node in nodes if node.name == state[0]["state"]["leader"])


def export(nodes, peer, fresh):
    archive = peer.root / "shared.rift"
    peer.command("cluster backup " + str(archive))
    for node in nodes:
        node.stop()
    peer.env["RIFT_CLUSTER_TOKEN"] = secrets.token_hex(24)
    peer.config.write_text(fresh.replace('storage_path = "state-" .. rift.peer',
                                         'storage_path = "restored", group = "recovered"'))
    return archive


def restore(peer, archive, *, valid=True, check_blocks=False):
    dest = peer.root / "restored"
    result = subprocess.run([peer.binary, "cluster", "restore", peer.config, archive, dest, "recovered"],
                            cwd=peer.root, env=peer.env, capture_output=True, timeout=30)
    assert (result.returncode == 0) == valid, (result.stdout, result.stderr)
    assert dest.exists() == valid
    if check_blocks:
        block = next(dest.glob("raft.blob.*"))
        data = block.read_bytes()
        assert block.name == "raft.blob." + hashlib.sha256(data).hexdigest()
        block.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        try:
            broken = subprocess.run([peer.binary, "--config", peer.config], cwd=peer.root, env=peer.env,
                                    capture_output=True, timeout=15)
            assert broken.returncode == 1 and b"invalid state snapshot" in broken.stdout + broken.stderr
        finally:
            block.write_bytes(data)
    if valid:
        peer.start(peer.config.read_text())


async def player_checks(nodes, original, hidden):
    a, b, c = nodes
    with closing(Player(a.game, "Alicia", 767)) as player:
        assert player.kicked is None and player.where() == "lobby"
        first, = await eventually(lambda: directory(b),
                                  lambda rows: rows and rows[0]["online"] and rows[0]["language"] == "fr_CA")
        assert first["last_ip"] == "127.0.0.1" and first["last_server"] == "lobby", first
        # Both bus request styles must confirm the committed value before
        # answering. A lookup issued immediately afterwards cannot see the
        # previous preference on the submitting node.
        async with b.client("RIFT_TEST_SERVICE") as bus:
            target = {"target": first["uuid"]}
            assert await service(bus, "rift.players.set_language", dict(target, language="it_IT"))
            assert (await service(bus, "rift.players.lookup", target))["language"] == "it_IT"
            reply = "_INBOX.language"
            reader, writer = await subscribe(bus, reply, local=True)
            await publish(bus, "rift.players.set_language", json.dumps(dict(target, language=None)).encode(), reply)
            assert json.loads(unpack_message(await read_frame(reader))[2]) == {"ok": True, "data": True}
            writer.write_eof()
            assert (await service(bus, "rift.players.lookup", target))["language"] is None
        c.command("language Alicia de-DE")
        await eventually(lambda: a.command("players"), lambda status: status["players"][0]["language"] == "de-DE")
    await eventually(lambda: directory(c), lambda rows: rows and not rows[0]["online"])
    assert edit(b, hidden)["applied"]
    await applied(nodes, hidden, 123)
    with closing(Player(c.game, "Alicia", 767)) as player:
        assert player.kicked is None and player.where() == "lobby"
        assert c.command("players")["players"][0]["language"] == "de-DE"
        await eventually(lambda: directory(a), lambda rows: rows and rows[0]["last_ip"] == "")
    for n in nodes:
        row, = await eventually(lambda: directory(n), lambda rows: rows and not rows[0]["online"])
        assert row["language"] == "de-DE" and row["first_seen"] == first["first_seen"]
        assert row["last_ip"] == "" and row["uuid"] == first["uuid"]
    assert http(c, "history/" + fingerprint(original))["source"] == original
    print("ok: remote lookup and live language changes, record_ip reload and address erasure", flush=True)


async def counters(nodes):
    calls = [asyncio.to_thread(counter, node, "increment") for node in nodes]
    replies = await asyncio.gather(*calls)
    assert sorted(replies) == ["count/1", "count/2", "count/3"], replies
    assert counter(nodes[1], "decrement") == "count/2"
    assert counter(nodes[0], "put") == "written"
    assert counter(nodes[2], "bad") == "kept/9007199254740991"
    for n in nodes:
        await eventually(lambda: counter(n), lambda v: v == "count/2")
        assert counter(n, "size") == "size/65536"
    print("ok: concurrent Raft increments, invalid counters and 64 KiB Lua values", flush=True)


async def templates(nodes, follower, second, repo):
    def source_status(peer=follower):
        return next(row for row in http(peer, "templates")["sources"] if row["name"] == "world")

    async def concurrent_sync():
        await asyncio.gather(*(asyncio.to_thread(peer.command, "sync world") for peer in (follower, second)))

    follower.command("sync world")
    for n in nodes:
        target = tree(n) / "world/base/motd.txt"
        await eventually(lambda: target.exists() and target.read_text(), lambda s: s == "initial", timeout=30)
        assert not (tree(n) / "world/.git").exists()
        assert (tree(n) / "world/.rift-source").is_file()
    await eventually(source_status, lambda s: s["job"] == "idle" and not s["last_error"])
    commit(repo, "next")
    await concurrent_sync()
    for n in nodes:
        target = tree(n) / "world/base/motd.txt"
        await eventually(lambda: target.exists() and target.read_text(), lambda s: s == "next", timeout=30)
    latest = await eventually(source_status, lambda s: s["job"] == "idle" and not s["last_error"])
    await eventually(lambda: source_status(second),
                     lambda s: s["job"] == "idle" and not s["last_error"] and s["commit"] == latest["commit"])
    unreachable = repo.with_name(repo.name + ".offline")
    repo.rename(unreachable)
    try:
        await concurrent_sync()
        for peer in (follower, second):
            failed = await eventually(lambda: source_status(peer), lambda s: s["job"] == "idle" and s["last_error"])
            assert failed["commit"] == latest["commit"]
        for n in nodes:
            assert (tree(n) / "world/base/motd.txt").read_text() == "next"
    finally:
        unreachable.rename(repo)
    entry = "files/templates/map/base/hello.txt"
    http(follower, entry, "PUT", b"first")
    for n in nodes:
        target = tree(n) / "map/base/hello.txt"
        await eventually(lambda: target.exists() and target.read_bytes(), lambda s: s == b"first")
        assert http(n, entry) == b"first"
    http(follower, entry, "DELETE")
    for n in nodes:
        await eventually(lambda: (tree(n) / "map/base/hello.txt").exists(), lambda exists: not exists)
    top = "files/templates/description.txt"
    http(follower, top, "PUT", b"standalone")
    for n in nodes:
        target = tree(n) / "description.txt"
        await eventually(lambda: target.exists() and target.read_bytes(), lambda data: data == b"standalone")
    http(follower, top, "DELETE")
    for n in nodes:
        await eventually(lambda: (tree(n) / "description.txt").exists(), lambda exists: not exists)
    print("ok: Git refresh and failure propagation, follower template upload and deletion", flush=True)


async def run(nodes, backend, repo):
    original = settings(nodes, backend, repo)
    hidden = settings(nodes, backend, repo, record_ip=False)
    start(nodes, original)
    leader = await converged(nodes)
    await applied(nodes, original, 123)
    follower, offline = (n for n in nodes if n is not leader)
    await counters(nodes)
    await player_checks(nodes, original, hidden)
    await templates(nodes, follower, offline, repo)
    await eventually(lambda: ledgers(nodes),
                     lambda rows: rows[0] == rows[1] == rows[2] and
                     any(x["action"] == "language" for x in rows[0]) and
                     any(x["actor"] == "bus:directory" and x["action"] == "players.set_language" for x in rows[0]))

    offline.stop()
    live = [leader, follower]
    for peer in live:
        await eventually(lambda: peer.command("cluster"),
                         lambda s: s["state"]["ready"] and
                         all(not p["connected"] for p in s["peers"] if p["name"] == offline.name))
    leader.command("language Alicia es_MX")
    assert counter(follower, "increment") == "count/3"
    revision = hidden
    for i in range(1, 4):
        revision = settings(nodes, backend, repo, record_ip=False, generation=i)
        assert edit(follower, revision)["applied"]
        await applied(live, revision, 123)

    # Larger than the inline limit. Force compaction while one voter is
    # offline so it can only catch up via the external block protocol.
    level = bytes(range(251)) * 18000
    uri = "files/templates/map/base/level.dat"
    http(follower, uri, "PUT", level)
    for i in range(75):
        leader.command(f"cluster set checkpoint part-{i}")
        if i % 12 == 11 or i == 74:
            await eventually(lambda: follower.command("cluster get checkpoint"), lambda r: r["value"] == f"part-{i}")
    for n in live:
        await eventually(lambda: list((n.root / ("state-" + n.name)).glob("raft.blob.*")), bool)
    # Simulate a previous transfer which stopped after two blocks. One
    # cached block is intact, the other has the right size but bad bytes.
    # Catch-up must verify the prefix and fetch both missing and bad data.
    saved = sorted((leader.root / ("state-" + leader.name)).glob("raft.blob.*"))
    assert len(saved) >= 3
    destination = offline.root / ("state-" + offline.name)
    shutil.copyfile(saved[0], destination / saved[0].name)
    damaged = destination / saved[1].name
    damaged.write_bytes(bytes(saved[1].stat().st_size))
    offline.start(offline.config.read_text())
    await converged(nodes)
    await applied(nodes, revision, 123)
    target = tree(offline) / "map/base/level.dat"
    await eventually(lambda: target.exists() and target.read_bytes() == level, bool, timeout=25)
    assert http(offline, uri) == level and counter(offline) == "count/3"
    if damaged.exists():
        assert damaged.name == "raft.blob." + hashlib.sha256(damaged.read_bytes()).hexdigest()
    assert directory(offline)[0]["language"] == "es_MX"
    history = [http(n, "history") for n in nodes]
    assert history[0] == history[1] == history[2] and len(history[0]["revisions"]) >= 4
    assert http(offline, "history/" + fingerprint(hidden))["source"] == hidden
    await eventually(lambda: ledgers(nodes),
                     lambda rows: rows[0] == rows[1] == rows[2] and
                     any(x["action"] == "PUT files" for x in rows[0]))
    assert edit(offline, fingerprint(hidden), rollback=True)["applied"]
    await applied(nodes, hidden, 123)
    assert counter(offline, "delete") in (True, "true")
    await eventually(lambda: counter(leader), lambda v: v == "count/nil")
    print("ok: offline voter installs external snapshot, audit, history and rollback", flush=True)

    fresh = settings([offline], backend, repo, record_ip=False).replace('"templates-"', '"restored-templates-"')
    fresh = fresh.replace('ref = "main"', 'ref = "refs/heads/main"')
    archive = export(nodes, offline, fresh)
    assert archive.stat().st_size > len(level)
    restore(offline, archive, check_blocks=True)
    await converged([offline])
    assert counter(offline, "size") == "size/65536"
    assert directory(offline)[0]["language"] == "es_MX"
    assert http(offline, uri) == level
    assert http(offline, "history/" + fingerprint(original))["source"] == original
    assert any(e["action"] == "PUT files" for e in ledgers([offline])[0])
    # The fresh deployment changed the Git ref. The old checkout must
    # remain recoverable without being reported as a match for the new ref.
    restored_tree = offline.root / ("restored-templates-" + offline.name) / "world"
    await eventually(lambda: (restored_tree / ".rift-source").is_file(), bool)
    assert (restored_tree / "base/motd.txt").read_text() == "next"
    assert not http(offline, "templates")["sources"][0]["synced"]
    offline.command("sync world")
    await eventually(lambda: http(offline, "templates")["sources"][0],
                     lambda row: row["job"] == "idle" and row["synced"] and not row["last_error"])
    print("ok: single-member restore rebuilds local templates and shared records from a portable backup", flush=True)


PRIVATE = '''
local store = require("rift.store")
local serial = store.increment("demo", "visits", 1)
local initial = store.get("game", "score")
if initial then assert(store.increment("game", "boots", 1) > 0) end
rift.command("privatecounter", {console=true, run=function(p)
    if p.args == "initial" then return "initial/" .. tostring(initial) end
    if p.args == "serial" then return "serial/" .. serial end
    if p.args == "increment" then return "count/" .. store.increment("game", "score", 1) end
    if p.args == "boots" then return "boots/" .. tostring(store.get("game", "boots")) end
    if p.args == "clear" then return "removed/" .. tostring(store.delete("game", "score")) end
    local value = store.get("game", "score")
    return "count/" .. tostring(value)
end})
'''


async def private_stores(nodes):
    root = nodes[0].root
    plugin = root / "plugins" / "demo"
    plugin.mkdir(parents=True)
    (plugin / "init.lua").write_text(PRIVATE)
    modules = root / "lua"
    modules.mkdir()
    component = '''
  components = { demo = {path="plugins/demo/init.lua", trusted=true} },
  listeners ='''
    text = source(nodes, 123).replace("  listeners =", component)
    for node in nodes:
        node.env["RIFT_PEER"] = node.name
        (root / ("state-" + node.name)).mkdir()
        (modules / f"initial_{node.name}.lua").write_text("return true")
    await asyncio.gather(*(asyncio.to_thread(n.start, text) for n in nodes))
    for node in nodes:
        (modules / f"initial_{node.name}.lua").write_text("return false")
    leader = await converged(nodes)
    await applied(nodes, text, 123)

    def call(n, op="get"):
        return n.command("plugins run privatecounter " + op)

    assert sorted(call(n, "serial") for n in nodes) == ["serial/1", "serial/2", "serial/3"]
    replies = await asyncio.gather(*(asyncio.to_thread(call, n, "increment") for n in nodes))
    assert sorted(replies) == ["count/1", "count/2", "count/3"], replies
    for n in nodes:
        await eventually(lambda: call(n), lambda v: v == "count/3")
        assert call(n, "initial") == "initial/nil"
    offline = next(n for n in nodes if n is not leader)
    offline.stop()
    assert call(leader, "increment") == "count/4"
    offline.start(text)
    await converged(nodes)
    assert call(offline, "initial") == "initial/4"
    assert call(offline, "serial") == "serial/4"
    await eventually(lambda: call(leader, "boots"), lambda v: v == "boots/1")
    assert call(offline, "clear") == "removed/true"
    for n in nodes:
        await eventually(lambda: call(n), lambda v: v == "count/nil")
    assert not list(root.glob(".rift-*.store"))
    print("ok: isolated workers share a private store and see offline changes before initialization", flush=True)
    archive = export(nodes, offline, source([offline], 123).replace("  listeners =", component))
    # A portable image with a correct outer digest must still validate
    # the guest store framing before publishing any recovered files.
    body = bytearray(archive.read_bytes()[:-32])
    key = body.index(b"\x00\x04demo\x00\x06visits")
    body[key + 6:key + 8] = b"\xff\xff"
    corrupt = root / "bad-store.rift"
    corrupt.write_bytes(body + hashlib.sha256(body).digest())
    restore(offline, corrupt, valid=False)
    restore(offline, archive)
    await converged([offline])
    assert call(offline, "serial") == "serial/5"
    assert call(offline, "boots") == "boots/1"
    print("ok: portable recovery rejects malformed plugin images and preserves valid private data", flush=True)


def main():
    binary = binary_argument()
    with tempfile.TemporaryDirectory() as work, network(binary, ["alpha", "bravo", "charlie"]) as nodes:
        repo, _ = repository(Path(work))
        with closing(Backend("lobby")) as backend:
            try:
                asyncio.run(run(nodes, backend, repo))
            except BaseException:
                for n in nodes:
                    if n.log.exists():
                        print(n.name, n.log.read_text()[-3000:])
                raise
    if os.getenv("RIFT_LUAJIT") or shutil.which("luajit"):
        with network(binary, ["alpha", "bravo", "charlie"]) as nodes:
            asyncio.run(private_stores(nodes))
    with network(binary, ["alpha", "bravo", "charlie"]) as nodes:
        asyncio.run(audit_outage(nodes))


if __name__ == "__main__":
    main()
