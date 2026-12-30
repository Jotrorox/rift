#!/usr/bin/env python3
"""Exercise offline initialization, authenticated enrollment and rolling Lua deployment."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import secrets
import socket
import shutil
import subprocess
import time

from bus_gyr import HOST, addresses, binary_argument, network
from cluster_configuration import applied, edit, fingerprint, source, start
from cluster_gyr import eventually, ready
from cluster_replication import COUNTER, directory, http
from managed_gyr import free_range
from proxy import Backend, Player, offline


def invoke(node, *args, success=True, env=None):
    result = subprocess.run([node.binary, *args], cwd=node.root, env=env or node.env,
                            capture_output=True, timeout=20)
    assert (result.returncode == 0) == success, (args, result.stderr, result.stdout)
    assert node.env["RIFT_CLUSTER_TOKEN"].encode() not in result.stderr
    return result


def launch(node, *args):
    """Start without replacing the file first, including on an empty host."""
    with node.log.open("ab") as log:
        node.process = subprocess.Popen([node.binary, "--config", node.config, *args],
                                        cwd=node.root, env=node.env, stdout=log, stderr=log)
    until = time.monotonic() + 15
    while node.process.poll() is None and time.monotonic() < until:
        try:
            node.command("status")
            return
        except OSError:
            time.sleep(.025)
    if node.process.poll() is not None:
        node.process = None
    raise AssertionError(node.log.read_text())


def port_open(port):
    with socket.socket() as sock:
        sock.settimeout(.5)
        return sock.connect_ex((HOST, port)) == 0


def join_file(node, via, group="rift"):
    descriptor = node.root / "join.json"
    descriptor.write_text(json.dumps({
        "via": via.name, "address": f"{HOST}:{via.peer}", "group": group,
        "certificate": f"{node.name}.pem", "private_key": f"{node.name}.key", "ca": "ca.pem",
    }))
    return descriptor


async def rolling(nodes):
    alpha, writer, last = nodes
    original = source(nodes, 123)
    new_token = secrets.token_hex(24)
    for node in nodes:
        node.env["RIFT_NEW_CLUSTER_TOKEN"] = new_token
    start(nodes, original)
    for node in nodes:
        await ready(node)
    await applied(nodes, original, 123)
    mismatch = original.replace(f'"{HOST}:25566"', f'"{HOST}:" .. (rift.peer == "{last.name}" and 25567 or 25566)')
    validation = http(writer, "config/validate", "POST", mismatch.encode(), status=400)
    assert "backends" in str(validation) and last.name in str(validation), validation
    reply = edit(writer, mismatch, 400)
    assert "backends" in str(reply) and last.name in str(reply), reply
    for setup in (
        'rift.command("probe", {console=rift.peer=="alpha", run=function(p) return "ok" end})',
        'if rift.peer=="alpha" then rift.on("join",function(p) end) end',
    ):
        candidate = setup + "\n" + original
        validation = http(writer, "config/validate", "POST", candidate.encode(), status=400)
        assert "registrations" in str(validation) and "alpha" in str(validation), validation
        assert "registrations" in str(edit(writer, candidate, 400))
    local_route = 'if rift.peer=="alpha" then rift.on("route",function(p) return "lobby" end) end\n'
    assert not http(writer, "config/validate", "POST", (local_route + original).encode())["applied"]
    rekey = original.replace("configuration = true", 'configuration = true, token_env = "RIFT_NEW_CLUSTER_TOKEN"')
    edit(writer, rekey, 400)
    assert "cannot rotate the cluster membership proof" in writer.log.read_text()
    await applied(nodes, original, 123)
    last.stop()
    await eventually(lambda: writer.command("cluster"),
                     lambda c: c["state"]["ready"] and not next(p for p in c["peers"] if p["name"] == last.name)["connected"])
    assert "backends" in str(edit(writer, mismatch, 400))
    launch(last)
    for node in nodes:
        await ready(node)
    await applied(nodes, original, 123)

    # Map construction order and valid per-host limits do not change the
    # result, but values from a local require() must agree on every host.
    for node in nodes:
        (node.root / "lua" / f"address_{node.name}.lua").write_text(f'return "{HOST}:25566"')
    local_value = source(nodes, '(rift.peer == "alpha" and 234 or 345)').replace(
        f'"{HOST}:25566"', 'require("address_" .. rift.peer)')
    local_value = local_value.replace(
        "{allow_offline_hooks = true}",
        '(rift.peer == "alpha" and {online_mode=false, allow_offline_hooks=true} or '
        '{allow_offline_hooks=true, online_mode=false})')
    assert edit(writer, local_value)["applied"]
    await applied([alpha], local_value, 234)
    await applied([writer, last], local_value, 345)
    module = last.root / "lua" / f"address_{last.name}.lua"
    module.write_text(f'return "{HOST}:25567"')
    strict = invoke(last, "check", "--strict", last.config, success=False)
    assert b"shared configuration differs" in strict.stderr
    assert "backends" in str(edit(alpha, local_value + "\n", 400))
    module.write_text(f'return "{HOST}:25566"')

    # Only one host changes its listener. The other new settings must also
    # wait on every host, including the API caller and the leader.
    new_port = addresses(1)[0]
    updated = source(nodes, 456).replace(f"game = {last.game},", f"game = {new_port},")
    result = edit(writer, updated, 202)
    assert result["pending_restart"] and not result["applied"] and result["revision"] == fingerprint(updated)
    for node in nodes:
        report = await eventually(lambda: node.command("cluster configuration"),
                                  lambda c: c["pending_restart"] and c["revision"] == fingerprint(updated))
        assert not report["failed"] and not report["conflict"], report
        assert report["local"] == fingerprint(local_value) and report["installed"] < report["index"]
        assert node.config.read_text() == updated
        assert node.command("status")["max_players"] == (234 if node is alpha else 345)
    assert port_open(last.game) and not port_open(new_port)
    assert "listeners" in result["message"] and "listeners" in report["reload_error"]
    assert last.metrics()["rift_cluster_configuration_pending_restart"] == 1
    edit(writer, updated + "\n", 409)
    cli = invoke(writer, "admin", "--address", f"{HOST}:{writer.admin}", "reload")
    assert json.loads(cli.stdout)["pending_restart"]
    # A failed edit cannot discard the already durable restart, or change
    # the running generation before the replacement has been validated.
    cache = Path(str(alpha.config) + ".deployed")
    saved = cache.read_bytes()
    alpha.config.write_text("return { broken =")
    http(alpha, "reload", "POST", b"", status=400)
    report = alpha.command("cluster configuration")
    assert report["pending_restart"] and report["revision"] == fingerprint(updated)
    assert cache.read_bytes() == saved and alpha.command("status")["max_players"] == 234
    updated += "\n-- refined while pending\n"
    alpha.config.write_text(updated)
    api = alpha.admin_client()
    try:
        api.request("POST", "/api/reload", b"", {"Authorization": "Bearer " + alpha.env["RIFT_ADMIN_TOKEN"]})
        response = api.getresponse()
        assert response.status == 202 and json.loads(response.read())["pending_restart"]
    finally:
        api.close()

    for node in nodes:
        await eventually(lambda: node.command("cluster configuration"),
                         lambda c: c["pending_restart"] and c["revision"] == fingerprint(updated))
        assert node.config.read_text() == updated
    for node in (last, writer, alpha):
        node.stop()
        launch(node)
        await ready(node)
        await applied([node], updated, 456)
        assert not node.command("cluster configuration")["pending_restart"]
    assert port_open(new_port) and not port_open(last.game)
    await applied(nodes, updated, 456)
    print("ok: evaluated shared settings, per-host limits, HTTP 202 and rolling restarts", flush=True)

    # Restore a lost main file, reject a damaged cache, and preserve a
    # non-parsing edit before explicitly adopting the committed file.
    writer.stop()
    writer.config.write_text(original)
    launch(writer)
    await ready(writer)
    await applied(nodes, updated, 456)
    assert not Path(str(writer.config) + ".hand-edited").exists()
    writer.stop()
    writer.config.unlink()
    cache = Path(str(writer.config) + ".deployed")
    data = cache.read_bytes()
    assert cache.stat().st_mode & 0o077 == 0
    cache.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    invoke(writer, "--config", writer.config, success=False)
    assert not writer.config.exists()
    cache.write_bytes(data)
    state = writer.root / f"state-{writer.name}" / "raft.state"
    checkpoint = state.read_bytes()
    state.write_bytes(checkpoint[:-1] + bytes([checkpoint[-1] ^ 1]))
    invoke(writer, "--config", writer.config, success=False)
    assert not writer.config.exists()
    state.write_bytes(checkpoint)
    launch(writer)
    await ready(writer)
    await applied(nodes, updated, 456)
    writer.stop()
    manual = b"invalid lua (\n"
    writer.config.write_bytes(manual)
    launch(writer, "--adopt-deployed")
    await ready(writer)
    await applied(nodes, updated, 456)
    assert Path(str(writer.config) + ".hand-edited").read_bytes() == manual
    writer.stop()
    writer.config.write_text("a different hand edit")
    invoke(writer, "--config", writer.config, "--adopt-deployed", success=False)
    assert writer.config.read_text() == "a different hand edit"
    assert Path(str(writer.config) + ".hand-edited").read_bytes() == manual
    # Even valid credentials cannot use the download path to recreate
    # a voter's persistent vote or term from an empty directory.
    writer.config.rename(writer.root / "manual.lua")
    shutil.move(state.parent, writer.root / "removed-state")
    await eventually(lambda: alpha.command("cluster"), lambda s: s["state"]["ready"])
    refused = invoke(writer, "--config", writer.config, "--join-from", join_file(writer, alpha), success=False)
    assert b"fresh disk must be enrolled as a learner" in refused.stderr
    assert not writer.config.exists() and not state.parent.exists()
    print("ok: verified local launch copy, missing-file recovery and no-clobber adoption", flush=True)


async def enrollment(nodes):
    founder, learner = nodes
    text = source(nodes, 123).replace(
        "peers = peers,", 'peers = rift.peer == "alpha" and {} or peers, join = rift.peer == "bravo" and {"bravo"} or nil,')
    start([founder], text)
    await ready(founder)
    await applied([founder], text, 123)
    address = founder.root / "lua" / "alpha_backend.lua"
    address.write_text(f'return "{HOST}:25566"')
    # Registration order is local. Evaluating another peer must not replace
    # this VM's console access metadata with that peer's positional values.
    commands = """
local function public() rift.command("publicprobe", {console=true, run=function() return "ok" end}) end
local function private() rift.command("privateprobe", function() return "secret" end) end
if rift.peer == "alpha" then public() private() else private() public() end
"""
    text = commands + text.replace(f'"{HOST}:25566"', f'(rift.peer == "alpha" and require("alpha_backend") or "{HOST}:25566")')
    text = text.ljust(262144)
    assert edit(founder, text)["applied"]
    await applied([founder], text, 123)
    learner.env["RIFT_PEER"] = learner.name
    module = learner.root / "lua" / f"initial_{learner.name}.lua"
    module.write_text("return false")
    descriptor = join_file(learner, founder)
    arguments = ["--config", learner.config, "--join-from", descriptor]
    invoke(learner, *arguments, success=False)
    assert not learner.config.exists()
    assert founder.command(f"cluster add {learner.name} {HOST}:{learner.peer}")["queued"]
    await eventually(lambda: founder.command("cluster members")["members"],
                     lambda rows: any(r["name"] == learner.name and r["role"] == "learner" for r in rows))
    for override in ({"RIFT_CLUSTER_TOKEN": secrets.token_hex(24)}, {"RIFT_PEER": "unlisted"}):
        invoke(learner, *arguments, success=False, env=dict(learner.env, **override))
        assert not learner.config.exists() and not (learner.root / f"state-{learner.name}").exists()
    join_file(learner, founder, "other")
    invoke(learner, *arguments, success=False)
    assert not learner.config.exists()
    join_file(learner, founder)
    module.write_text('return "invalid"')
    invoke(learner, *arguments, success=False)
    assert not learner.config.exists() and not (learner.root / f"state-{learner.name}").exists()
    module.write_text("return false")
    # The learner's own variant still matches. Reject a divergent founder
    # variant before creating the main file or its Raft directory.
    address.write_text(f'return "{HOST}:25567"')
    failed = invoke(learner, *arguments, success=False)
    assert b"Shared section 'backends' differs on peer alpha" in failed.stderr, failed.stderr
    assert not learner.config.exists() and not (learner.root / f"state-{learner.name}").exists()
    address.write_text(f'return "{HOST}:25566"')
    launch(learner, "--join-from", descriptor)
    for node in nodes:
        await ready(node)
    await applied(nodes, text, 123)
    assert learner.command("cluster")["role"] == "learner"
    assert learner.command("plugins run publicprobe read") == "ok"
    learner.command("plugins run privateprobe read", ok=False)
    assert learner.config.stat().st_mode & 0o077 == 0
    learner.stop()
    launch(learner)
    await ready(learner)
    await applied(nodes, text, 123)
    print("ok: only a credentialed, enrolled learner can download a missing main file", flush=True)


async def initialize(nodes):
    node, = nodes
    node.env["RIFT_PEER"] = node.name
    target = COUNTER + source(nodes, 97).replace('require("initial_" .. rift.peer)', "false")
    target = target.replace("admin = { listen", 'admin = { records_directory = "ops-history", listen')
    before = target.split("  cluster = {")[0] + '  storage = {path="extensions.bin"},\n}\n'
    node.start(before)
    assert node.command("plugins run counter increment") == "count/1"
    assert edit(node, before + "\n")["applied"]
    node.stop()
    node.config.write_text(target)
    root = node.root / "local" / "templates" / "arena"
    root.mkdir(parents=True)
    (root / "level.dat").write_text("seeded world")
    old_store = node.root / "extensions.bin"
    old_data = old_store.read_bytes()
    destination = node.root / ("state-" + node.name)
    args = ["cluster", "init", node.config, "--extension-store"]
    invoke(node, *args, "missing.bin", success=False)
    corrupt = node.root / "truncated.bin"
    corrupt.write_bytes(old_data[:-1])
    invoke(node, *args, corrupt, success=False)
    assert not destination.exists()
    audit = node.root / "ops-history" / "audit.jsonl"
    records = audit.read_bytes()
    audit.write_bytes(records + b'{"actor":')
    invoke(node, *args, old_store, success=False)
    assert not destination.exists()
    assert not Path(str(node.config) + ".deployed").exists()
    audit.write_bytes(records)
    invoke(node, *args, old_store)
    assert old_store.read_bytes() == old_data
    assert (destination / "raft.state").stat().st_size
    invoke(node, *args, old_store, success=False)
    old_store.unlink()
    (root / "level.dat").unlink()
    node.config.unlink()
    launch(node)
    await ready(node)
    await applied(nodes, target, 97)
    assert node.command("plugins run counter get") == "count/1"
    assert node.command("plugins run counter increment") == "count/2"
    assert any(r["revision"] == fingerprint(before) for r in node.command("history")["revisions"])
    assert any(e["action"] == "save" and e["status"] == 200 for e in http(node, "audit")["events"])
    await eventually(lambda: (root / "level.dat").exists(), bool)
    assert (root / "level.dat").read_text() == "seeded world"
    extra = f"""  storage = {{quota = {{entries = 20}}}},
  messaging = {{
    listen = "{HOST}:{node.bus}", certificate = "{node.name}.pem", private_key = "{node.name}.key",
    principals = {{{{name = "plugin", token_env = "RIFT_TEST_BUS", publish = {{"game.>"}}}}}},
  }},
  listeners ="""
    # Replacing a regular destination is live even with a replicated
    # source. The transport and storage changes still require a restart.
    renamed = target.replace("lobby", "spawn")
    assert edit(node, renamed)["applied"]
    await applied(nodes, renamed, 97)
    assert [b["name"] for b in node.command("status")["backends"]] == ["spawn"]
    replacement = target.replace("  listeners =", extra).replace("lobby", "arena")
    staged = edit(node, replacement, 202)
    assert all(name in staged["message"] for name in ("messaging", "storage")), staged
    assert "backends" not in staged["message"], staged
    assert node.command("plugins run counter increment") == "count/3"
    node.stop()
    launch(node)
    await ready(node)
    await applied(nodes, replacement, 97)
    assert node.command("plugins run counter get") == "count/3"
    async with node.client():
        pass
    print("ok: offline conversion retains state, revision history and template trees across restarts", flush=True)


async def initialize_memory(nodes):
    node, = nodes
    node.env["RIFT_PEER"] = node.name
    target = source(nodes, 97).replace('require("initial_" .. rift.peer)', "false")
    target = target.replace("admin = { listen", "admin = { records_directory = false, listen")
    node.config.write_text(target)
    stale = Path(str(node.config) + ".records")
    stale.mkdir()
    (stale / "audit.jsonl").write_text("stale data from a previous installation")
    invoke(node, "cluster", "init", node.config)
    launch(node)
    await ready(node)
    await applied(nodes, target, 97)
    print("ok: memory-only records ignore stale on-disk history during cluster init", flush=True)


async def initialize_sql(nodes):
    node, = nodes
    node.env["RIFT_PEER"] = node.name
    db = node.root / "standalone.db"
    identity = offline("Alicia")
    with closing(Backend("lobby")) as backend:
        port = addresses(1)[0]
        services = f"""  database = {{backend="sqlite", file="standalone.db", permissions=false}},
  service_groups = {{arena={{instances=0, port_range={{{port}, {port}}},
      command={{"unused"}}, directory="games/{{name}}"}}}},
  listeners ="""
        target = COUNTER + source(nodes, 97).replace('require("initial_" .. rift.peer)', "false")
        target = target.replace(":25566", f":{backend.port}").replace("  listeners =", services)
        target = target.replace("configuration = true", "configuration = true, permissions = true")
        before = target.split("  cluster = {")[0] + "  storage = {database = true},\n}\n"
        node.start(before.replace("permissions=false", "permissions=true"))
        node.command(f"perms user {identity} permission set migrated.grant")
        assert node.command("plugins run counter increment") == "count/1"
        assert node.command("plugins run counter put") == "written"
        node.command("create arena")
        node.command("remove arena")
        node.command("create arena")
        node.command("group mode arena dev")
        node.command("group stop arena")
        with closing(Player(node.game, "Alicia", 767)) as player:
            assert player.kicked is None and player.where() == "lobby"
            node.command("language Alicia es_MX")
        await eventually(lambda: directory(node), lambda rows: rows and not rows[0]["online"])
        node.stop()
        node.config.write_text(target)
        invoke(node, "cluster", "init", node.config)
        db.rename(node.root / "original.db")
        launch(node)
        await ready(node)
        await applied(nodes, target, 97)
        assert node.command(f"perms check {identity} migrated.grant").endswith(" = true")
        assert node.command("plugins run counter get") == "count/1"
        assert node.command("plugins run counter size") == "size/65536"
        row, = directory(node)
        assert row["name"] == "Alicia" and row["language"] == "es_MX", row
        group, = node.command("groups")["groups"]
        assert group["mode"] == "dev" and not group["enabled"] and group["instances"] == 1, group
        assert any(row["name"] == "arena-2" and row["instance_id"] == 2 for row in node.command("servers")["servers"])
    print("ok: SQLite history, grants, managed registrations and Lua storage migrate to a fresh database", flush=True)


async def staged_capacity(nodes):
    node, = nodes
    port = free_range(2)
    original = source(nodes, 123).replace("  limits =", f"""
  service_groups = {{arena={{instances=2, port_range={{{port}, {port + 1}}},
                           reservation_mb=8, command={{"unused"}}}}}},
  limits =""")

    def capacity(setting):
        return original.replace("configuration = true,",
                                f"configuration = true, services={{capacity={{{setting}}}}},")

    by_count = capacity("max_instances=1")
    by_memory = capacity("memory_mb=8")
    start(nodes, original)
    await ready(node)
    await applied(nodes, original, 123)
    for candidate in (by_count, by_memory):
        for error in (http(node, "config/validate", "POST", candidate.encode(), status=400),
                      edit(node, candidate, 400)):
            assert "cluster.services.capacity" in str(error), error
        await applied(nodes, original, 123)

    # Charge actual registrations, even though the initial count stays at
    # two. A staged limit applies to new admissions before the next boot.
    node.command("remove arena-2")
    assert edit(node, by_count, 202)["pending_restart"]
    node.command("create arena", ok=False)
    # A rejected hand edit parses an unbounded host first. It must leave
    # the previous staged capacity in force.
    node.config.write_text(original.replace("max_players = 123", "max_players = 0"))
    http(node, "reload", "POST", b"", status=400)
    node.command("create arena", ok=False)
    node.config.write_text(original)
    assert http(node, "reload", "POST", b"", status=202)["pending_restart"]
    node.command("create arena")
    node.command("remove arena-4")
    node.config.write_text(by_memory)
    assert http(node, "reload", "POST", b"", status=202)["pending_restart"]
    node.command("create arena", ok=False)
    node.stop()
    launch(node)
    await ready(node)
    await applied(nodes, by_memory, 123)
    assert node.command("groups")["groups"][0]["instances"] == 1
    # A staged increase does not grant resources before restart.
    assert edit(node, original, 202)["pending_restart"]
    node.command("create arena", ok=False)
    node.stop()
    launch(node)
    await ready(node)
    await applied(nodes, original, 123)
    node.command("create arena")
    assert node.command("groups")["groups"][0]["instances"] == 2
    print("ok: staged host budgets protect current and future registrations across rolling restarts", flush=True)


async def durable_bootstrap(nodes):
    node, = nodes
    node.env["RIFT_PEER"] = node.name
    state = node.root / f"state-{node.name}"
    state.mkdir()
    text = source(nodes, 92).replace('require("initial_" .. rift.peer)', "true")
    address = node.root / "lua" / "address.lua"
    address.parent.mkdir()
    address.write_text(f'return "{HOST}:25566"')
    text = text.replace(f'"{HOST}:25566"', 'require("address")')
    node.start(text)
    await ready(node)
    await applied(nodes, text, 92)
    node.command("cluster set message original")
    await eventually(lambda: node.command("cluster get message"), lambda c: c["value"] == "original")
    node.stop()
    # Unchanged main bytes are insufficient if a shared import has changed.
    address.write_text(f'return "{HOST}:25567"')
    mismatch = invoke(node, "--config", node.config, success=False)
    assert b"shared configuration differs" in mismatch.stderr and b"listening on" not in mismatch.stderr
    assert node.config.read_text() == text
    address.write_text(f'return "{HOST}:25566"')
    node.config.unlink()
    launch(node)
    await ready(node)
    await applied(nodes, text, 92)
    assert node.command("cluster get message")["value"] == "original"
    node.stop()
    shutil.move(state, node.root / "old-state")
    state.mkdir()
    invoke(node, "--config", node.config, success=False)
    assert not list(state.iterdir())
    print("ok: a permanent bootstrap flag reopens an existing voter and refuses a missing checkpoint", flush=True)


async def offline_listener(nodes):
    a, b, c = nodes
    before = source(nodes, 173)
    start(nodes, before)
    for node in nodes:
        await ready(node)
    await applied(nodes, before, 173)
    new_a, new_c = addresses(2)
    c.stop()
    for node in (a, b):
        await eventually(lambda: node.command("cluster"),
                         lambda s: s["state"]["ready"] and s["state"]["leader"] != c.name and
                         not next(p for p in s["peers"] if p["name"] == c.name)["connected"])
    after = source(nodes, 273).replace(f"game = {a.game},", f"game = {new_a},").replace(
        f"game = {c.game},", f"game = {new_c},")
    assert edit(b, after, 202)["pending_restart"]
    for node in (a, b):
        await eventually(lambda: node.command("cluster configuration"),
                         lambda s: s["pending_restart"] and s["revision"] == fingerprint(after))
    b.stop()
    await eventually(lambda: a.command("cluster"), lambda s: not s["state"]["ready"])
    a.stop()
    # Charlie missed the new deployment and now has only an old launch
    # copy. Keep the old socket unavailable through its first catch-up.
    c.config.unlink()
    with socket.socket() as blocked:
        blocked.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocked.bind((HOST, c.game))
        blocked.listen()
        launch(c)
        assert not c.command("cluster")["state"]["ready"] and not port_open(new_c)
        launch(b)
        for node in (b, c):
            await eventually(lambda: node.command("cluster"), lambda s: s["state"]["ready"])
        await applied([b, c], after, 273)
        assert port_open(new_c) and not c.command("cluster configuration")["pending_restart"]
        launch(a)
        await ready(a)
        await applied(nodes, after, 273)
        assert port_open(new_a)
    print("ok: after a full outage a voter catches up before binding its changed game listener", flush=True)


if __name__ == "__main__":
    binary = binary_argument()
    for case, names in ((rolling, ["alpha", "bravo", "charlie"]), (enrollment, ["alpha", "bravo"]),
                        (initialize, ["alpha"]), (initialize_memory, ["alpha"]), (initialize_sql, ["alpha"]),
                        (durable_bootstrap, ["alpha"]),
                        (staged_capacity, ["alpha"]),
                        (offline_listener, ["alpha", "bravo", "charlie"])):
        with network(binary, names) as peers:
            try:
                asyncio.run(case(peers))
            except BaseException:
                for peer in peers:
                    if peer.log.exists():
                        print(peer.name, peer.log.read_text()[-2400:])
                raise
