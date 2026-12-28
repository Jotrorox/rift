#!/usr/bin/env python3
"""Exercise fleet controls with local child processes and authenticated game peers.

    python tests/managed_fleet.py --binary ./rift
"""
from contextlib import closing
from hashlib import sha256
from ipaddress import ip_address
import asyncio
import json
import os
from shutil import copytree
import sys
import time

import instance_logins
from bus_gyr import binary_argument, HOST, network, publish, service as bus_service
from cluster_streams import converge
from managed_groups import configs, group, operation, run, wait_count, wait_for_slots
from managed_gyr import command, free_range
from managed_peers import crash, high_slots, login, membership, online, rejected, server, service, state, until
from proxy import offline


def hosts(node):
    return {entry["name"]: entry for entry in node.command("nodes")["nodes"]}


def schedule(node, peer, action, result):
    node.command(f"node {action} {peer}")
    return until(lambda: hosts(node)[peer], lambda h: h["schedule"] == result and h["schedule_result"] == "accepted")


def moved(node, name, target, phase="completed"):
    def finished(m):
        return m and m["name"] == name and m["to"] == target and m["phase"] == phase
    return until(lambda: node.command("nodes")["migration"], finished, timeout=30)


def disconnected(node, name):
    until(lambda: node.command("cluster")["peers"],
          lambda peers: any(p["name"] == name and not p["connected"] for p in peers), timeout=20)


def ready(nodes):
    # Admin and remote discovery are available before local startup and
    # keeper claims finish. Lifecycle requests require a ready controller.
    for node in nodes:
        until(lambda: node.command("status"), lambda status: status["admission"] != "startup")


def lifecycle(binary):
    if sys.platform not in ("darwin", "linux"):
        return
    with network(binary, ["solo"]) as (node,):
        port = free_range(3)
        for seed in ("original", "replacement"):
            (node.root / seed).mkdir()
            (node.root / seed / "source").write_text(seed)
        source = f"""
return {{
  listeners={{play='{HOST}:{node.game}'}}, admin={{listen='{HOST}:{node.admin}'}},
  routes={{play='build'}}, backends={{}}, managed_state='state.json',
  permissions={{users={{['{offline("Builder").hex}']={{permissions={{['rift.group.build.dev']=true}}}}}}}},
  templates={{seed={{directory='original'}}}},
  service_groups={{build={{
    template='seed', storage='disposable', keep_running=true, keep_timeout_ms=7000,
    port_range={{{port},{port + 1}}}, {command()},
    scaling={{min_instances=1,capacity_per_instance=1,cooldown_ms=80}}
  }}, save={{
    template='seed', autostart=true, keep_running=true, keep_timeout_ms=7000,
    port_range={{{port + 2},{port + 2}}}, {command()}
  }}}}
}}
"""
        for ms, valid in ((999, False), (1000, True), (86400000, True), (86400001, False)):
            node.check(source.replace("keep_timeout_ms=7000", f"keep_timeout_ms={ms}"), valid)
        node.start(source)
        ready([node])
        first = state(node, "running", "build")["pid"]
        other = state(node, "running", "save")["pid"]
        node.command("group mode build invalid", ok=False)
        node.command("group mode build dev")
        rejected(node, "Guest", "build")
        with closing(login(node, "Builder", "build")) as player:
            assert player.where() == "build"
        changed = source.replace("min_instances=1", "min_instances=2").replace("directory='original'", "directory='replacement'")
        node.config.write_text(changed)
        node.command("reload")
        time.sleep(.4)
        assert group(node)["mode"] == "dev" and group(node)["instances"] == 1
        assert state(node, "running", "build")["pid"] == first
        node.command("shutdown")
        assert node.process.wait(timeout=8) == 0
        node.stop()
        node.start(changed)
        ready([node])
        assert group(node)["mode"] == "dev"
        assert state(node, "running", "build")["pid"] == first
        assert state(node, "running", "save")["pid"] == other
        assert server(node, "build")["reattached"] and server(node, "save")["reattached"]
        node.command("group mode build active")
        wait_count(node, 2)
        last = state(node, "running", "build-2")["pid"]
        assert (node.root / "servers/build/source").read_text() == "original"
        assert (node.root / "servers/build-2/source").read_text() == "replacement"
        node.command("shutdown all")
        assert node.process.wait(timeout=8) == 0
        for name, pid in (("build", first), ("save", other), ("build-2", last)):
            assert (node.root / "servers" / name / "stopped").read_text() == str(pid)
        node.stop()
        state_file = node.root / "state.json"
        saved = json.loads(state_file.read_text())
        state_file.write_text(json.dumps(dict(saved, schedule="active")))
        node.check(changed, False)
        saved["slots"][0]["dev"] = "off"
        state_file.write_text(json.dumps(saved))
        node.check(changed, False)
    print("ok group dev gate and scaling freeze, live recipe, disposable and persistent reattachment and shutdown all", flush=True)


def maintenance(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    cfg = configs(nodes, first, lobby)
    for n in nodes:
        cfg[n] = cfg[n].replace("template='game',", "template='game',storage='disposable',")
        n.start(cfg[n])
    ready(nodes)
    wait_for_slots(alpha, "inactive")
    bravo.command("node drain charlie", ok=False)
    alpha.command("warm missing", ok=False)
    alpha.command("warm game")
    until(lambda: hosts(alpha), lambda h: len(h) == 2 and all(
        item["templates"] == [{"name": "game", "cache": "ready"}] for item in h.values()))
    schedule(alpha, "bravo", "cordon", "cordoned")
    alpha.command("create arena bravo", ok=False)
    alpha.command("create arena")
    operation(alpha, "arena-2", "create")
    online(alpha, "sleeping", "arena-2")
    schedule(alpha, "bravo", "uncordon", "active")
    alpha.command("group mode arena dev")
    for n in nodes:
        until(lambda: group(n), lambda g: g["mode"] == "dev")
    rejected(alpha, "Guest", "arena-2")
    alpha.command("group mode arena active")
    for n in nodes:
        until(lambda: group(n), lambda g: g["mode"] == "active")
    with closing(login(alpha, "Member", "arena-2")) as player:
        assert player.where() == "arena-2"
        report = schedule(alpha, "charlie", "drain", "draining")
        assert not report["drained"]
        online(alpha, "blocked", "arena-2")
        rejected(alpha, "Later", "arena-2")
        assert player.where() == "arena-2"
    until(lambda: hosts(alpha)["charlie"], lambda h: h["drained"])
    assert not (alpha.root / "charlie/arena-2").exists()
    charlie.stop()
    disconnected(alpha, "charlie")
    until(lambda: hosts(alpha)["charlie"], lambda h: h["state"] == "offline")
    charlie.start(cfg[charlie])
    until(lambda: hosts(alpha)["charlie"], lambda h: h["state"] == "online" and h["schedule"] == "draining")
    schedule(alpha, "charlie", "uncordon", "active")
    print("ok distributed warming, dev mode, cordon, draining occupied disposable groups, durable schedule", flush=True)


def launch(node, host, name):
    node.command("create arena " + host)
    operation(node, name, "create")
    online(node, "sleeping", name)
    node.command("start " + name)
    operation(node, name, "start")
    online(node, "running", name)


def cluster_setup(nodes, first, lobby, *, backups=False, slow_stop=False, keep=False, local_env=False):
    cfg = configs(nodes, first, lobby, shared=True,
                  budgets={"bravo": "max_instances=2,memory_mb=2048", "charlie": "max_instances=2,memory_mb=2048"})
    for n in nodes:
        cfg[n] = cfg[n].replace("['arena-2']='arena-2'", "['arena-2']='arena-2',['arena-3']='arena-3'")
        if backups:
            cfg[n] = cfg[n].replace("managed_state=", f"backups={{directory='backups-{n.name}'}}, managed_state=")
        if keep:
            cfg[n] = cfg[n].replace("template='game',", "template='game',keep_running=true,keep_timeout_ms=30000,")
        if backups or keep:
            cfg[n] = high_slots(cfg[n])
        if local_env:
            n.env["LOBBY_REGION"] = n.name
            cfg[n] = cfg[n].replace(command(), "inherit_env={'PATH','SystemRoot','LOBBY_REGION'}," + command("inherit-owner"))
        if slow_stop:
            cfg[n] = cfg[n].replace(command(), command("stubborn").replace("stop_timeout_ms=400", "stop_timeout_ms=1900"))
        n.start(cfg[n])
    ready(nodes)
    wait_for_slots(nodes[0], "inactive")
    return {n: cfg[n].replace("bootstrap=true,", "") for n in nodes}


def stamp(path, mode, nanoseconds):
    if os.name == "posix":
        path.chmod(mode)
    os.utime(path, ns=(nanoseconds, nanoseconds))
    return path.stat().st_mtime_ns


def verify_stamp(path, mode, modified):
    info = path.stat()
    if os.name == "posix":
        assert info.st_mode & 0o7777 == mode, (path, oct(info.st_mode))
    assert info.st_mtime_ns == modified, (path, info.st_mtime_ns, modified)


def relocation(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    cfg = cluster_setup(nodes, first, lobby, local_env=True)
    launch(alpha, "bravo", "arena")
    launch(alpha, "bravo", "arena-3")
    plan = alpha.command("node plan --spread 0")
    # The plan considers measured pressure as well as configured usage.
    # These peers share a machine so physical usage can dominate both.
    reports = {h["name"]: h for h in plan["nodes"]}
    assert reports["bravo"]["memory_used_percent"] >= 50, plan
    if all(h["memory_available_mb"] is None for h in reports.values()):
        assert len(plan["moves"]) == 1 and plan["spread_percent"] == 50 and plan["planned_spread_percent"] == 0, plan
    if plan["moves"]:
        assert len(plan["moves"]) == 1
        assert (plan["moves"][0]["from"], plan["moves"][0]["to"]) == ("bravo", "charlie")
        assert plan["planned_spread_percent"] < plan["spread_percent"], plan
    alpha.command("node plan --spread 101", ok=False)
    source = alpha.root / "bravo/arena-3"
    target = alpha.root / "charlie/arena-3"
    (source / "world").mkdir()
    data = os.urandom(1408000)
    (source / "world/data").write_bytes(data)
    (source / "world/empty").touch()
    (source / "start.sh").write_bytes(b"fixture")
    (source / "world/nested").mkdir()
    (source / "world/nested/start.sh").write_bytes(b"fixture")
    # Identical bytes use the chunk cache, but their metadata is independent.
    # Stamp directories last so the child's creation cannot reset their time.
    attributes = {
        "start.sh": 0o750,
        "world/nested/start.sh": 0o640,
        "world/empty": 0o400,
        "world/data": 0o600,
        "world/nested": 0o711,
        "world": 0o750,
    }
    times = {path: stamp(source / path, mode, 1_000_000_000_123_456_700 + index * 1900)
             for index, (path, mode) in enumerate(attributes.items())}
    if os.name == "posix":
        (source / "start.sh").chmod(0o6750)
    alpha.command("move arena-3 charlie --keep-source --no-copy", ok=False)
    alpha.command("restore arena-3 unknown --node charlie", ok=False)
    schedule(alpha, "charlie", "cordon", "cordoned")
    alpha.command("move arena-3 charlie", ok=False)
    schedule(alpha, "charlie", "uncordon", "active")
    with closing(login(alpha, "Before", "arena-3")) as player:
        assert player.where() == "arena-3"
        alpha.command("move arena-3 charlie", ok=False)
    until(lambda: service(alpha, "arena-3"), lambda s: s["owner_reservations"] == 0)
    alpha.command("move arena-3 charlie")
    result = moved(alpha, "arena-3", "charlie")
    assert result["copied"] >= len(data), result
    assert result["total_files"] == result["files"] and result["total_files"] > 0
    assert result["total_bytes"] == result["copied"] + result["reused_bytes"]
    assert result["address"] == f"{HOST}:{result['port']}"
    assert online(alpha, "running", "arena-3")["owner"] == "charlie"
    assert (target / "world/data").read_bytes() == data
    for path, mode in attributes.items():
        if os.name == "posix" or (target / path).is_file():
            verify_stamp(target / path, mode, times[path])
    assert (target / "world/empty").read_bytes() == b""
    assert (target / "world/nested/start.sh").read_bytes() == (target / "start.sh").read_bytes() == b"fixture"
    assert f"server-port={result['port']}" in (target / "server.properties").read_text()
    until(lambda: alpha.command("nodes")["migration"], lambda m: m["source_cleanup"] == "removed")
    assert not source.exists()
    with closing(login(alpha, "After", "arena-3")) as player:
        assert player.where() == "arena-3"
    for n in nodes:
        n.command("reload")
    for n in nodes:
        n.stop()
        n.start(cfg[n])
    assert online(alpha, "sleeping", "arena-3")["owner"] == "charlie"
    assert (target / "world/data").read_bytes() == data
    print("ok planning, occupied move refusal, verified cross-peer migration, modes, mtimes, endpoint rebind and restart", flush=True)


def lost_host(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    keep = sys.platform in ("darwin", "linux")
    cfg = cluster_setup(nodes, first, lobby, keep=keep)
    launch(alpha, "bravo", "arena")
    pid = state(bravo, "running", "arena")["pid"]
    original = alpha.root / "bravo/arena"
    (original / "level.dat").write_bytes(b"persistent contents")
    if keep:
        bravo.command("shutdown")
        assert bravo.process.wait(timeout=8) == 0
    bravo.stop()
    disconnected(alpha, "bravo")
    online(alpha, "unreachable", "arena")
    # Service expiry can precede a new election when bravo was leader.
    until(lambda: alpha.command("cluster")["state"],
          lambda row: row["ready"] and row["leader"] in (alpha.name, charlie.name), timeout=20)
    alpha.command("move arena charlie", ok=False)
    alpha.command("move arena charlie --no-copy")
    failure = moved(alpha, "arena", "charlie", "failed")
    assert "missing" in failure["error"], failure
    assert service(alpha, "arena")["owner"] == "bravo"
    online(alpha, "inactive", "arena-2")
    if keep:
        assert not (original / "stopped").exists()
    target = alpha.root / "charlie/arena"
    copytree(original, target)
    alpha.command("move arena charlie --no-copy")
    moved(alpha, "arena", "charlie")
    assert online(alpha, "sleeping", "arena")["owner"] == "charlie"
    bravo.start(cfg[bravo])
    assert online(bravo, "sleeping", "arena")["owner"] == "charlie"
    if keep:
        # Remote service discovery can finish before the local controller
        # contacts its old keeper. It must stop well before its 30 s lease.
        session = original.with_name("arena.rift-keeper") / "session"
        until(lambda: (original / "stopped").is_file() and not session.exists(), bool, timeout=5)
        assert (original / "stopped").read_text() == str(pid)
    assert (target / "level.dat").read_bytes() == (original / "level.dat").read_bytes()
    print("ok explicit recovery of an externally restored world after host loss, rejoining host fenced", flush=True)


def cancel(nodes, first, lobby):
    alpha, bravo, _ = nodes
    cluster_setup(nodes, first, lobby, slow_stop=True)
    launch(alpha, "bravo", "arena")
    original = alpha.root / "bravo/arena"
    (original / "level.dat").write_text("intact")
    alpha.command("move arena charlie")
    moved(alpha, "arena", "charlie", "stopping")
    until(lambda: server(bravo, "arena"), lambda s: s["state"] == "stopping")
    alpha.command("start arena", ok=False)
    alpha.command("move arena --cancel")
    moved(alpha, "arena", "charlie", "cancelled")
    assert online(alpha, "running", "arena")["owner"] == "bravo"
    assert (original / "level.dat").read_text() == "intact"
    alpha.command("move arena --cancel", ok=False)
    print("ok cancellation releases the source fence and restarts the previous instance", flush=True)


def reused_endpoint(nodes, first, lobby):
    alpha, bravo, _ = nodes
    budgets = {host: "max_instances=1,memory_mb=512" for host in ("bravo", "charlie")}
    cfg = configs(nodes, first, lobby, policy="instances=1", shared=True, budgets=budgets)
    for node in nodes:
        cfg[node] = high_slots(cfg[node])
        node.start(cfg[node])
    ready(nodes)
    online(alpha, "inactive", "arena-2")
    online(alpha, "sleeping", "arena")
    alpha.command("start arena")
    online(alpha, "running", "arena")
    alpha.command("move arena charlie")
    moved(alpha, "arena", "charlie")
    online(alpha, "running", "arena")
    online(alpha, "inactive", "arena-2")
    alpha.command("create arena bravo")
    operation(alpha, "arena-2", "create")
    online(alpha, "sleeping", "arena-2")
    alpha.command("group mode arena dev")
    until(lambda: group(bravo), lambda g: g["mode"] == "dev")
    bravo.stop()
    disconnected(alpha, "bravo")
    online(alpha, "unreachable", "arena-2")
    bravo.start(cfg[bravo].replace("bootstrap=true,", ""))
    assert online(alpha, "sleeping", "arena-2")["owner"] == "bravo"
    assert online(alpha, "running", "arena")["owner"] == "charlie"
    assert group(bravo)["mode"] == "dev"
    assert hosts(alpha)["bravo"]["instances"] == 1
    print("ok reusing a moved game's endpoint preserves the host budget and group mode after restart", flush=True)


def resumed(nodes, first, lobby):
    alpha, _, _ = nodes
    cluster_setup(nodes, first, lobby)
    launch(alpha, "bravo", "arena")
    original = alpha.root / "bravo/arena"
    target = alpha.root / "charlie/arena"
    cache = target.parent / ".rift-move-arena"
    data = os.urandom(8 * 1024 * 1024)
    (original / "level.dat").write_bytes(data)
    alpha.command("move arena charlie")
    first_chunk = sha256(data[:512 * 1024]).hexdigest()
    until(lambda: (cache / first_chunk).is_file(), bool)
    alpha.command("move arena --cancel")
    moved(alpha, "arena", "charlie", "cancelled")
    online(alpha, "running", "arena")
    online(alpha, "inactive", "arena-2")
    assert (original / "level.dat").read_bytes() == data
    modified = stamp(original / "level.dat", 0o640, 1_050_000_000_000_000_000)
    alpha.command("move arena charlie")
    status = moved(alpha, "arena", "charlie")
    assert status["reused_bytes"] > 0, status
    assert (target / "level.dat").read_bytes() == data
    verify_stamp(target / "level.dat", 0o640, modified)
    print("ok cancelled transfer resumed with verified cached data", flush=True)


def interrupted_controller(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    cfg = cluster_setup(nodes, first, lobby)
    launch(alpha, "bravo", "arena")
    target = alpha.root / "charlie/arena"
    data = os.urandom(8 * 1024 * 1024)
    (alpha.root / "bravo/arena/level.dat").write_bytes(data)
    alpha.command("move arena charlie")
    first_chunk = sha256(data[:512 * 1024]).hexdigest()
    until(lambda: (target.parent / ".rift-move-arena" / first_chunk).is_file(), bool)
    crash(alpha)
    moved(bravo, "arena", "charlie")
    state(charlie, "running", "arena")
    alpha.start(cfg[alpha])
    assert online(alpha, "running", "arena")["owner"] == "charlie"
    assert (target / "level.dat").read_bytes() == data
    print("ok transfer survived initiating controller loss and rejoin", flush=True)


def restored(nodes, first, lobby, push=False):
    alpha, bravo, _ = nodes
    cluster_setup(nodes, first, lobby, backups=True)
    launch(alpha, "bravo", "arena")
    original = alpha.root / "bravo/arena"
    (original / "level.dat").write_bytes(b"saved contents")
    bravo.command("stop arena")
    state(bravo, "stopped", "arena")
    bravo.command("backup arena")
    status = until(lambda: bravo.command("backups arena")["servers"][0], lambda s: bool(s["snapshots"]))
    if push:
        manifest = status["snapshots"][0]["id"] + ".rfb"
        until(lambda: (alpha.root / "backups-alpha/arena" / manifest).is_file(), bool, timeout=20)
    bravo.stop()
    disconnected(alpha, "bravo")
    online(alpha, "unreachable", "arena")
    if push:
        alpha.command("restore arena latest --from-here --node charlie")
    else:
        copytree(alpha.root / "backups-bravo/arena", alpha.root / "backups-charlie/arena")
        alpha.command("restore arena latest --node charlie")
    moved(alpha, "arena", "charlie")
    assert online(alpha, "sleeping", "arena")["owner"] == "charlie"
    assert (alpha.root / "charlie/arena/level.dat").read_bytes() == b"saved contents"
    print("ok snapshot recovery from " + ("controller mirror" if push else "destination repository") +
          " on a replacement host without the source", flush=True)


def controller_copy(nodes, first, lobby):
    restored(nodes, first, lobby, push=True)


def failover_login(nodes, first, lobby):
    if sys.platform not in ("darwin", "linux"):
        return
    alpha, bravo, _ = nodes
    cfg = configs(nodes, first, lobby, shared=True, policy="instances=1")
    grants = "delegated={arena={preset='backend',publish={'game.login'},subscribe={'game.login'}}}"
    for node in nodes:
        policy = grants if node is alpha else f"failover={{'{HOST}:{alpha.bus}'}}"
        broker = f"""
        messaging={{listen='{HOST}:{node.bus}',certificate='{node.name}.pem',private_key='{node.name}.key',
                   ca='ca.pem',principals={{{{name='plugin',token_env='RIFT_TEST_BUS',publish={{'game.>'}}}}}},
                   {policy}}},
        """
        launch = instance_logins.launch(node) + ",keep_running=true,keep_timeout_ms=15000"
        cfg[node] = high_slots(cfg[node]).replace(command(), launch).replace("listeners={", broker + "listeners={")
    # A peer that can launch the game cannot override its instance grants.
    bravo.check(cfg[bravo].replace("failover={", grants + ",failover={"), False)
    for node in nodes:
        node.start(cfg[node])
    ready(nodes)
    assert [node.command("cluster")["slot"] for node in nodes] == [253, 254, 255]
    asyncio.run(migrate_login(nodes, cfg))
    print("ok failover login across migration, owner outage and keeper reattachment in slots 253–255", flush=True)


async def migrate_login(nodes, cfg):
    alpha, bravo, charlie = nodes
    old = await instance_logins.identity(bravo, "arena", "arena", alternates=(alpha,))
    online(alpha, "running", "arena")
    alpha.env["INSTANCE"] = old["RIFT_BUS_TOKEN"]
    async with alpha.client("INSTANCE") as client:
        assert (await bus_service(client, "rift.server.state", {"state": "playing"}))["state"] == "playing"
        alpha.command("move arena charlie")
        await asyncio.wait_for(client.wait_closed(), 8)
    moved(alpha, "arena", "charlie")
    new = await instance_logins.identity(charlie, "arena", "arena", before=old, alternates=(alpha,))
    assert online(alpha, "running", "arena")["owner"] == "charlie"
    for node in nodes:
        await instance_logins.refused(node, old)
    alpha.env["INSTANCE"] = new["RIFT_BUS_TOKEN"]
    async with alpha.client("INSTANCE", idle_timeout=20) as client:
        assert (await bus_service(client, "rift.server.state", {"state": "idle"}))["state"] == "idle"
        charlie.stop()
        await converge([alpha, bravo])
        online(alpha, "unreachable", "arena")
        await publish(client, "game.login", b"kept")
    await instance_logins.refused(alpha, old)
    async with alpha.client("INSTANCE") as fresh:
        await publish(fresh, "game.login", b"reconnected")
    charlie.start(cfg[charlie].replace("bootstrap=true,", ""))
    assert online(alpha, "running", "arena")["owner"] == "charlie"
    same = await instance_logins.identity(charlie, "arena", "arena", alternates=(alpha,), reattached=True)
    assert same == new
    for node in (alpha, charlie):
        node.env["INSTANCE"] = new["RIFT_BUS_TOKEN"]
        async with node.client("INSTANCE") as client:
            revision = await bus_service(client, "rift.perms.revision")
            hello = {"server": "arena", "revision": revision, "client_version": "fleet/255"}
            await bus_service(client, "rift.perms.hello", dict(hello, server="arena-2"), ok=False)
            reply = await bus_service(client, "rift.perms.hello", hello)
            assert reply["revision"] == revision and "fleet/255" in node.command("perms backends")
            permission = {"node": "arena.build", "default": "op", "plugin": "sample"}
            reply = await bus_service(client, "rift.perms.register", {"permissions": [permission]})
            assert reply["registered"] == 1 and "arena.build" in node.command("perms registered")
    # Retire the reattached game. Its replacement keeps the same owner,
    # configuration slot and endpoint but has a different login and name.
    async with alpha.client("INSTANCE", idle_timeout=20) as client:
        charlie.command("remove arena")
        await asyncio.wait_for(client.wait_closed(), 6)
    await instance_logins.refused(alpha, new)
    online(alpha, "inactive", "arena")
    until(lambda: (charlie.root / "charlie/arena.rift-keeper/session").exists(), lambda live: not live)
    charlie.command("create arena charlie")
    replacement = await instance_logins.identity(charlie, "arena-5", "arena", before=same, alternates=(alpha,))
    online(alpha, "running", "arena")
    assert server(alpha, "arena-5")["instance_id"] == 5
    await instance_logins.refused(alpha, new)
    alpha.env["INSTANCE"] = replacement["RIFT_BUS_TOKEN"]
    async with alpha.client("INSTANCE") as client:
        await publish(client, "game.login", b"generation five")
    charlie.command("shutdown all")
    assert charlie.process.wait(timeout=8) == 0


def named(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    # Give a named game one immutable port and two distinct loopback IPs.
    # The fixture does not need a Minecraft client for this ownership test.
    for node in nodes:
        launch_line = controllers = ""
        if node is not alpha:
            controllers = "groups={save={controllers={'alpha'}}}"
            address = HOST if node is bravo else "::1"
            family = "AF_INET" if node is bravo else "AF_INET6"
            script = (f"import socket,sys; s=socket.socket(socket.{family}); "
                      f"s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('{address}',{first})); "
                      "s.listen(128); sys.stdin.readline()")
            launch_line = (f"directory='{node.name}/save',template='seed',stop_timeout_ms=500,"
                           f"command={{{json.dumps(sys.executable)},'-c',{json.dumps(script)}}},")
        seed = node.root / "seed"
        seed.mkdir(exist_ok=True)
        (seed / "level.dat").write_text("first")
        storage = f"storage_path='state-{node.name}',bootstrap=true,"
        (node.root / f"state-{node.name}").mkdir()
        source = f"""
return {{
  listeners={{play='{HOST}:{node.game}'}}, admin={{listen='{HOST}:{node.admin}'}},
  backends={{save='{HOST}:{first}'}}, routes={{play='save'}},
  templates={{seed={{directory='seed'}}}},
  managed_servers={{save={{{launch_line} hosts={{{{peer='bravo',address='{HOST}'}},{{peer='charlie',address='::1'}}}}}}}},
  {membership(node, nodes, controllers, storage)}
}}
"""
        if node is alpha:
            delegated = f"""messaging={{listen='{HOST}:{node.bus}',certificate='{node.name}.pem',
                private_key='{node.name}.key',delegated={{save={{preset='backend'}}}}}},"""
            source = source.replace("listeners={", delegated + "listeners={")
        node.start(source)
    ready(nodes)
    online(alpha, "sleeping", "save")
    alpha.command("start save")
    online(alpha, "running", "save")
    source = alpha.root / "bravo/save/level.dat"
    source.write_text("updated")
    alpha.command("move save charlie --keep-source")
    result = moved(alpha, "save", "charlie")
    assert result["source_cleanup"] == "kept" and result["configured_node"] == "bravo"
    assert result["group"] is None and result["storage"] is None
    assert online(alpha, "running", "save")["owner"] == "charlie"
    assert server(alpha, "save")["configured_node"] == "bravo"
    assert source.read_text() == (alpha.root / "charlie/save/level.dat").read_text() == "updated"
    address, port = server(alpha, "save")["address"].rsplit(":", 1)
    assert ip_address(address.strip("[]")) == ip_address("::1") and int(port) == first
    (alpha.root / "charlie/save/level.dat").write_text("newest")
    # Placement commits before the old owner's next service report.
    # Wait until it advertises the free slot before moving back.
    until(lambda: hosts(alpha)["bravo"], lambda row: row["state"] == "online" and
          row["can_control"] and row["instances"] == 0)
    alpha.command("move save bravo")
    back = moved(alpha, "save", "bravo")
    assert back["configured_node"] == "bravo" and back["port"] == first
    assert online(alpha, "running", "save")["owner"] == "bravo"
    assert source.read_text() == "newest"
    print("ok named game keeps its port and moves home with the newest data after --keep-source", flush=True)


def main():
    binary = binary_argument()
    lifecycle(binary)
    for case in (maintenance, relocation, cancel, resumed, interrupted_controller, reused_endpoint,
                 lost_host, restored, controller_copy, named, failover_login):
        run(binary, case)


if __name__ == "__main__":
    main()
