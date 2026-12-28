#!/usr/bin/env python3
"""Exercise remote service-group scheduling against live Gyr peers and game children.

    python tests/managed_groups.py --binary ./rift

The ingress has no process definitions. The two game hosts supply a local
template and use separate state files, instance trees and game ports.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
import json
from pathlib import Path
from shutil import copytree
import sys

from bus_gyr import binary_argument, HOST, network
from managed_gyr import command, free_range
from managed_peers import crash, demand, login, membership, online, rejected, server, service, state, until
from minecraft import Client, login_start
from proxy import Backend, Player, offline


HOSTS = ("bravo", "charlie")
EXPORT = "groups={arena={controllers={'alpha'}}}"
SLOTS = ("arena", "arena-2", "arena-3", "arena-4")


def source(node, nodes, first, lobby, *, policy="instances=0", shared=False, controls=True, budgets=None):
    ranges = ",".join(
        f"{{peer='{name}',address='{HOST}',port_range={{{start},{start + 1}}}}}"
        for name, start in zip(HOSTS, (first, first + 2))
    )
    launch = template = export = ""
    if node.name in HOSTS:
        export = EXPORT if controls else "groups={arena={}}"
        launch = f"directory='{node.name}/{{name}}',template='game',{command()},"
        template = "templates={game={directory='seed'}},"
        if budgets:
            export += f",capacity={{{budgets[node.name]}}}"
            launch += "reservation_mb=512,"
    storage = ""
    if shared:
        (node.root / f"raft-{node.name}").mkdir(exist_ok=True)
        storage = f"storage_path='raft-{node.name}',bootstrap=true,claims=true,queues=true,"
    return f"""
return {{
  listeners={{play='{HOST}:{node.game}'}}, admin={{listen='{HOST}:{node.admin}'}},
  backends={{lobby='{HOST}:{lobby}'}},
  routes={{play={{lobby='lobby',['*']='arena',['arena-2']='arena-2'}}}},
  fallback=false, shutdown_timeout_ms=1200,
  queue={{capacity={{arena=1}}}}, managed_state='{node.name}.json',
  {template}
  service_groups={{arena={{hosts={{{ranges}}}, {launch} {policy}}}}},
  {membership(node, nodes, f'{export},wait_timeout_ms=4000' if export else 'wait_timeout_ms=4000', storage)}
}}
"""


def configs(nodes, first, lobby, **opts):
    seed = nodes[0].root / "seed"
    seed.mkdir(exist_ok=True)
    (seed / "marker").write_text("trusted game template")
    return {n: source(n, nodes, first, lobby, **opts) for n in nodes}


def check_config(nodes, first, cfg):
    alpha, bravo, _ = nodes
    consumer = cfg[alpha]
    host = cfg[bravo]
    copytree(Path(__file__).resolve().parents[1] / "examples/cluster/lua", alpha.root / "lua")
    for node in nodes:
        (node.root / f"state-{node.name}").mkdir()
        node.check(f'return require("game_hosts")("{node.name}", true)', True)
        node.check(cfg[node], True)
    for node, witness in ((alpha, "bravo"), (bravo, "bravo"), (bravo, "alpha")):
        # A witness can neither host slots nor exercise a control grant.
        storage = f"storage_path='state-{node.name}',bootstrap=true,"
        durable = cfg[node].replace("cluster={", "cluster={" + storage)
        node.check(durable, True)
        node.check(durable.replace(storage, storage + f"witnesses={{'{witness}'}},"), False)
    for invalid in ("", "groups={unknown={}}", "groups={['arena-2']={}}", "groups={arena=true}",
                    "groups={arena={unknown=true}}", "groups={arena={controllers={'bravo'}}}",
                    "groups={arena={controllers={'missing'}}}", "groups={arena={controllers={'alpha','alpha'}}}",
                    "groups={arena={controllers={[2]='alpha'}}}", "groups={arena={controllers='alpha'}}"):
        bravo.check(host.replace(EXPORT + ",", invalid + ("," if invalid else "")), False)
    for old, new in (("peer='bravo'", "peer='unknown'"), ("peer='bravo'", "peer='charlie'"),
                     ("hosts={", "hosts={{},"),
                     ("hosts={", "port_range={29001,29002},hosts={"),
                     ("hosts={", "command={'forbidden'},hosts={"),
                     ("hosts={", "placement='unknown',hosts={"),
                     ("hosts={", "reservation_mb=256,hosts={"),
                     (f"port_range={{{first + 2},{first + 3}}}", f"port_range={{{first},{first + 1}}}"),
                     ("services={wait_timeout_ms=4000}", "services={groups={arena={}}}"),
                     ("services={wait_timeout_ms=4000}", "services={owners={arena='bravo'}}"),
                     ("services={wait_timeout_ms=4000}", "services={owners={['arena-2']='charlie'}}"),
                     ("services={wait_timeout_ms=4000}", "")):
        assert old in consumer
        alpha.check(consumer.replace(old, new), False)
    alpha.check(consumer.replace("instances=0", "scaling={max_instances=1,capacity_per_instance=5}"), True)
    for invalid in ("0.0.0.0", "192.0.2.1", "localhost", "::", "2001:db8::1", "10.0.0.1:42"):
        alpha.check(consumer.replace(f"address='{HOST}'", f"address='{invalid}'"), False)
    for invalid in ("memory_mb=-1", "max_instances=0", "memory_mb=0", "max_instances=1025", "unknown=1024"):
        bravo.check(host.replace(EXPORT, EXPORT + f",capacity={{{invalid}}}"), False)
    for threshold, valid in ((65536, True), (255 * 65535, True), (255 * 65535 + 1, False)):
        scaling = f"scaling={{capacity_per_instance=5,queue_threshold={threshold}}}"
        alpha.check(consumer.replace("instances=0", scaling), valid)
    bravo.check(host.replace("template='game'", "template='game',reservation_mb=0"), False)
    # Private game networks can reuse a port on different machines.
    for node in nodes:
        valid = cfg[node].replace(f"address='{HOST}'", "address='10.1.2.3'", 1)
        valid = valid.replace(f"address='{HOST}'", "address='fd00::4'")
        valid = valid.replace(f"port_range={{{first + 2},{first + 3}}}", f"port_range={{{first},{first + 1}}}")
        node.check(valid, True)
    assert not list(alpha.root.glob("*.json")) and not list(alpha.root.glob("*/*/starts"))
    print("ok group export policy, private bindings, per-host port reuse and configuration validation", flush=True)


def slots(node):
    return {row["name"]: row for row in node.command("cluster")["services"] if row.get("group") == "arena"}


def wait_for_slots(node, status):
    return until(lambda: slots(node), lambda rows: len(rows) == 4 and all(s["status"] == status for s in rows.values()))


def operation(node, name, op):
    return until(lambda: service(node, name), lambda s: s["operation"] == op and s["result"] == "accepted")


def group(node):
    return node.command("groups")["groups"][0]


def wait_count(node, count):
    until(lambda: group(node), lambda g: g["instances"] == count)


def backend_rows(node):
    return {row["name"]: row for row in node.command("status")["backends"] if row["name"].startswith("arena")}


def drain_generations(nodes, first, lobby):
    node, = nodes
    (node.root / "state").mkdir()
    storage = "storage_path='state',bootstrap=true,"
    # Put the two members in the last two backend slots. A replacement
    # must work even when no other slot can accept a new registration.
    cfg = f"""
local backends={{lobby='{HOST}:{lobby}'}}
for i=1,1021 do backends['other'..i]=backends.lobby end
return {{
  listeners={{play='{HOST}:{node.game}'}}, admin={{listen='{HOST}:{node.admin}'}},
  backends=backends, routes={{play={{lobby='lobby',['*']='arena'}}}},
  service_groups={{arena={{instances=2,port_range={{{first},{first + 1}}},{command()}}}}},
  {membership(node, nodes, "", storage)}
}}
"""

    def start():
        node.start(cfg)
        until(lambda: node.command("cluster"), lambda row: row["state"]["ready"])
        until(lambda: node.command("status"), lambda row: row["admission"] != "startup")

    start()
    node.command("drain arena-2 on")
    node.command("reload")
    assert server(node, "arena-2")["operator_draining"]
    node.command("remove arena-2")
    node.command("reload")
    node.command("create arena")
    assert not server(node, "arena-4")["operator_draining"]

    # A committed drain can be replayed while its old slot is empty.
    node.command("cluster cordon arena-4")
    until(lambda: server(node, "arena-4"), lambda row: row["operator_draining"])
    node.command("remove arena-4")
    node.stop()
    cfg = cfg.replace("bootstrap=true", "bootstrap=false")
    start()
    node.command("create arena")
    assert not server(node, "arena-6")["operator_draining"]

    # The high-water mark recovered from the retired second member is 4.
    # The first slot must resume above that mark, in its odd-number sequence.
    # The alias survives retirement. A drain of the first slot's *next*
    # occupant must leave its sibling eligible for a group login.
    node.command("drain arena on")
    node.command("remove arena")
    node.command("create arena", ok=False)
    node.command("drain arena off")
    node.command("create arena")
    node.command("drain arena-5 on")
    node.command("reload")
    rows = backend_rows(node)
    assert rows["arena-5"]["operator_draining"] and not rows["arena-5"]["available"], rows
    assert rows["arena-6"]["available"] and not rows["arena-6"]["group_draining"], rows
    with closing(login(node, "Sibling", "arena")) as player:
        assert player.where() == "arena-6"
    node.command("remove arena-5")
    node.command("create arena")
    assert not server(node, "arena-7")["operator_draining"]

    # The off override belongs to the old occupant too. Once it leaves,
    # the configured slot must stay unavailable until the next deployment.
    node.config.write_text(cfg.replace("backends=backends", "draining={'arena-2'},backends=backends"))
    node.command("reload")
    assert server(node, "arena-6")["operator_draining"]
    node.command("drain arena-6 off")
    assert not server(node, "arena-6")["operator_draining"]
    node.command("stop arena-6")
    state(node, "stopped", "arena-6")
    node.command("remove arena-6")
    node.command("create arena", ok=False)
    node.config.write_text(cfg)
    node.command("reload")
    node.command("create arena")
    assert not server(node, "arena-8")["operator_draining"]
    print("ok local and replicated drains retire with the game in slot 1024", flush=True)


def drain_observers(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    cfg = configs(nodes, first, lobby, shared=True, policy="instances=4")
    for node in nodes:
        node.start(cfg[node])
    wait_for_slots(alpha, "sleeping")
    for node in nodes:
        until(lambda: node.command("cluster"), lambda row: row["state"]["ready"])
        wait_count(node, 4)

    # An observer may see a retirement or skip directly to the new serial.
    alpha.command("drain arena-2 on")
    charlie.command("remove arena-2")
    wait_count(alpha, 3)
    charlie.command("create arena")
    wait_count(alpha, 4)
    assert not server(alpha, "arena-6")["operator_draining"]
    until(lambda: backend_rows(bravo), lambda rows: "arena-6" in rows)
    bravo.command("cluster cordon arena-6")
    for node in nodes:
        until(lambda: server(node, "arena-6"), lambda row: row["operator_draining"])
    charlie.command("remove arena-6")
    charlie.command("create arena")
    for node in nodes:
        until(lambda: backend_rows(node), lambda rows: "arena-10" in rows and not rows["arena-10"]["operator_draining"])

    bravo.command("remove arena")
    bravo.command("create arena")
    for node in nodes:
        until(lambda: backend_rows(node), lambda rows: "arena-5" in rows)
    alpha.command("cluster cordon arena-5")
    for node in nodes:
        rows = until(lambda: backend_rows(node), lambda rows: rows["arena-5"]["operator_draining"])
        assert not rows["arena-10"]["group_draining"], rows
    alpha.command("cluster cordon arena")
    until(lambda: backend_rows(charlie), lambda rows: rows["arena-10"]["group_draining"])
    alpha.command("cluster uncordon arena")
    for node in nodes:
        rows = until(lambda: backend_rows(node), lambda rows: not rows["arena-10"]["group_draining"])
        assert rows["arena-5"]["operator_draining"], rows
    bravo.command("remove arena-5")
    bravo.command("create arena")
    for node in nodes:
        until(lambda: backend_rows(node), lambda rows: "arena-9" in rows and not rows["arena-9"]["operator_draining"])
    print("ok three peers distinguish a group cordon from its first member's drain", flush=True)


def manual(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    cfg = configs(nodes, first, lobby)
    check_config(nodes, first, cfg)
    # Same names, different initial registration count. Nobody may
    # redirect alpha to a game when the owner disagrees about the policy.
    bravo.start(cfg[bravo])
    charlie.start(cfg[charlie])
    alpha.start(cfg[alpha].replace("instances=0", "instances=1"))
    wait_for_slots(alpha, "not_exported")
    rejected(alpha, "Mismatch", "arena")
    alpha.command("create arena", ok=False)
    assert not list(alpha.root.glob("*/*/starts"))
    alpha.stop()
    alpha.start(cfg[alpha])
    rows = wait_for_slots(alpha, "inactive")
    assert [r["owner"] for r in rows.values()] == list(HOSTS) * 2
    assert all(r["can_control"] and not r["active"] for r in rows.values())
    assert group(alpha)["instances"] == 0
    hosts = group(alpha)["hosts"]
    assert [h["peer"] for h in hosts] == list(HOSTS)
    assert all(h["slots"] == 2 and not h["active"] and h["can_control"] and h["can_create"] for h in hosts)
    assert json.loads((alpha.root / "alpha.json").read_text())["slots"] == []
    # The control grant belongs to the ingress only. A game peer cannot
    # operate another host merely because both host the same group.
    online(bravo, "inactive", "arena-2")
    for line in ("create arena charlie", "group stop arena charlie", "group stop arena"):
        bravo.command(line, ok=False)
    alpha.command("create arena unknown", ok=False)
    alpha.command("create arena charlie")
    operation(alpha, "arena-2", "create")
    online(alpha, "sleeping", "arena-2")
    host = group(alpha)["hosts"][1]
    assert host["active"] == 1 and host["operation"] == "create" and host["result"] == "accepted"
    alpha.command("create arena")
    operation(alpha, "arena", "create")
    wait_count(alpha, 2)
    assert server(alpha, "arena")["owner"] == "bravo"
    assert server(alpha, "arena-2")["remote"]
    assert server(charlie, "arena-2")["remote"] is False
    alpha.command("start arena-2")
    operation(alpha, "arena-2", "start")
    pid = state(charlie, "running", "arena-2")["pid"]
    alpha.command("restart arena-2")
    operation(alpha, "arena-2", "restart")
    until(lambda: server(charlie, "arena-2"), lambda s: s["state"] == "running" and s["pid"] != pid)
    online(bravo, "running", "arena-2")
    for line in ("console arena-2 stop", "logs arena-2"):
        bravo.command(line, ok=False)
    assert "queued" in alpha.command("console arena-2 say hello from ingress")
    until(lambda: alpha.command("logs arena-2"), lambda text: "received say hello from ingress" in text)
    for line in ("console arena-2", "logs arena-2 extra", "console arena-2 " + "x" * 4097,
                 "console arena-2 say no\nstop", "backup arena-2", "restore arena-2",
                 "remove arena-2 extra", "create arena-2", "group stop arena-2"):
        alpha.command(line, ok=False)
    alpha.command("stop arena-2")
    operation(alpha, "arena-2", "stop")
    state(charlie, "stopped", "arena-2")
    online(alpha, "blocked", "arena-2")
    rejected(alpha, "Stopped", "arena-2")
    alpha.command("start arena-2")
    operation(alpha, "arena-2", "start")
    online(alpha, "running", "arena-2")
    with closing(login(alpha, "One", "arena")) as first_player:
        assert first_player.where() == "arena"
        demand(bravo, 1, name="arena")
        with closing(login(alpha, "Two", "arena")) as second:
            assert second.where() == "arena-2"
            demand(charlie, 1, name="arena-2")
            for line in ("stop arena-2", "remove arena-2", "restart arena-2"):
                alpha.command(line, ok=False)
            alpha.command("group stop arena charlie")
            operation(alpha, "arena-2", "group stop")
            online(alpha, "blocked", "arena-2")
            assert second.where() == "arena-2"
            rejected(alpha, "Paused", "arena-2")
        state(charlie, "stopped", "arena-2")
        assert first_player.where() == "arena"
        saved = json.loads((alpha.root / "charlie.json").read_text())["slots"]
        assert [x["name"] for x in saved] == ["arena-2", "arena-4"]
        assert saved[0]["paused"] and all(x["owner"] == "charlie" for x in saved)
        charlie.stop()
        online(alpha, "unreachable", "arena-2")
        # A fan-out with an unavailable owner must fail before draining
        # the remaining owner. Stored slots cannot silently change hands.
        alpha.command("group stop arena", ok=False)
        assert not service(bravo, "arena")["paused"] and first_player.where() == "arena"
        path = alpha.root / "charlie.json"
        original = path.read_text()
        path.write_text(original.replace('"owner":"charlie"', '"owner":"bravo"'))
        charlie.check(cfg[charlie], False)
        path.write_text(original)
        charlie.start(cfg[charlie])
        online(alpha, "blocked", "arena-2")
        assert service(alpha, "arena-2")["paused"]
        alpha.command("group start arena charlie")
        operation(alpha, "arena-2", "group start")
        online(alpha, "running", "arena-2")
        first_player.command("server arena-2")
        first_player.moved()
        assert first_player.where() == "arena-2"
        demand(bravo, 0, name="arena")
        demand(charlie, 1, name="arena-2")
    demand(charlie, 0, name="arena-2")
    online(alpha, "running", "arena-2")
    alpha.command("group stop arena")
    for slot in SLOTS[:2]:
        operation(alpha, slot, "group stop")
    until(lambda: group(alpha), lambda g: not g["enabled"])
    state(bravo, "stopped", "arena")
    state(charlie, "stopped", "arena-2")
    alpha.command("group start arena")
    for slot in SLOTS[:2]:
        operation(alpha, slot, "group start")
        online(alpha, "running", slot)
    alpha.command("remove arena-2")
    operation(alpha, "arena-2", "remove")
    online(alpha, "inactive", "arena-2")
    wait_count(alpha, 1)
    assert (alpha.root / "charlie/arena-2/marker").read_text() == "trusted game template"
    assert not (alpha.root / "bravo/arena-2").exists()
    assert not (alpha.root / "alpha").exists()
    for node in nodes:
        node.command("reload")
    # Reject changes to a live contract or a remote-control grant atomically.
    for node, source_ in ((alpha, cfg[alpha].replace("instances=0", "instances=1")),
                          (bravo, cfg[bravo].replace(EXPORT, "groups={arena={}}"))):
        node.config.write_text(source_)
        node.command("reload", ok=False)
        node.config.write_text(cfg[node])
        node.command("reload")
    assert service(alpha, "arena")["can_control"]
    print("ok denied contract mismatch, remote lifecycle, drain, transfer, persistent local ownership and reload", flush=True)


def automatic(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    policy = "scaling={min_instances=0,capacity_per_instance=1,cooldown_ms=1}"
    cfg = configs(nodes, first, lobby, policy=policy, controls=False)
    for node in nodes:
        node.start(cfg[node])
    for node in nodes:
        wait_for_slots(node, "available")
    assert group(alpha)["instances"] == 0
    assert not list(alpha.root.glob("*/*/starts"))
    alpha.command("create arena", ok=False)
    assert all(not h["can_create"] and not h["can_control"] for h in group(alpha)["hosts"])
    assert next(b for b in alpha.command("status")["backends"] if b["name"] == "arena")["available"]
    # A numbered destination cannot force a new registration.
    rejected(alpha, "Direct", "arena-2")
    assert group(alpha)["instances"] == 0
    # Three ingress points may see the same vacant slot. Only its owner
    # accepts a last seat, and every loser retries other members.
    with ExitStack() as live, ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(login, node, f"Play{i}", "arena")
                   for i, node in enumerate((alpha, bravo, charlie, alpha))]
        players = [live.enter_context(closing(f.result(timeout=10))) for f in futures]
        assert {p.where() for p in players} == set(SLOTS)
        for node in nodes:
            wait_count(node, 4)
        for i, slot in enumerate(SLOTS):
            owner = nodes[1 + i % 2]
            demand(owner, 1, name=slot)
            assert server(owner, slot)["reservations"] == 1
            assert len((owner.root / owner.name / slot / "starts").read_text().splitlines()) == 1
        for node in nodes:
            rejected(node, "Overflow", "arena")
        for player in players:
            assert player.where() in SLOTS
    for node in nodes:
        wait_count(node, 0)
    # Registration can continue on a different game host after loss of
    # the nominal group base. No live process is copied or migrated.
    bravo.stop()
    online(alpha, "unreachable", "arena")
    online(alpha, "available", "arena-2")
    assert next(b for b in alpha.command("status")["backends"] if b["name"] == "arena")["available"]
    assert not group(alpha)["hosts"][0]["reachable"]
    with closing(login(alpha, "Away", "arena")) as live:
        replacement = live.where()
        assert replacement not in SLOTS
        row = server(charlie, replacement)
        assert row["slot"] == "arena-2" and row["instance_id"] > len(SLOTS)
        demand(charlie, 1, name=row["slot"])
        pid = row["pid"]
        bravo.start(cfg[bravo])
        online(alpha, "available", "arena")
        assert live.where() == replacement
        assert server(charlie, replacement)["pid"] == pid
        crash(alpha)
        demand(charlie, 1, name=row["slot"], timeout=1)
    # A missing ingress retires only its own holds. Allocation returns to
    # zero when the lease expires.
    wait_count(charlie, 0)
    alpha.start(cfg[alpha])
    wait_for_slots(alpha, "available")
    with closing(login(alpha, "Retry", "arena")) as retry:
        assert retry.where() not in SLOTS
        assert server(bravo, retry.where())["slot"] == "arena"
    wait_count(alpha, 0)
    print("ok parallel zero-to-four allocation, per-game capacity, host outage, lease expiry and scale-in", flush=True)


def elastic_configs(nodes, first, lobby, limit, storage):
    policy = (f"scaling={{min_instances={limit},max_instances={limit},"
              "capacity_per_instance=5,cooldown_ms=100}")
    files = configs(nodes, first, lobby, policy=policy)
    return {n: source.replace("template='game',", f"template='game',storage='{storage}',")
            for n, source in files.items()}


def local_games(node):
    return {s["slot"]: s for s in node.command("servers")["servers"] if not s.get("remote")}


def spare_ports(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    cfg = elastic_configs(nodes, first, lobby, 2, "disposable")
    # Charlie has never come online. Both places can be served by Bravo.
    alpha.start(cfg[alpha])
    bravo.start(cfg[bravo])
    online(alpha, "running", "arena")
    online(alpha, "running", "arena-3")
    view = group(alpha)
    assert view["instances"] == view["max_instances"] == 2, view
    assert [h["slots"] for h in view["hosts"]] == [2, 2]
    alpha.command("create arena bravo", ok=False)
    alpha.config.write_text(cfg[alpha].replace("min_instances=2,max_instances=2", "min_instances=1,max_instances=1"))
    alpha.command("reload", ok=False)
    assert group(alpha)["max_instances"] == 2
    with closing(login(bravo, "Retained", "arena")) as live:
        game = live.where()
        pid = server(bravo, game)["pid"]
        # A minority cannot allocate or advertise a game. The existing
        # player keeps playing, and a restored majority reuses the process.
        alpha.stop()
        online(bravo, "blocked", game)
        assert live.where() == game
        bravo.command("create arena bravo", ok=False)
        alpha.start(cfg[alpha])
        online(alpha, "running", game)
        charlie.start(cfg[charlie])
        online(charlie, "running", "arena-3")
        wait_count(charlie, 2)
        alpha.command("create arena charlie", ok=False)
        assert not local_games(charlie)
        assert live.where() == game and server(bravo, game)["pid"] == pid
    bravo.stop()
    online(alpha, "running", "arena-2")
    online(alpha, "running", "arena-4")
    with closing(login(alpha, "Replaced", "arena")) as live:
        game = live.where()
        pid = server(charlie, game)["pid"]
        bravo.start(cfg[bravo])
        # Saved registrations must never launch on top of the replacement.
        until(lambda: local_games(bravo), lambda rows: not rows, timeout=15)
        assert live.where() == game and server(charlie, game)["pid"] == pid
        assert group(alpha)["instances"] == 2
        until(lambda: list((bravo.root / "bravo").glob("*/starts")), lambda paths: not paths)
    print("ok spare ports, majority loss and recovery, retained players and stale disposable registrations", flush=True)


def single_place(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    cfg = elastic_configs(nodes, first, lobby, 1, "persistent")
    alpha.start(cfg[alpha])
    charlie.start(cfg[charlie])
    online(alpha, "running", "arena-2")
    world = alpha.root / "charlie/arena-2"
    (world / "player-data").write_text("preserve")
    bravo.start(cfg[bravo])
    online(bravo, "running", "arena-2")
    charlie.stop()
    online(alpha, "running", "arena")
    bravo.stop()
    # Both owners have persisted a registration. Concurrent restart must
    # keep one game in reserve without deleting or starting its world.
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda n: n.start(cfg[n]), (bravo, charlie)))
    # The ingress can still hold the previous owner's last heartbeat
    # while the two restarted controllers are reconnecting. Wait for the
    # new local process to agree with the route, checking exclusivity on
    # every observation, including the election interval.
    def converged(pair):
        games, routes = pair
        live = [name for name, rows in games.items() for row in rows.values() if row["pid"] > 0]
        assert len(live) <= 1, pair
        owners = [s["owner"] for s in routes.values() if s["status"] == "running"]
        return (all(len(rows) == 1 for rows in games.values()) and len(live) == 1 and
                owners == live and next(iter(games[live[0]].values()))["state"] == "running")

    until(lambda: ({node.name: local_games(node) for node in (bravo, charlie)}, slots(alpha)), converged)
    for node in (bravo, charlie):
        wait_count(node, 1)
    assert (world / "player-data").read_text() == "preserve"
    assert sum(len(p.read_text().splitlines()) for p in alpha.root.glob("*/*/starts")) == 3
    alpha.command("create arena", ok=False)
    print("ok a single place on two hosts, simultaneous recovery and preservation of both persistent worlds", flush=True)


def legacy_spare(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    cfg = elastic_configs(nodes, first, lobby, 3, "persistent")

    def row(owner, slot, port, serial):
        return dict(owner=owner.name, slot=slot, group="arena", port=port, placement=0, instance_id=serial,
                    name=f"arena-{serial}" if serial else slot, active=bool(serial), disabled=False,
                    paused=False, removing=False)

    # In a three-port layout Bravo's first replacement was arena-4.
    # The newly visible fourth endpoint belongs to Charlie, who starts
    # with no access to Bravo's old, non-replicated controller state.
    for node, rows in ((bravo, [row(bravo, "arena", first, 4), row(bravo, "arena-3", first + 1, 0)]),
                       (charlie, [row(charlie, "arena-2", first + 2, 2)])):
        state = dict(version=2, slots=rows, slot_count=len(rows), schedule=0, revision=3)
        (node.root / f"{node.name}.json").write_text(json.dumps(state))
        node.check(cfg[node], True)
    alpha.start(cfg[alpha])
    charlie.start(cfg[charlie])
    spare = online(alpha, "running", "arena-4")
    assert spare["instance_id"] > 4 and spare["owner"] == "charlie", spare
    bravo.start(cfg[bravo])
    restored = online(alpha, "running", "arena")
    assert restored["instance_name"] == "arena-4" and restored["owner"] == "bravo", restored
    for node in nodes:
        wait_count(node, 3)
        rows = slots(node)
        assert rows["arena-4"]["instance_id"] == spare["instance_id"]
        assert rows["arena"]["instance_id"] == 4
        assert len({s["instance_id"] for s in rows.values() if s["active"]}) == 3
    assert local_games(bravo)["arena"]["address"] == f"{HOST}:{first}"
    assert local_games(charlie)["arena-4"]["address"] == f"{HOST}:{first + 3}"
    print("ok a legacy replacement and a newly visible port on another owner keep distinct identities", flush=True)


def grow_on_hosts(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    files = elastic_configs(nodes, first, lobby, 1, "disposable")
    cfg = {n: text.replace("hosts={", "placement='pack',hosts={") for n, text in files.items()}
    for node in nodes:
        node.start(cfg[node])
    online(alpha, "running", "arena")
    with closing(login(bravo, "Resize", "arena")) as live:
        pid = server(bravo, "arena")["pid"]
        for node in nodes:
            node.config.write_text(cfg[node].replace("min_instances=1,max_instances=1", "min_instances=2,max_instances=2"))
            node.command("reload")
        # With pack, the second port on Bravo wins over the empty host.
        for node in nodes:
            online(node, "running", "arena-3")
            wait_count(node, 2)
        assert not local_games(charlie)
        assert live.where() == "arena" and server(bravo, "arena")["pid"] == pid
        for node in nodes:
            node.config.write_text(cfg[node])
            node.command("reload", ok=False)
            assert group(node)["max_instances"] == 2
    print("ok live distributed growth preserves placement and refuses shrink below active registrations", flush=True)


def cooldown(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    policy = "scaling={min_instances=0,capacity_per_instance=1,cooldown_ms=3500}"
    cfg = configs(nodes, first, lobby, policy=policy)
    cfg[bravo] = cfg[bravo].replace("template='game'", "template='game',start_timeout_ms=1800")
    for node in nodes:
        node.start(cfg[node])
    wait_for_slots(alpha, "available")
    wait_for_slots(bravo, "available")
    # Keep all positions on the same host so its cooldown applies to
    # the next placement. Cancelling must release an unregistered hold.
    alpha.command("group stop arena charlie")
    operation(alpha, "arena-2", "group stop")
    online(bravo, "blocked", "arena-2")
    with closing(login(alpha, "First", "arena")) as first_player:
        assert first_player.where() == "arena"
        with Client(alpha.game, 2, 774, "arena") as client:
            client.send(0, login_start("Abandoned", offline("Abandoned"), 774))
            demand(bravo, 0, 1, name="arena-3", timeout=2)
            assert not service(bravo, "arena-3")["active"]
        demand(bravo, 0, name="arena-3", timeout=2)
        assert not (bravo.root / "bravo/arena-3").exists()
        # A local join during the same cooldown needs a full process
        # startup window after registration. Only one process launches.
        with closing(login(bravo, "Second", "arena")) as second:
            assert second.where() == "arena-3"
            demand(bravo, 1, name="arena-3")
            assert len((bravo.root / "bravo/arena-3/starts").read_text().splitlines()) == 1
            assert first_player.where() == "arena"
    wait_count(alpha, 0)
    assert group(alpha)["hosts"][1]["paused"]
    assert not (charlie.root / "charlie").exists()
    print("ok cancelled and admitted reservations during a host cooldown with a paused peer", flush=True)


def budgets(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    caps = {"bravo": "memory_mb=1024", "charlie": "max_instances=1,memory_mb=4096"}
    cfg = configs(nodes, first, lobby, policy="placement='pack',instances=0", budgets=caps)
    # A local group and a remote pool compete for one common host budget.
    local = f"localgame={{port_range={{{first+4},{first+4}}},instances=0,reservation_mb=512,{command()}}},"
    cfg[bravo] = cfg[bravo].replace("service_groups={", "service_groups={" + local)
    for node in nodes:
        node.start(cfg[node])
    wait_for_slots(alpha, "inactive")
    assert group(alpha)["placement"] == "pack"
    assert [h["memory_limit_mb"] for h in group(alpha)["hosts"]] == [1024, 4096]
    assert [h["instance_limit"] for h in group(alpha)["hosts"]] == [0, 1]
    # Two registrations fill bravo even when their processes are asleep.
    for name in ("arena", "arena-3"):
        alpha.command("create arena")
        operation(alpha, name, "create")
        online(alpha, "sleeping", name)
    host = group(alpha)["hosts"][0]
    assert host["active"] == host["allocated_instances"] == 2 and host["allocated_mb"] == 1024
    bravo.command("create localgame", ok=False)
    alpha.command("create arena")
    operation(alpha, "arena-2", "create")
    online(alpha, "blocked", "arena-4")
    assert not any(h["can_create"] for h in group(alpha)["hosts"])
    alpha.command("create arena", ok=False)
    charlie.command("create arena charlie", ok=False)
    # A persisted registration cannot bypass a tighter budget on restart.
    bravo.stop()
    online(alpha, "unreachable", "arena")
    bravo.check(cfg[bravo].replace("capacity={memory_mb=1024}", "capacity={memory_mb=512}"), False)
    bravo.start(cfg[bravo])
    online(alpha, "sleeping", "arena")
    alpha.command("remove arena-3")
    operation(alpha, "arena-3", "remove")
    online(alpha, "inactive", "arena-3")
    bravo.command("create localgame")
    online(alpha, "blocked", "arena-3")
    host = group(alpha)["hosts"][0]
    assert host["active"] == 1 and host["allocated_instances"] == 2 and host["allocated_mb"] == 1024
    alpha.command("create arena bravo", ok=False)
    bravo.command("remove localgame")
    online(alpha, "inactive", "arena-3")
    assert group(alpha)["hosts"][0]["can_create"]
    print("ok pack placement, host-wide memory and instance limits, release and restart checks", flush=True)


def pressure(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    caps = {"bravo": "memory_mb=512", "charlie": "max_instances=1"}
    cfg = configs(nodes, first, lobby, policy="scaling={min_instances=0,capacity_per_instance=1,cooldown_ms=1}",
                  budgets=caps)
    for node in nodes:
        node.start(cfg[node])
    for node in nodes:
        wait_for_slots(node, "available")
    # Every ingress sees four vacancies but the two physical hosts have
    # headroom for only two processes. Check both direct and remote joins.
    with ExitStack() as live, ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(Player, node.game, f"Seat{i}", 774, "arena")
                   for i, node in enumerate((alpha, bravo, charlie, alpha))]
        players = [live.enter_context(closing(f.result(timeout=10))) for f in futures]
        winners = [p for p in players if p.kicked is None]
        assert len(winners) == 2, [p.kicked for p in players]
        assert {SLOTS.index(p.where()) % 2 for p in winners} == {0, 1}
        for node in nodes:
            wait_count(node, 2)
            for h in group(node)["hosts"]:
                assert h["active"] == h["allocated_instances"] == 1 and h["allocated_mb"] == 512
        assert len(list(alpha.root.glob("*/*/starts"))) == 2
        released = winners[0].where()
        winners[0].close()
        wait_count(alpha, 1)
        online(alpha, "available", released)
        with closing(login(alpha, "Reused", "arena")) as replacement:
            chosen = replacement.where()
            assert chosen != released and chosen != winners[1].where()
            assert SLOTS.index(server(alpha, chosen)["slot"]) % 2 == SLOTS.index(released) % 2
    wait_count(alpha, 0)
    until(lambda: group(alpha), lambda g: all(h["allocated_mb"] == 0 for h in g["hosts"]))
    # Minimums must be able to move to a cheaper eligible host, even
    # when the first slot in the static layout cannot fit at startup.
    for node in nodes:
        node.stop()
    for node in nodes:
        warm = cfg[node].replace("min_instances=0", "min_instances=1")
        node.start(warm.replace("capacity={memory_mb=512}", "capacity={memory_mb=256}"))
    online(alpha, "blocked", "arena")
    online(alpha, "running", "arena-2")
    wait_count(alpha, 1)
    with closing(login(alpha, "Warm", "arena")) as warm:
        assert server(charlie, warm.where())["slot"] == "arena-2"
        rejected(alpha, "Full", "arena")
        assert group(alpha)["hosts"][0]["allocated_instances"] == 0
    print("ok concurrent placement, safe reuse and an automatic minimum away from a full host", flush=True)


def local_member_moves(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    cfg = configs(nodes, first, lobby, policy="instances=2")
    for node in nodes:
        node.start(cfg[node])
    for node in nodes:
        wait_count(node, 2)
    with closing(login(alpha, "One", "arena")) as one, closing(login(bravo, "Two", "arena-2")) as two:
        assert one.where() == "arena" and two.where() == "arena-2"
        # A remote owner receives the pending move on a service heartbeat.
        one.command("server arena-2")
        one.moved()
        demand(charlie, 2, name="arena-2")
        one.command("server arena-1")
        one.moved()
        demand(bravo, 1, name="arena")
        # A player on that owner's own ingress needs the same treatment.
        two.command("queue arena-1")
        assert b"position 1" in two.message()
        two.moved()
        assert one.where() == two.where() == "arena"
        demand(bravo, 2, name="arena")
    print("ok distributed hosts retain existing group seats with local queues", flush=True)


def shared_member_moves(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    cfg = configs(nodes, first, lobby, policy="instances=2", shared=True)
    for node in nodes:
        node.start(cfg[node])
    for node in nodes:
        until(lambda: node.command("cluster"), lambda c: c["queues"]["ready"] and not c["queue_pending"], 15)
        wait_count(node, 2)
    with closing(login(alpha, "One", "arena")) as one, closing(login(charlie, "Two", "arena-2")) as two:
        assert one.where() == "arena" and two.where() == "arena-2"
        one.command("server arena-2")
        one.moved()
        assert one.where() == two.where() == "arena-2"
        demand(charlie, 2, name="arena-2")
        # Two of the group's four configured ports are registered. Having
        # two players on one member must not admit a third through another.
        rejected(bravo, "Extra", "arena")
        # A player outside the group needs a seat. A numbered transfer
        # inside the group can proceed while that first player waits.
        with closing(login(alpha, "Waiting", "lobby")) as waiting:
            waiting.command("queue arena")
            assert b"position 1" in waiting.message()
            until(lambda: alpha.command("cluster"), lambda c: c["queues"]["waiting"] == 1)
            one.command("queue arena-1")
            assert b"position 2" in one.message()
            one.moved()
            assert one.where() == "arena"
            until(lambda: alpha.command("cluster"), lambda c: c["queues"]["waiting"] == 1)
            waiting.command("queue")
            assert b"position 1" in waiting.message()
            assert waiting.where() == "lobby"
        until(lambda: alpha.command("cluster"), lambda c: c["queues"]["waiting"] == 0)
        demand(bravo, 1, name="arena")
        demand(charlie, 1, name="arena-2")
        # A host that reloads a stricter member limit early must still
        # serve under the old policy until the other voters agree.
        index = alpha.command("cluster")["queue_index"]
        for node in (charlie, bravo, alpha):
            node.config.write_text(cfg[node].replace("arena=1", "arena=1,['arena-2']=1"))
            node.command("reload")
            if node is charlie:
                assert node.command("cluster")["queue_pending"]
                one.command("server arena-2")
                one.moved()
                assert one.where() == "arena-2"
                one.command("server arena-1")
                one.moved()
                assert one.where() == "arena"
        for node in nodes:
            until(lambda: node.command("cluster"), lambda c: c["queue_index"] > index and not c["queue_pending"])
        one.command("server arena-2")
        assert b"full" in one.message()
        one.command("queue arena-2")
        assert b"position 1" in one.message()
        until(lambda: alpha.command("cluster"), lambda c: c["queues"]["waiting"] == 1)
        two.close()
        one.moved()
        assert one.where() == "arena-2"
    until(lambda: alpha.command("cluster"), lambda c: c["queues"]["reserved"] == c["queues"]["waiting"] == 0)
    print("ok shared group seat follows a player between hosts and numbered queues", flush=True)


def spare_and_queues(nodes, first, lobby):
    alpha, bravo, charlie = nodes
    policy = "scaling={min_instances=1,spare_instances=1,capacity_per_instance=1,cooldown_ms=400}"
    cfg = configs(nodes, first, lobby, policy=policy, shared=True)
    for node in nodes:
        node.start(cfg[node])
    for node in nodes:
        until(lambda: node.command("cluster"), lambda c: c["queues"]["ready"] and c["claims"]["ready"], 15)
    online(alpha, "running", "arena")
    wait_count(alpha, 1)
    with closing(login(alpha, "First", "arena")) as first_player:
        assert first_player.where() == "arena"
        online(alpha, "running", "arena-2")
        with closing(login(charlie, "Second", "arena")) as second:
            assert second.where() == "arena-2"
            online(alpha, "running", "arena-3")
            with closing(login(bravo, "Third", "arena")) as third:
                assert third.where() == "arena-3"
                online(alpha, "running", "arena-4")
                with closing(login(alpha, "Last", "arena")) as fourth, closing(login(bravo, "Queued", "lobby")) as queued:
                    assert fourth.where() == "arena-4"
                    assert queued.where() == "lobby"
                    queued.command("queue arena")
                    assert b"position 1" in queued.message()
                    until(lambda: charlie.command("cluster"), lambda c: c["queues"]["waiting"] == 1)
                    for peer in nodes:
                        until(lambda: group(peer), lambda g: g["waiting"] == 1)
                    fourth.close()
                    queued.moved()
                    assert queued.where() == "arena-4"
                    demand(charlie, 1, name="arena-4")
                assert first_player.where() == "arena"
        wait_count(alpha, 2)
    wait_count(alpha, 1)
    for peer in nodes:
        until(lambda: group(peer), lambda g: g["waiting"] == 0)
    until(lambda: alpha.command("cluster"), lambda c: c["queues"]["reserved"] == c["queues"]["waiting"] == 0)
    print("ok automatic spare, shared claims, queue dispatch and cross-host retirement", flush=True)


def run(binary, case, names=("alpha", "bravo", "charlie")):
    with network(binary, names) as nodes, closing(Backend("lobby")) as lobby:
        try:
            case(nodes, free_range(5), lobby.port)
            assert not lobby.errors, lobby.errors
        except BaseException:
            for n in nodes:
                if n.log.exists():
                    print(n.log.name, n.log.read_text()[-4000:], file=sys.stderr)
            raise


def main():
    binary = binary_argument()
    run(binary, drain_generations, ("single",))
    run(binary, drain_observers)
    run(binary, manual)
    run(binary, automatic)
    run(binary, spare_ports)
    run(binary, single_place)
    run(binary, legacy_spare)
    run(binary, grow_on_hosts)
    run(binary, cooldown)
    run(binary, budgets)
    run(binary, pressure)
    run(binary, spare_and_queues)
    run(binary, local_member_moves)
    run(binary, shared_member_moves)


if __name__ == "__main__":
    main()
