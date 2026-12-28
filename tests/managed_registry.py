#!/usr/bin/env python3
"""Exercise durable managed identities and portable recovery with real peers."""
from contextlib import ExitStack, closing, suppress
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import tempfile
import time

from bus_gyr import binary_argument, HOST, network
from cluster_configuration import edit
from managed_fleet import hosts, moved, schedule
from managed_groups import configs, group, operation, wait_count, wait_for_slots
from managed_gyr import Proxy, await_condition, command, free_range, wait_job
from managed_peers import online, server, service, state, until
from minecraft import concurrent_action
from proxy import Backend


def identities(binary, root):
    base = free_range(3)
    (root / "seed").mkdir()
    (root / "seed/marker").write_text("new")
    spec = f"""templates={{game={{directory="seed"}}}}, backups={{directory="snapshots"}},
        service_groups={{arena={{instances=0,port_range={{{base + 2},{base + 2}}},
            template="game",directory="worlds/{{name}}",{command()} }}}}"""
    proxy = Proxy(binary, root, base, "", "arena", spec)
    proxy.check()
    saved = root / "rift.lua.managed.json"
    assert not saved.exists()
    with proxy.running():
        proxy.request("create arena")
        proxy.request("start arena")
        original = proxy.wait("arena", "running")
        assert original["slot"] == "arena" and original["instance_id"] == 1
        proxy.request("stop arena")
        proxy.wait("arena", "stopped")
        (root / "worlds/arena/marker").write_text("old")
        proxy.request("backup arena")
        snapshots = wait_job(proxy, "arena")["snapshots"]
        assert len(snapshots) == 1
        proxy.request("remove arena")
    assert not json.loads(saved.read_text())["slots"][0]["active"]
    with proxy.running():
        assert not proxy.request()["servers"]
        proxy.request("create arena")
        replacement, = proxy.request()["servers"]
        assert replacement["name"] == "arena-2" and replacement["instance_id"] == 2
        assert replacement["slot"] == original["slot"]
        proxy.request("stop arena", success=False)
        proxy.request("reload")
        proxy.request("start arena-2")
        proxy.wait("arena-2", "running")
        assert (root / "worlds/arena-2/marker").read_text() == "new"
        assert (root / "worlds/arena/marker").read_text() == "old"
        assert proxy.request("backups arena-2")["servers"][0]["snapshots"] == []
        assert proxy.request("backups arena")["servers"][0]["snapshots"] == snapshots
        proxy.request("stop arena-2")
        proxy.wait("arena-2", "stopped")
    with proxy.running():
        current = proxy.state("arena-2")
        assert current["instance_id"] == 2 and not current["automatic_enabled"]
        proxy.request("remove arena-2")
        proxy.request("create arena")
        assert proxy.state("arena-3")["instance_id"] == 3
    data = json.loads(saved.read_text())
    data["slots"][0]["instance_id"] = 1
    saved.write_text(json.dumps(data))
    proxy.check(False)
    print("ok managed generation survives removal, restart, reload and backup catalog lookup", flush=True)


def keeper(binary, root, gap=.3):
    if os.name != "posix":
        return
    base = free_range(3)
    live = root / "live"
    live.mkdir()
    proxy = Proxy(binary, root, base, f"lobby='127.0.0.1:{base + 2}'", "lobby",
                  f"managed_servers={{lobby={{directory='live',keep_running=true,restart_retries=0,{command()}}}}}")
    pid = None
    try:
        with proxy.running(crash=True):
            proxy.request("start lobby")
            started = proxy.wait("lobby", "running")
            assert started["keep_running"] and started["keep_timeout_ms"] is None
            pid = started["pid"]
        time.sleep(gap)
        assert not (live / "stopped").exists()
        with proxy.running():
            recovered = proxy.wait("lobby", "running")
            assert recovered["reattached"] and recovered["pid"] == pid
            proxy.request("stop lobby")
            proxy.wait("lobby", "stopped")
        assert (live / "stopped").read_text() == str(pid)
    finally:
        if pid and (root / "live.rift-keeper/session").exists() and not (live / "stopped").exists():
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
    print("ok indefinite keeper adoption and explicit stop", flush=True)


def interrupted_removal(binary, root):
    if os.name != "posix":
        return
    base = free_range(3)
    (root / "seed").mkdir()
    spec = f"""templates={{game={{directory="seed"}}}},
        service_groups={{round={{template="game",storage="disposable",keep_running=true,
            port_range={{{base + 2},{base + 2}}},{command()} }}}}"""
    proxy = Proxy(binary, root, base, "", "round", spec)
    saved, game = root / "rift.lua.managed.json", root / "servers/round"
    pid = None
    try:
        with proxy.running(crash=True):
            proxy.request("start round")
            pid = proxy.wait("round", "running")["pid"]
        # The controller crashed between persisting the intent and
        # delivering the stop. A keeper without a timeout is still live.
        image = json.loads(saved.read_text())
        image["slots"][0].update(active=False, disabled=True, removing=True, pending_directory=str(game.resolve()))
        saved.write_text(json.dumps(image))
        with proxy.running():
            await_condition(lambda: not game.exists() and not proxy.request()["groups"][0]["retiring"])
            assert not proxy.state("round")
            assert not json.loads(saved.read_text())["slots"][0]["removing"]
            proxy.request("create round")
            proxy.request("start round-2")
            proxy.wait("round-2", "running")
            proxy.request("stop round-2")
            proxy.wait("round-2", "stopped")
    finally:
        if pid and (root / "servers/round.rift-keeper/session").exists():
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
    print("ok a saved removal stops the orphaned keeper before cleaning the old world", flush=True)


def long_name(binary, root):
    base = free_range(3)
    group_name = "a" * 32
    spec = f"""service_groups={{{group_name}={{instances=1,port_range={{{base + 2},{base + 2}}},
            command={{"unused"}} }}}}"""
    proxy = Proxy(binary, root, base, "", group_name, spec)
    with proxy.running():
        proxy.request("remove " + group_name)
        proxy.request("create " + group_name)
        replacement, = proxy.request()["servers"]
        name = replacement["name"]
        assert len(name) <= 32 and name.endswith("-2")
    with proxy.running():
        assert proxy.state(name)["instance_id"] == 2
        proxy.request("remove " + name)
    print("ok a full-length group name retains its replacement identity across restart", flush=True)


def slot_limit(binary, root):
    base = free_range(2)
    proxy = Proxy(binary, root, base, "", "g1", "service_groups=pools")
    for count in (1024, 1025):
        pools = f"""local pools = {{}}
        for i=1,{count} do
          pools["g" .. i] = {{instances=0, port_range={{35000+i,35000+i}}, command={{"unused"}}}}
        end
        """
        proxy.path.write_text(pools + proxy.source)
        proxy.check(count == 1024, timeout=30)
    # No game sockets are needed. All 1,024 registrations remain asleep.
    spec = "service_groups={arena={instances=1024,port_range={35500,36523},command={'unused'}}}"
    proxy = Proxy(binary, root, base, "", "arena", spec)
    for attempt in range(2):
        with proxy.running(startup_timeout=30):
            assert len(proxy.request()["servers"]) == 1024
            if attempt == 0:
                proxy.request("remove arena")
                proxy.request("create arena")
            assert proxy.state("arena-1025")["instance_id"] == 1025
    print("ok 1024 groups validate and a full 1024-slot pool recovers a replacement on restart", flush=True)


def backend_metrics(proxy):
    out = {}
    for sample in proxy.request(endpoint="/api/metrics.json")["samples"]:
        metric = sample["metric"]
        if metric.startswith("rift_backend_") and "backend" in sample["labels"]:
            series = out.setdefault(metric.removeprefix("rift_backend_"), {})
            name = sample["labels"]["backend"]
            assert name not in series, sample
            series[name] = sample["value"]
    return out


def exact_transfer(binary, root):
    base = free_range(5)
    spec = f"""authentication={{allow_offline_hooks=true}},
      web={{listen='127.0.0.1:{base + 4}', operators={{referee={{token_env="RIFT_REFEREE",
          permissions={{"transfer"}},groups={{"arena"}}}}}}}},
      service_groups={{arena={{instances=2,port_range={{{base + 2},{base + 3}}},{command()} }}}}"""
    with closing(Backend("lobby")) as lobby:
        proxy = Proxy(binary, root, base, f"lobby='127.0.0.1:{lobby.port}'", "lobby", spec)
        proxy.env["RIFT_REFEREE"] = secrets.token_hex(24)

        def web_transfer(target, expected=200):
            with closing(HTTPConnection(HOST, base + 4, timeout=3)) as client:
                client.request("POST", "/api/players/One/transfer", json.dumps({"server": target}),
                               {"Authorization": "Bearer " + proxy.env["RIFT_REFEREE"],
                                "Content-Type": "application/json"})
                response = client.getresponse()
                body = json.loads(response.read())
                assert response.status == expected, (target, response.status, body)
                return body

        proxy.path.write_text("""
local events = ""
rift.on("before_transfer", function(p)
    events = events .. "before:" .. p.name .. ":" .. p.server .. ":" .. p.target .. "|"
    if p.name == "Two" and p.target == "arena-4" then return {deny="Reserved for another match."} end
end)
rift.on("after_transfer", function(p)
    events = events .. "after:" .. p.name .. ":" .. p.server .. ":" .. p.target .. ":" .. tostring(p.success) .. "|"
end)
rift.command("events", {console=true,run=function() return events end})
rift.on("initial_server", function(p) if p.name == "Direct" then return "arena-3" end end)
rift.command("visit", function(p) return {server=p.args} end)
rift.command("occupants", {console=true,run=function()
    local players=rift.players
    assert(players.count("arena")==3 and players.count("arena-3")==2)
    assert(#players.list("arena")==3 and #players.list("arena-3")==2)
    assert(players.broadcast("first game","arena-3")==2)
    assert(players.broadcast("whole group","arena")==3)
    return "verified"
end})
""" + proxy.source)
        with proxy.running(), ExitStack() as stack:
            for slot in ("arena", "arena-2"):
                proxy.request("remove " + slot)
            for _ in range(2):
                proxy.request("create arena")
            assert {s["name"] for s in proxy.request()["servers"]} == {"arena-3", "arena-4"}
            one, two, three = [stack.enter_context(closing(proxy.player(name))) for name in ("One", "Two", "Three")]
            for player in (one, two):
                player.command("server arena-3" if player is one else "visit arena-3")
                player.moved()
                assert player.where() == "arena-3"
            metrics = backend_metrics(proxy)
            assert metrics["players"] == {"lobby": 1, "arena-3": 2, "arena-4": 0}
            for metric in ("capacity", "healthy", "draining"):
                assert metrics[metric].keys() == metrics["players"].keys()
            assert metrics["waiting"] == {"lobby": 0, "arena": 0}
            expected = ("before:One:lobby:arena-3|after:One:lobby:arena-3:true|"
                        "before:Two:lobby:arena-3|after:Two:lobby:arena-3:true|")
            one.command("server arena-3")
            assert one.message() and one.where() == "arena-3"
            assert proxy.request("plugins run events")["message"] == expected
            # The group alias resolves to its less busy second member.
            # A denial applies to that instance and reserves no seat.
            two.command("server arena")
            assert b"Reserved for another match." in two.message()
            assert two.where() == "arena-3"
            expected += "before:Two:arena-3:arena-4|"
            assert proxy.request("plugins run events")["message"] == expected
            with closing(proxy.player("Direct")) as direct:
                assert direct.where() == "arena-3"
            three.command("visit arena-2")
            assert three.message() and three.where() == "lobby"
            proxy.request("transfer Three arena-2", success=False)
            with concurrent_action(proxy.request, "transfer Three arena"):
                three.moved()
            assert three.where() == "arena-4"
            expected += "before:Three:lobby:arena-4|after:Three:lobby:arena-4:true|"
            assert proxy.request("plugins run events")["message"] == expected
            assert proxy.request("plugins run occupants")["message"] == "verified"
            for player in (one, two):
                assert b"first game" in player.message()
            for player in (one, two, three):
                assert b"whole group" in player.message()
            # The first member occupies the alias's routing slot. Both
            # operator paths must still allow balancing to the second game.
            assert "already" in proxy.request("transfer One arena-3", success=False)["error"]
            with concurrent_action(proxy.request, "transfer One arena"):
                one.moved()
            assert one.where() == "arena-4"
            with concurrent_action(web_transfer, "arena-3") as response:
                one.moved()
            assert response.result()["online"]
            assert one.where() == "arena-3"
            assert "already" in web_transfer("arena-3", 409)["error"]
            with concurrent_action(web_transfer, "arena") as response:
                one.moved()
            assert response.result()["online"]
            assert one.where() == "arena-4"
            # Two is now alone on the least populated member. The group
            # still needs a different destination for a transfer.
            two.command("server arena")
            assert b"Reserved for another match." in two.message()
            assert two.where() == "arena-3"
        with proxy.running():
            proxy.request("remove arena-3")
            metrics = backend_metrics(proxy)
            assert metrics["players"] == {"lobby": 0, "arena-4": 0}
            assert metrics["waiting"] == {"lobby": 0, "arena": 0}
            with closing(proxy.player("Four")) as four:
                proxy.request("transfer Four arena-3", success=False)
                with concurrent_action(proxy.request, "transfer Four arena"):
                    four.moved()
                assert four.where() == "arena-4"
    print("ok explicit transfer selects the current game while the group alias balances across slots", flush=True)


def transfer_snapshot(binary, root):
    """Replace a managed game during a handover and a deferred decision."""
    base = free_range(3)
    has_luajit = (binary.with_name("rift-luajit" + binary.suffix).is_file()
                  or os.getenv("RIFT_LUAJIT") or shutil.which("luajit"))
    workers = ("first", "second") if has_luajit else ()
    spec = f"""authentication={{allow_offline_hooks=true}},translation={{detect=false}},
        service_groups={{arena={{instances=1,port_range={{{base + 2},{base + 2}}},{command()} }}}}"""
    observers = """
local events = ""
rift.on("after_transfer", function(p)
    assert(p.server == p.previous_server)
    events = events .. p.server .. ">" .. p.target .. ":" .. tostring(p.success) .. "|"
end)
"""
    plugins = []
    for name in workers:
        folder = root / "plugins" / name
        folder.mkdir(parents=True)
        (folder / "init.lua").write_text(observers + """
local ticket, target
rift.on("before_transfer", function(p)
    if p.target ~= "lobby" then ticket, target = rift.defer(), p.target end
end)
rift.on("http", function(p)
    if p.path == "/release" then
        assert(rift.resolve(ticket, true))
        ticket = nil
    end
    return {json={events=events, pending=ticket and target or false}}
end)
""")
        plugins.append(f'{name}={{path="plugins/{name}/init.lua", trusted=true, '
                       'http=true, deadlines={before_transfer=10000}}')
    spec += ", components={" + ",".join(plugins) + "}"
    with closing(Backend("lobby")) as lobby:
        proxy = Proxy(binary, root, base, f"lobby='127.0.0.1:{lobby.port}'", "arena", spec)
        proxy.path.write_text(observers + """
rift.command("events", {console=true,run=function() return events end})
""" + proxy.source)

        def observer(name, path="state"):
            return proxy.request(endpoint=f"/api/plugins/{name}/{path}")

        def pending():
            return next((name for name in workers if observer(name)["pending"]), None)

        def check(expected):
            actual = proxy.request("plugins run events")["message"]
            assert actual == expected, (actual, expected)
            for name in workers:
                await_condition(lambda: observer(name)["events"] == expected)

        def replace_source(player, old):
            assert player.where() == old
            # Start Configuration releases the old game before the handover finishes.
            player.command("server lobby")
            assert player.client.receive()[0] == player.ids["start_configuration"]
            proxy.request("stop " + old)
            proxy.wait(old, "stopped")
            proxy.request("remove " + old)
            proxy.request("create arena")

        with proxy.running(), closing(proxy.player("Complete")) as player:
            replace_source(player, "arena")
            player.client.send(player.ids["configuration_ack"])
            player.configure()
            assert player.where() == "lobby"
            expected = "arena>lobby:true|"
            check(expected)
            with closing(proxy.player("Aborted")) as aborted:
                replace_source(aborted, "arena-2")
            expected += "arena-2>lobby:false|"
            check(expected)
            if workers:
                # A deferred decision must never approve or name a new occupant.
                player.command("server arena-3")
                first = await_condition(pending)
                assert observer(first)["pending"] == "arena-3"
                proxy.request("remove arena-3")
                proxy.request("create arena")
                observer(first, "release")
                second = await_condition(pending)
                assert second != first and observer(second)["pending"] == "arena-3"
                observer(second, "release")
                assert player.message() and player.where() == "lobby"
                check(expected + "lobby>arena-3:false|")
                events = [json.loads(line) for line in proxy.log.read_text().splitlines() if line.startswith("{")]
                failures = [e for e in events if e.get("event") == "backend_switch_failed"]
                assert failures and failures[-1]["backend"] == "arena-3", failures
    print("ok transfer observers retain the original game names across managed slot reuse", flush=True)


def ready(node, peers=True):
    return until(lambda: node.command("cluster"),
                 lambda s: s["state"]["ready"] and (not peers or all(p["connected"] for p in s["peers"])),
                 timeout=20)


def restore(node, text, archive, dest):
    node.config.write_text(text)
    assert not dest.exists()
    result = subprocess.run([node.binary, "cluster", "restore", node.config, archive, dest, "rebuilt"],
                            cwd=node.root, env=node.env, capture_output=True, timeout=20)
    assert result.returncode == 0, (result.stdout, result.stderr)


def reserved_names(binary):
    with network(binary, ["solo"]) as (node,):
        base = free_range(2)
        spec = f"""service_groups={{arena={{instances=1,port_range={{{base + 1},{base + 1}}},
            messaging={{preset="backend"}},command={{"unused"}}}}}},"""
        source = node.source(callback=spec, backend=base)
        for i, principal in enumerate(("plugin", "viewer", "service"), 2):
            source = source.replace(f'name="{principal}"', f'name="server.arena-{i}"')
        node.start(source)
        until(lambda: node.command("status"), lambda row: row["admission"] != "startup")
        node.command("remove arena")
        node.command("create arena")
        assert server(node, "arena-5")["instance_id"] == 5
    print("ok assignment skips reserved automatic login names", flush=True)


def replicated_controls(binary):
    with network(binary, ["seed"]) as source, network(binary, ["successor"]) as fresh:
        owner, target = source[0], fresh[0]
        first = free_range(4)
        who = "d296183a-cc00-44b7-9e21-8762cb556a14"

        def config(node, group_name, bootstrap):
            node.env["RIFT_PEER"] = node.name
            text = node.source(backend=first, cluster=f"""
              service_groups={{arena={{instances=2,port_range={{{first + 1},{first + 2}}},command={{"unused"}}}}}},
              cluster={{peer="{node.name}",group="{group_name}",listen="{HOST}:{node.peer}",peers={{}},
                certificate="{node.name}.pem",private_key="{node.name}.key",ca="ca.pem",
                storage_path="raft",configuration=true,permissions=true,bootstrap={str(bootstrap).lower()}}},
            """)
            return text.replace("backends = {", f'backends = {{ ["arena-3"] = "{HOST}:{first + 3}",', 1)

        def verify(node):
            assert server(node, "arena-5")["instance_id"] == 5
            row = server(node, "arena-4")
            assert row["instance_id"] == 4 and row["operator_draining"], row
            assert node.command(f"perms check {who} example").endswith(" = true")

        text = config(owner, "primary", True)
        (owner.root / "raft").mkdir()
        owner.start(text)
        ready(owner)
        until(lambda: owner.command("cluster configuration"), lambda row: row["ready"])
        # A static server already occupies arena-3. The next valid number
        # for the first slot is 5, while the second slot advances to 4.
        for name in ("arena", "arena-2"):
            owner.command("remove " + name)
            owner.command("create arena")
        owner.command(f"perms user {who} permission set example")
        owner.command("cluster cordon arena-2", ok=False)
        assert not server(owner, "arena-4")["operator_draining"]
        owner.command("cluster cordon arena-4")
        until(lambda: server(owner, "arena-4"), lambda row: row["operator_draining"])
        text += "\n-- deployment with a replacement game\n"
        assert edit(owner, text)["applied"]
        verify(owner)
        archive = owner.root / "controls.rift"
        owner.command(f"cluster backup {archive}")
        owner.stop()
        owner.start(text)
        ready(owner)
        verify(owner)
        owner.stop()

        text = config(target, "rebuilt", False)
        dest = target.root / "raft"
        restore(target, text, archive, dest)
        target.start(text)
        ready(target)
        verify(target)
        target.command("cluster uncordon arena-2", ok=False)
        target.command("cluster uncordon arena-4")
        until(lambda: server(target, "arena-4"), lambda row: not row["operator_draining"])
        target.command("remove arena-4")
        target.command("create arena")
        target.command("cluster cordon arena-4", ok=False)
        assert not server(target, "arena-6")["operator_draining"]
        target.stop()
        # The local registration can be ahead of the checkpoint. Replay
        # an old committed cordon against the new occupant of the slot.
        dest.rename(target.root / "newer-raft")
        restore(target, text, archive, dest)
        target.start(text)
        ready(target)
        row = server(target, "arena-6")
        assert row["instance_id"] == 6 and not row["operator_draining"], row
    print("ok deployment, restart and restore preserve permissions and fence cordons by generation", flush=True)


def portable(binary):
    with network(binary, ["seed"]) as source, network(binary, ["successor"]) as fresh:
        owner, target = source[0], fresh[0]
        first = free_range(4)

        def config(n, cluster, boot):
            return n.source(backend=first, cluster=f"""
              managed_servers={{lobby={{directory="lobby", command={{"unused"}}}}}},
              service_groups={{arena={{instances=0,port_range={{{first + 1},{first + 1}}},
                command={{"unused"}},directory="games/{{name}}"}},
                reserve={{instances=0,port_range={{{first + 2},{first + 2}}},command={{"unused"}}}}}},
              cluster={{peer="{n.name}",group="{cluster}",listen="{HOST}:{n.peer}",peers={{}},
                certificate="{n.name}.pem",private_key="{n.name}.key",ca="ca.pem",
                storage_path="raft",bootstrap={str(boot).lower()}}},
            """)

        (owner.root / "raft").mkdir()
        owner.start(config(owner, "primary", True))
        ready(owner)
        owner.command("stop lobby")
        owner.command("create reserve")
        owner.command("remove reserve")
        owner.command("create arena")
        owner.command("remove arena")
        owner.command("create arena")
        owner.command("group mode arena dev")
        owner.command("group stop arena")
        archive = owner.root / "games.rift"
        owner.command(f"cluster backup {archive}")
        owner.stop()
        text = config(target, "rebuilt", False)
        restore(target, text, archive, target.root / "raft")
        assert not list(target.root.glob("*.managed.json"))
        for attempt in range(2):
            target.start(text)
            ready(target)
            assert not group(target)["enabled"] and group(target)["mode"] == "dev"
            assert group(target)["instances"] == 1
            assert server(target, "arena-2")["instance_id"] == 2
            assert not server(target, "lobby")["automatic_enabled"]
            if attempt == 0:
                target.command("create reserve")
            assert server(target, "reserve-2")["instance_id"] == 2
            target.stop()
        print("ok fresh portable restore retains a suspended dev group, generation and named stop", flush=True)


def fleet(binary):
    names = ["alpha", "bravo", "charlie"]
    with network(binary, names) as live, network(binary, names) as rebuilt, closing(Backend("lobby")) as lobby:
        alpha, bravo, charlie = live
        first = free_range(4)
        src = configs(live, first, lobby.port, shared=True)
        for node in live:
            node.start(src[node])
        for node in live:
            ready(node)
        wait_for_slots(alpha, "inactive")
        for peer, slot in (("bravo", "arena"), ("charlie", "arena-2")):
            alpha.command("create arena " + peer)
            operation(alpha, slot, "create")
            online(alpha, "sleeping", slot)
        # Retire and replace the first slot while its owner's second
        # slot is busy. Then keep only the replacement for export.
        alpha.command("create arena bravo")
        operation(alpha, "arena-3", "create")
        online(alpha, "sleeping", "arena-3")
        alpha.command("remove arena")
        operation(alpha, "arena", "remove")
        online(alpha, "inactive", "arena")
        alpha.command("create arena bravo")
        operation(alpha, "arena", "create")
        online(alpha, "sleeping", "arena")
        alpha.command("remove arena-3")
        operation(alpha, "arena-3", "remove")
        online(alpha, "inactive", "arena-3")
        assert server(alpha, "arena-5")["instance_id"] == 5
        alpha.command("group mode arena dev")
        until(lambda: [group(n) for n in live], lambda rows: all(row["mode"] == "dev" for row in rows))
        schedule(alpha, "bravo", "cordon", "cordoned")
        bravo.command("stop arena-5")
        charlie.command("group stop arena charlie")
        # No intervening read barrier. Both owners must be included even
        # when the ingress exports immediately after their local writes.
        archive = alpha.root / "fleet.rift"
        alpha.command(f"cluster backup {archive}")
        for owner in (bravo, charlie):
            local = owner.root / f"{owner.name}-fleet.rift"
            owner.command(f"cluster backup {local}")
            assert local.stat().st_size > 32
        for node in live:
            node.stop()
        assert b"trusted game template" not in archive.read_bytes()
        new = configs(rebuilt, first, lobby.port, shared=True)
        seed = rebuilt[-1]  # The restoring peer need not be member 1.
        for n in rebuilt:
            new[n] = new[n].replace("group='worlds'", "group='rebuilt',learners={'alpha','bravo'}")
        new[seed] = new[seed].replace("bootstrap=true", "bootstrap=false")
        dest = seed.root / "raft-charlie"
        dest.rmdir()
        restore(seed, new[seed], archive, dest)
        assert not list(seed.root.glob("*.json"))
        seed.start(new[seed])
        ready(seed, peers=False)
        # The primary already knows the last occupant even though its
        # owner is offline and no service report is available yet.
        row = service(seed, "arena")
        assert (row["instance_name"], row["instance_id"]) == ("arena-5", 5)
        for node in rebuilt[:-1]:
            node.start(new[node])
        for node in rebuilt:
            ready(node)
        ingress, host, partner = rebuilt
        wait_count(ingress, 2)
        until(lambda: hosts(ingress)["bravo"], lambda row: row["schedule"] == "cordoned")
        for peer, slot in ((host, "arena-5"), (partner, "arena-2")):
            row = server(peer, slot)
            assert row["owner"] == peer.name and not row["automatic_enabled"]
            assert group(peer)["mode"] == "dev"
        assert not json.loads((seed.root / "bravo.json").read_text())["slots"][0]["paused"]
        assert json.loads((seed.root / "charlie.json").read_text())["slots"][0]["paused"]
        learner_copy = host.root / "recovered.rift"
        host.command(f"cluster backup {learner_copy}")
        assert learner_copy.stat().st_size > 32
        print("ok cross-peer backup and fresh three-host restore retain schedules and per-host controls", flush=True)


def replacement_move(binary):
    with network(binary, ["alpha", "bravo", "charlie"]) as nodes, closing(Backend("lobby")) as lobby:
        alpha, bravo, charlie = nodes
        cfg = configs(nodes, free_range(4), lobby.port, shared=True)
        for node in nodes:
            node.start(cfg[node])
        for node in nodes:
            ready(node)
        wait_for_slots(alpha, "inactive")
        for slot in ("arena", "arena-3"):
            alpha.command("create arena bravo")
            operation(alpha, slot, "create")
            online(alpha, "sleeping", slot)
        alpha.command("remove arena")
        operation(alpha, "arena", "remove")
        online(alpha, "inactive", "arena")
        alpha.command("create arena bravo")
        operation(alpha, "arena", "create")
        online(alpha, "sleeping", "arena")
        name = "arena-5"
        assert server(alpha, name)["instance_id"] == 5
        alpha.command("start arena", ok=False)
        alpha.command("start " + name)
        operation(alpha, "arena", "start")
        online(alpha, "running", "arena")
        (bravo.root / "bravo" / name / "progress").write_text("generation five")
        alpha.command(f"move {name} charlie")
        moved(alpha, name, "charlie")
        assert online(alpha, "running", "arena")["owner"] == "charlie"
        assert (charlie.root / "charlie" / name / "progress").read_text() == "generation five"
        assert server(charlie, name)["instance_id"] == 5
        alpha.command("stop " + name)
        operation(alpha, "arena", "stop")
        state(charlie, "stopped", name)
        charlie.stop()
        charlie.start(cfg[charlie].replace("bootstrap=true", "bootstrap=false"))
        ready(charlie)
        row = server(charlie, name)
        assert row["instance_id"] == 5 and not row["automatic_enabled"]
        assert row["slot"] == "arena" and row["owner"] == "charlie"
        print("ok a new generation keeps its files and identity through a move and restart", flush=True)


def main():
    binary = binary_argument()
    for case in (identities, keeper, interrupted_removal, long_name, slot_limit, exact_transfer, transfer_snapshot):
        with tempfile.TemporaryDirectory(prefix="rift-managed-registry-") as work:
            case(binary, Path(work))
    reserved_names(binary)
    replicated_controls(binary)
    portable(binary)
    fleet(binary)
    replacement_move(binary)


if __name__ == "__main__":
    main()
