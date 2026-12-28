#!/usr/bin/env python3
"""Exercise controller access, host discovery and placement over real peer links."""
import asyncio
import json
import shutil
import sys
import time

import instance_logins
from bus_gyr import HOST, binary_argument, service
from cluster_configuration import edit, fingerprint
from managed_groups import EXPORT, HOSTS, configs, group, operation, run, wait_for_slots
from managed_gyr import command
from managed_peers import EXPORTED, online, server, source, state, until


def api(node, path, *, token="RIFT_ADMIN_TOKEN", line=None, status=200):
    client = node.admin_client()
    try:
        headers = {"Authorization": "Bearer " + node.env[token],
                   "Content-Type": "text/plain", "Connection": "close"}
        client.request("GET" if line is None else "POST", "/api/" + path,
                       None if line is None else line.encode(), headers)
        response = client.getresponse()
        body = response.read()
        assert response.status == status, (path, line, status, response.status, body[:1000])
        return json.loads(body)
    finally:
        client.close()


def machines(node):
    return {h["name"]: h for h in node.command("nodes")["nodes"]}


def shared_source(nodes, first, lobby, *, broker="", arena=None):
    rows = ", ".join(f"{n.name}={{game={n.game},admin={n.admin},peer={n.peer},bus={n.bus}}}" for n in nodes)
    return f"""local nodes = {{ {rows} }}
local me, peers = nodes[rift.peer], {{}}
for name, node in pairs(nodes) do
    if name ~= rift.peer then peers[name] = '{HOST}:' .. node.peer end
end
local services = {{owners={{fixed='bravo'}}}}
if rift.peer == 'bravo' then
    services = {{exports={{'fixed'}}, groups={{
        arena={{controllers={{'alpha'}}}}, mobile={{controllers={{'alpha'}}}}, fixed={{controllers={{'alpha'}}}},
    }}}}
elseif rift.peer == 'charlie' then
    services.groups = {{mobile={{controllers={{'alpha'}}}}}}
end
return {{
    listeners={{game='{HOST}:' .. me.game}}, admin={{listen='{HOST}:' .. me.admin}},
    {broker}
    routes={{game='lobby'}}, backends={{lobby='{HOST}:{lobby}',fixed='{HOST}:{first}',mobile='{HOST}:{first + 1}'}},
    cluster={{
        peer=rift.peer, listen='{HOST}:' .. me.peer, peers=peers,
        certificate=rift.peer .. '.pem', private_key=rift.peer .. '.key', ca='ca.pem',
        configuration=true, storage_path='state', bootstrap=true, services=services,
    }},
    managed_servers={{
        fixed={{directory='fixed', {command()}}},
        mobile={{directory='mobile', {command()},
            hosts={{{{peer='bravo',address='{HOST}'}},{{peer='charlie',address='::1'}}}}}},
    }},
    service_groups={{arena={{
        hosts={{{{peer='bravo',address='{HOST}',port_range={{{first + 2},{first + 2}}}}}}},
        instances=1, directory='games/{{name}}', reservation_mb=256, {arena or command()},
    }}}},
}}
"""


def prepare_deployment(nodes):
    for n in nodes:
        # Identical relative paths must refer to independent host storage.
        original = n.root
        n.root = original / n.name
        n.config = n.root / "rift.lua"
        n.root.mkdir()
        (n.root / "state").mkdir()
        for name in ("ca.pem", n.name + ".pem", n.name + ".key"):
            shutil.copy(original / name, n.root / name)
        n.env["RIFT_PEER"] = n.name
    for folder in ("fixed", "mobile", "games/arena"):
        (nodes[1].root / folder).mkdir(parents=True)


def deployment(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    prepare_deployment(nodes)
    text = shared_source(nodes, first, lobby)
    for invalid in ("unknown=true", "reservation_mb=0", "messaging={preset='unknown'}"):
        alpha.check(text.replace("reservation_mb=256", invalid), False)
    alpha.check(text.replace("mobile={directory=", "mobile={storage='disposable',directory="), False)
    alpha.check(text.replace("fixed={directory=", "fixed={unknown=true,directory="), False)
    alpha.check(text.replace("owners={fixed='bravo'}", "owners={fixed='alpha'}"), False)
    bravo.check(text.replace("exports={'fixed'},", "exports={'fixed'},owners={fixed='alpha'},"), False)
    # The grant is valid on every peer. Only the host needs an automatic
    # login, so its configuration must include a messaging listener.
    messaging = text.replace("reservation_mb=256", "reservation_mb=256,messaging={preset='backend'}")
    alpha.check(messaging, True)
    bravo.check(messaging, False)
    for n in nodes:
        n.check(text, True)
        n.start(text)
    for n in nodes:
        until(lambda: n.command("cluster configuration"),
              lambda r: r["ready"] and r["revision"] == fingerprint(text), timeout=20)
    for name in ("arena", "mobile", "fixed"):
        online(alpha, "sleeping", name)
        row = server(alpha, name)
        assert row["remote"] and row["can_control"] and row["owner"] == "bravo", row
        alpha.command("start " + name)
        operation(alpha, name, "start")
        state(bravo, "running", name)
        online(alpha, "running", name)
    assert len(list(bravo.root.rglob("starts"))) == 3
    assert not list(alpha.root.rglob("starts")) and not list(charlie.root.rglob("starts"))
    # Local grants may vary. A valid but different evaluated launch field
    # must still fail preflight for either shared section.
    for field in ("reservation_mb=256", "stop_timeout_ms=400"):
        key, value = field.split("=")
        divergent = text.replace(field, f"{key}=(rift.peer=='charlie' and 500 or {value})", 1)
        edit(alpha, divergent, 400)
    changed = text.replace("reservation_mb=256", "reservation_mb=256, idle_timeout_ms=600000")
    assert edit(alpha, changed)["applied"]
    for n in nodes:
        until(lambda: n.command("cluster configuration"),
              lambda r: r["ready"] and r["revision"] == fingerprint(changed), timeout=20)
    print("ok shared deployments validate group, mobile and delegated launches without granting ingress ownership", flush=True)


def broker_deployment(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    prepare_deployment(nodes)
    # The host publishes the alternate endpoints. Only an ingress broker
    # can declare delegated grants. Charlie deliberately requests too much.
    broker = f"""messaging={{
        listen='{HOST}:' .. me.bus, advertise='{HOST}:' .. me.bus, advertise_server_name='localhost',
        certificate=rift.peer .. '.pem', private_key=rift.peer .. '.key', ca='ca.pem',
        storage_path=rift.peer .. '.bus', changes_path=rift.peer .. '.changes',
        streams={{events={{subjects={{'game.event'}}, max_messages=10}}}},
        principals={{{{name='plugin', token_env='RIFT_TEST_BUS', publish={{'game.event'}}}}}},
        failover=rift.peer=='bravo' and {{'{HOST}:' .. nodes.alpha.bus, '{HOST}:' .. nodes.charlie.bus}} or nil,
        delegated=rift.peer~='bravo' and {{arena={{preset='backend',
            publish={{rift.peer=='charlie' and 'game.>' or 'game.login'}}, subscribe={{'game.login'}}}}}} or nil,
    }},"""
    text = shared_source(nodes, first, lobby, broker=broker, arena=instance_logins.launch(bravo))
    bravo.check(text.replace("rift.peer~='bravo'", "true"), False)
    alpha.check(text.replace("'.changes'", "'.bus'"), False)
    bravo.check(text.replace(".. nodes.alpha.bus", ".. 0"), False)
    alpha.check(text.replace("private_key=rift.peer .. '.key'", "private_key='missing.key'", 1), False)
    for n in nodes:
        n.check(text, True)
        n.start(text)
    for n in nodes:
        until(lambda: n.command("cluster configuration"),
              lambda r: r["ready"] and r["revision"] == fingerprint(text), timeout=20)
    for field, altered in (
        ("max_messages=10", "max_messages=rift.peer=='bravo' and 11 or 10"),
        ("name='plugin'", "name=rift.peer=='bravo' and 'billing' or 'plugin'"),
        ("advertise_server_name='localhost'", "advertise_server_name=rift.peer=='bravo' and 'other' or 'localhost'"),
        ("publish={'game.login'}", "publish={rift.peer=='bravo' and 'game.>' or 'game.login'}"),
    ):
        reply = edit(alpha, text.replace(field, altered), 400)
        assert ("service_groups" if field.startswith("publish") else "messaging") in str(reply), reply

    async def check_login():
        login = await instance_logins.identity(bravo, "arena", "arena", alternates=(alpha, charlie))
        for alternate in (alpha, charlie):
            online(alternate, "running", "arena")
        alpha.env["INSTANCE"] = login["RIFT_BUS_TOKEN"]
        async with alpha.client("INSTANCE") as client:
            assert isinstance(await service(client, "rift.perms.revision"), int)
        await instance_logins.refused(charlie, login)
        # Correct just the alternate's grants and redeploy. The running
        # game's existing login should now work at the other endpoint.
        corrected = text.replace("rift.peer=='charlie' and 'game.>' or 'game.login'", "'game.login'")
        assert edit(alpha, corrected)["applied"]
        until(lambda: charlie.command("cluster configuration"),
              lambda r: r["ready"] and r["revision"] == fingerprint(corrected), timeout=20)
        charlie.env["INSTANCE"] = login["RIFT_BUS_TOKEN"]
        async with charlie.client("INSTANCE") as client:
            assert isinstance(await service(client, "rift.perms.revision"), int)

    asyncio.run(check_login())
    print("ok one deployment supports local broker endpoints and stores while enforcing shared login policy", flush=True)


def advertised(node):
    return until(lambda: machines(node),
                 lambda rows: all(rows[k]["state"] == "online" and rows[k]["cpus"] for k in HOSTS))


def console(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    cfg = configs(nodes, first, lobby, policy="instances=1")
    cfg[alpha] = cfg[alpha].replace("admin={", """web={
        token_env='RIFT_ADMIN_TOKEN',operators={
          logreader={token_env='RIFT_TEST_VIEW',permissions={'logs'},groups={'arena'}},
          operator={token_env='RIFT_TEST_BUS',permissions={'console'},groups={'arena'}},
          nobody={token_env='RIFT_TEST_SERVICE',permissions={'console','logs'},groups={}}
        },""")
    for n in nodes:
        n.start(cfg[n])
    online(alpha, "sleeping", "arena")
    alpha.command("console arena stopped", ok=False)
    alpha.command("start arena")
    operation(alpha, "arena", "start")
    online(alpha, "running", "arena")
    line = "say " + "x" * 4090 + "é"
    assert len(line.encode()) == 4096
    api(alpha, "command", token="RIFT_TEST_BUS", line="console arena " + line)
    until(lambda: api(alpha, "command", token="RIFT_TEST_VIEW", line="logs arena"),
          lambda reply: "received " + line in reply["message"])
    api(alpha, "command", token="RIFT_TEST_BUS", line="console arena " + line + "!", status=400)
    api(alpha, "servers/arena/console", token="RIFT_TEST_VIEW", line='{"command":"stop"}', status=403)
    api(alpha, "servers/arena/logs?cursor=0", token="RIFT_TEST_BUS", status=403)
    api(alpha, "servers/arena/logs", token="RIFT_TEST_SERVICE", status=403)
    api(alpha, "servers/lobby/logs", token="RIFT_TEST_VIEW", status=403)
    for token, verb in (("RIFT_TEST_VIEW", "console arena stop"), ("RIFT_TEST_BUS", "logs arena"),
                        ("RIFT_TEST_SERVICE", "console arena stop"), ("RIFT_TEST_SERVICE", "logs arena"),
                        ("RIFT_TEST_VIEW", "logs lobby")):
        api(alpha, "command", token=token, line=verb, status=403)
    # The owner's log can contain broken UTF-8. Only a bounded, valid JSON
    # tail crosses the controller's operator interface.
    log = alpha.root / "bravo/arena/rift-server.log"
    cursor = api(alpha, "servers/arena/logs", token="RIFT_TEST_VIEW")["cursor"]
    assert cursor == log.stat().st_size
    added = b"sentinel-before-tail\n" + b"x\n" * 40000 + b"bad:\xff done\n"
    with log.open("ab") as f:
        f.write(added)
    page = api(alpha, f"servers/arena/logs?cursor={cursor}", token="RIFT_TEST_VIEW")
    assert page == dict(cursor=cursor + 65536, truncated=False, has_more=True, text=added[:65536].decode())
    page = api(alpha, "command", token="RIFT_TEST_VIEW", line=f"logs arena {page['cursor']}")
    assert page == dict(ok=True, cursor=cursor + len(added), truncated=False, has_more=False,
                        message=added[65536:].decode(errors="replace"))
    tail = alpha.command("logs arena")
    assert tail == added[-65536:].decode(errors="replace")
    reset = api(alpha, f"servers/arena/logs?cursor={page['cursor']+1}", token="RIFT_TEST_VIEW")
    assert reset == dict(cursor=page["cursor"], truncated=True, has_more=False, text=tail)
    assert line not in json.dumps(alpha.command("audit"))
    online(charlie, "running", "arena")
    charlie.command("logs arena", ok=False)
    charlie.command("console arena stop", ok=False)
    state(bravo, "running", "arena")
    # Retire and reuse the endpoint. Its old concrete name must not
    # address the new process or leak its logs and workspace.
    alpha.command("stop arena")
    operation(alpha, "arena", "stop")
    state(bravo, "stopped", "arena")
    alpha.command("remove arena")
    operation(alpha, "arena", "remove")
    online(alpha, "inactive", "arena")
    alpha.command("create arena bravo")
    operation(alpha, "arena", "create")
    current = online(alpha, "sleeping", "arena")["instance_name"]
    assert current != "arena"
    alpha.command("start " + current)
    online(alpha, "running", "arena")
    alpha.command("logs arena", ok=False)
    alpha.command("console arena stop", ok=False)
    assert api(alpha, "files")["servers"] == [current]
    api(alpha, "files/servers/arena/marker", status=404)
    alpha.command("console " + current + " say replacement")
    until(lambda: alpha.command("logs " + current), lambda text: "received say replacement" in text)
    bravo.stop()
    online(alpha, "unreachable", "arena")
    alpha.command("logs " + current, ok=False)
    alpha.command("console " + current + " stop", ok=False)
    print("ok remote consoles, replacement identity, separate operator grants, UTF-8, log limits, audit and owner loss", flush=True)


def named(nodes, first, lobby):
    alpha, bravo = nodes
    ports = {name: first + j for j, name in enumerate(("survival", "manual", "slow", "hidden"))}
    for name in ports:
        (alpha.root / name).mkdir()
    bravo.start(source(bravo, nodes, ports).replace(EXPORTED, EXPORTED + ",groups={manual={controllers={'alpha'}}}"))
    alpha.start(source(alpha, nodes, ports))
    online(alpha, "blocked", "manual")
    alpha.command("start manual")
    operation(alpha, "manual", "start")
    state(bravo, "running", "manual")
    online(alpha, "running", "manual")
    row = server(alpha, "manual")
    assert row["remote"] and row["can_control"] and row["owner"] == "bravo", row
    assert [s["name"] for s in alpha.command("servers")["servers"]] == ["manual"]
    alpha.command("console manual say named")
    until(lambda: alpha.command("logs manual"), lambda text: "received say named" in text)
    alpha.command("remove manual", ok=False)
    alpha.command("stop manual")
    operation(alpha, "manual", "stop")
    state(bravo, "stopped", "manual")
    alpha.command("logs survival", ok=False)
    alpha.command("console hidden stop", ok=False)
    print("ok an explicit named-game grant does not expose other exports", flush=True)


def settings(nodes, first, lobby, policy, *, floor=0, shared=False):
    caps = {"bravo": "memory_mb=1024,min_free_disk_mb=0",
            "charlie": f"memory_mb=4096,min_free_disk_mb={floor}"}
    cfg = configs(nodes, first, lobby, policy=policy, budgets=caps, shared=shared)
    for n in nodes[1:]:
        role = "fast" if n.name == "charlie" else "slow"
        cfg[n] = cfg[n].replace(EXPORT, EXPORT + ",labels={'games','" + role + "'}")
    return cfg


def placement(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    cfg = settings(nodes, first, lobby, "instances=0,placement='least_memory'")
    for invalid in ("nodes={'unknown'}", "nodes={names={'bravo','bravo'}}", "nodes={'bravo',labels={'games'}}",
                    "nodes={labels={'bad label'}}", "nodes={labels={'x','x'}}", "nodes={labels={}}",
                    "nodes={names={}}", "nodes={tags={'x'}}", "nodes={[2]='bravo'}"):
        alpha.check(cfg[alpha].replace("instances=0", "instances=0," + invalid), False)
    for invalid in ("labels={'x','x'}", "labels={'bad label'}", "labels='games'", "labels={[3]='games'}"):
        bravo.check(cfg[bravo].replace("labels={'games','slow'}", invalid), False)
    for invalid in ("-1", "'50'", "17592186044416"):
        bravo.check(cfg[bravo].replace("min_free_disk_mb=0", "min_free_disk_mb=" + invalid), False)
    for n in nodes:
        n.start(cfg[n])
    wait_for_slots(alpha, "inactive")
    rows = advertised(alpha)
    assert rows["charlie"]["labels"] == ["fast", "games"]
    for row in rows.values():
        assert row["cpus"] > 0 and row["memory_total_mb"] > 0, row
        assert row["disk_total_mb"] >= row["disk_free_mb"] > 0 and row["min_free_disk_mb"] == 0, row
        expected = row["memory_mb"]
        if row["memory_available_mb"] is not None:
            expected = min(expected, row["memory_available_mb"])
            assert 0 <= row["memory_available_mb"] <= row["memory_total_mb"]
        assert row["memory_headroom_mb"] == expected
        if sys.platform.startswith("linux"):
            assert row["memory_available_mb"] is not None and row["load"] is not None
        if row["load"] is not None:
            assert abs(row["load_per_cpu"] - row["load"] / row["cpus"]) <= 0.001
    assert group(alpha)["placement"] == "least_memory"
    alpha.command("create arena")
    operation(alpha, "arena-2", "create")
    online(alpha, "sleeping", "arena-2")
    assert server(alpha, "arena-2")["owner"] == "charlie"
    assert api(alpha, "nodes/plan?spread=7")["max_spread_percent"] == 7
    for query in ("spread=101", "spread=-1", "unknown=0", "spread=10&spread=20"):
        api(alpha, "nodes/plan?" + query, status=400)
    # A policy change must agree on every host and the ingress.
    for n in nodes:
        n.config.write_text(cfg[n].replace("least_memory", "fewest_instances"))
        n.command("reload")
    until(lambda: group(alpha), lambda g: g["placement"] == "fewest_instances" and
          all(h["can_create"] for h in g["hosts"]))
    alpha.command("create arena")
    operation(alpha, "arena", "create")
    online(alpha, "sleeping", "arena")
    print("ok measured host snapshots, request validation, memory headroom and instance-count placement", flush=True)


def measurements(nodes, first, lobby):
    alpha, bravo, _ = nodes
    cfg = settings(nodes, first, lobby, "instances=0,placement='least_memory'")
    # With no configured budget the memory gate comes only from the OS.
    # Exercise the largest supported label report on the same connection.
    labels = [f"game{i:028}" for i in range(32)]
    cfg[bravo] = (cfg[bravo].replace("memory_mb=1024,", "")
                  .replace("reservation_mb=512", "reservation_mb=16777216")
                  .replace("labels={'games','slow'}", "labels={" + ",".join(map(repr, reversed(labels))) + "}"))
    for n in nodes:
        n.start(cfg[n])
    row = advertised(alpha)["bravo"]
    assert row["labels"] == labels and row["memory_mb"] == 0
    assert row["memory_headroom_mb"] == row["memory_available_mb"]
    if row["memory_available_mb"] is not None and row["memory_available_mb"] < 16777216:
        online(alpha, "blocked", "arena")
        rejected = alpha.command("create arena bravo", ok=False)
        assert "memory available" in json.dumps(rejected), rejected
        bravo.command("create arena bravo", ok=False)
        alpha.command("create arena")
        operation(alpha, "arena-2", "create")
    else:
        # Without a MemAvailable equivalent a missing signal stays unknown.
        online(alpha, "inactive", "arena")
    print("ok maximum label report and measured memory with no configured budget", flush=True)


def selectors(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    policy = "instances=0,nodes={names={'bravo','charlie'},labels={'games','fast'}}"
    cfg = settings(nodes, first, lobby, policy, floor=10**12)
    # Selector order does not affect agreement.
    cfg[bravo] = cfg[bravo].replace("labels={'games','fast'}", "labels={'fast','games'}")
    for n in nodes:
        n.start(cfg[n])
    wait_for_slots(alpha, "blocked")
    rows = advertised(alpha)
    assert any("min_free_disk_mb" in reason for reason in rows["charlie"]["warnings"])
    reason = json.dumps(alpha.command("create arena", ok=False))
    assert "bravo does not match" in reason and "charlie has" in reason and "min_free_disk_mb" in reason, reason
    for target in ("bravo", "charlie"):
        alpha.command("create arena " + target, ok=False)
    bravo.command("create arena bravo", ok=False)
    charlie.command("create arena charlie", ok=False)
    cfg[charlie] = cfg[charlie].replace("min_free_disk_mb=1000000000000", "min_free_disk_mb=0")
    charlie.config.write_text(cfg[charlie])
    charlie.command("reload")
    online(alpha, "inactive", "arena-2")
    assert machines(alpha)["charlie"]["min_free_disk_mb"] == 0
    alpha.command("create arena")
    operation(alpha, "arena-2", "create")
    online(alpha, "sleeping", "arena-2")
    # Removing a host label blocks only new registrations.
    cfg[charlie] = cfg[charlie].replace(EXPORT + ",labels={'games','fast'}", EXPORT + ",labels={'games'}")
    charlie.config.write_text(cfg[charlie])
    charlie.command("reload")
    online(alpha, "blocked", "arena-4")
    online(alpha, "sleeping", "arena-2")
    alpha.command("create arena", ok=False)
    print("ok label intersection, disk threshold, live label change and existing registrations", flush=True)


def planning(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    policy = "instances=0,nodes={labels={'games'}}"
    cfg = settings(nodes, first, lobby, policy, shared=True)
    # One voter cannot restore the registry alone. Admin can inspect this
    # startup phase, but it must not change registrations or open a world.
    bravo.start(cfg[bravo])
    assert bravo.command("status")["admission"] == "startup"
    refused = bravo.command("create arena bravo", ok=False)
    assert "starting" in json.dumps(refused), refused
    api(bravo, "files/servers/arena/marker", status=503)
    bravo.command("drain arena on", ok=False)
    for n in (alpha, charlie):
        n.start(cfg[n])
    for n in nodes:
        until(lambda: n.command("status"), lambda row: row["admission"] != "startup")
    wait_for_slots(alpha, "inactive")
    for slot in ("arena", "arena-3"):
        alpha.command("create arena bravo")
        operation(alpha, slot, "create")
        online(alpha, "sleeping", slot)
    plan = alpha.command("node plan --spread 0")
    # Charlie has four times the budget. The number of beneficial moves
    # also depends on live available memory on platforms that report it.
    assert 1 <= len(plan["moves"]) <= 2, plan
    assert all(m["from"] == "bravo" and m["to"] == "charlie" for m in plan["moves"])
    move = plan["moves"][0]
    assert plan["planned_spread_percent"] < plan["spread_percent"]
    assert machines(alpha)["bravo"]["instances"] == 2  # planning is read-only
    for old, new in (("min_free_disk_mb=0", "min_free_disk_mb=1000000000000"),
                     (EXPORT + ",labels={'games','fast'}", EXPORT + ",labels={'fast'}")):
        charlie.config.write_text(cfg[charlie].replace("bootstrap=true,", "").replace(old, new))
        charlie.command("reload")
        until(lambda: group(alpha)["hosts"][1], lambda host:
              host["low_disk"] if old.startswith("min_free") else not host["low_disk"] and not host["matches_nodes"])
        assert alpha.command("node plan --spread 0")["moves"] == []
        alpha.command("move " + move["server"] + " charlie", ok=False)
    print("ok move preview and explicit moves enforce the same disk floor and group selector", flush=True)


def initial(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    cfg = settings(nodes, first, lobby, "instances=1,nodes={'charlie'}")
    for n in nodes:
        n.start(cfg[n])
    online(alpha, "blocked", "arena")
    online(alpha, "sleeping", "arena-2")
    assert group(alpha)["instances"] == 1
    assert server(alpha, "arena-2")["owner"] == "charlie"
    alpha.command("remove arena-2")
    operation(alpha, "arena-2", "remove")
    online(alpha, "inactive", "arena-2")
    charlie.stop()
    bravo.stop()
    for n in (charlie, bravo):
        n.start(cfg[n])
    online(alpha, "inactive", "arena-2")
    # Keep both hosts serving beyond discovery and verify the removal.
    until_at = time.monotonic() + 2
    while time.monotonic() < until_at:
        assert group(alpha)["instances"] == 0
        time.sleep(0.1)
    print("ok a plain node list governs initial placement and saved removals survive restart", flush=True)


def main():
    binary = binary_argument()
    run(binary, deployment)
    run(binary, broker_deployment)
    run(binary, console)
    run(binary, named, ("alpha", "bravo"))
    run(binary, placement)
    run(binary, measurements)
    run(binary, selectors)
    run(binary, initial)
    run(binary, planning)


if __name__ == "__main__":
    main()
