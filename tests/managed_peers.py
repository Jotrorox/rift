#!/usr/bin/env python3
"""Exercise delegated wake, reservations and failure recovery over authenticated QUIC.

    python -m pip install aioquic==1.2.0
    python tests/managed_peers.py --binary ./rift

Only loopback listeners and private temporary game directories are used.
The managed_gyr child fixture speaks compressed Minecraft login and play.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
import secrets
import sys
import time

from bus_gyr import binary_argument, HOST, network
from managed_gyr import command, free_range
from minecraft import Client, login_start
from proxy import Backend, Player, offline


EXPORTED = "exports={'survival','manual','slow'}"
DELEGATED = "owners={survival='bravo',manual='bravo',slow='bravo',hidden='bravo'}"


def membership(node, nodes, services, storage=""):
    peers = ",".join(f"{n.name}='{HOST}:{n.peer}'" for n in nodes if n is not node)
    return f"""
  cluster={{
    peer='{node.name}', group='worlds', listen='{HOST}:{node.peer}', peers={{{peers}}},
    certificate='{node.name}.pem', private_key='{node.name}.key', ca='ca.pem',
    {storage}
    services={{{services}}},
  }},"""


def high_slots(source, voters=3):
    """Keep live voters at the top of the 255-member roster using idle learners."""
    learners = [f"a{i:03}" for i in range(255 - voters)]
    names = ",".join(f"'{name}'" for name in learners)
    routes = ",".join(f"{name}='{HOST}:{10001 + i}'" for i, name in enumerate(learners))
    return source.replace("peers={", f"learners={{{names}}},peers={{{routes},")


def source(node, nodes, ports, *, wait=5000, queues=False):
    backends = ",".join(f"{name}='{HOST}:{port}'" for name, port in ports.items())
    routes = ",".join(f"{name}='{name}'" for name in ports)
    services, games = DELEGATED, ""
    if node.name == "bravo":
        services = EXPORTED
        games = f"""
  managed_servers={{
    survival={{directory='survival', {command('gate')}, idle_timeout_ms={5000 if queues else 450}}},
    manual={{directory='manual', {command()}, start_on_connect=false}},
    hidden={{directory='hidden', {command()}}},
    slow={{directory='slow', {command('timeout')}, start_timeout_ms=350, restart_retries=0}},
  }},"""
    storage = ""
    if queues:
        storage = f"storage_path='state-{node.name}', bootstrap=true, queues=true, claims=true,"
        (node.root / f"state-{node.name}").mkdir(exist_ok=True)
    cluster = membership(node, nodes, f"{services},wait_timeout_ms={wait}", storage)
    return f"""
return {{
  listeners={{play='{HOST}:{node.game}'}}, admin={{listen='{HOST}:{node.admin}'}},
  backends={{{backends}}}, routes={{play={{ {routes}, ['*']='survival' }}}},
  fallback=false, shutdown_timeout_ms=1500,
  health={{interval_ms=150,timeout_ms=50,unhealthy_threshold=1}},
  {"queue={capacity={survival=1}}," if queues else ""}
  {games}
  {cluster}
}}
"""


def until(get, ready, timeout=10):
    deadline = time.monotonic() + timeout
    while True:
        value = get()
        if ready(value):
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"condition timed out after {timeout}s, last response {value!r}")
        time.sleep(.04)


def service(node, name="survival"):
    return next(row for row in node.command("cluster")["services"] if row["name"] == name)


def online(node, status="sleeping", name="survival"):
    return until(lambda: service(node, name), lambda s: s["status"] == status)


def server(node, name="survival"):
    return next(row for row in node.command("servers")["servers"] if row["name"] == name)


def state(node, status, name="survival"):
    return until(lambda: server(node, name), lambda s: s["state"] == status)


def demand(node, joined, reservations=None, *, name="survival", timeout=10):
    if reservations is None:
        reservations = joined
    return until(lambda: service(node, name),
                 lambda s: (s["players"], s["reservations"]) == (joined, reservations), timeout)


def login(node, name, game="survival"):
    player = Player(node.game, name, 774, game)
    if player.kicked is not None:
        player.close()
        raise AssertionError((node.name, game, player.kicked))
    return player


def rejected(node, name, game="survival"):
    with closing(Player(node.game, name, 774, game)) as player:
        assert player.kicked, (node.name, game, name)


def crash(node):
    node.process.kill()
    assert node.process.wait(timeout=5) != 0
    node.process = None


def check_config(nodes, cfg, ports):
    alpha, bravo, _ = nodes
    consumer, host = cfg[alpha], cfg[bravo]
    for node in nodes:
        node.check(cfg[node], True)
    for invalid in ("exports={'hidden','hidden'}", "exports={hidden=true}",
                    "exports={[2]='survival'}", "exports='survival'", "exports={123}",
                    "exports={'absent'}", "exports={'lobby'}", "exports={'Survival'}",
                    "exports={'manual'},owners={survival='alpha'}", "owners={survival='alpha'}",
                    "exports={'survival'},extra=true"):
        bravo.check(host.replace(EXPORTED, invalid), False)
    group = "service_groups={arena={port_range={32760,32760},command={'unused'}}},"
    for invalid in ("exports={'arena'}", "owners={arena='alpha'}"):
        bravo.check(host.replace(EXPORTED, invalid).replace("return {", "return {" + group), False)
    for invalid in ("owners='bravo'", "owners={'bravo'}", "owners={survival=true}",
                    "owners={survival='alpha'}", "owners={survival='unknown'}",
                    "owners={absent='bravo'}", "owners={survival='Bravo'}"):
        alpha.check(consumer.replace(DELEGATED, invalid), False)
    for invalid in ("0", "86400001", "'500'", "false"):
        alpha.check(consumer.replace("wait_timeout_ms=5000", "wait_timeout_ms=" + invalid), False)
    alpha.check(consumer.replace("services={" + DELEGATED + ",wait_timeout_ms=5000}", "services=false"), False)
    # Private game binds are validated without starting or binding them.
    bind = f"{HOST}:{ports['survival']}"
    for addr in ("10.0.0.7", "172.16.0.1", "172.31.255.2", "192.168.10.3", "[fd00::7]", "[::1]"):
        checked = host.replace(bind, f"{addr}:{ports['survival']}")
        bravo.check(checked, True)
        if addr != "[::1]":
            bravo.check(checked.replace(EXPORTED, "exports={}"), False)
    for addr in ("0.0.0.0", "172.32.0.1", "192.0.2.1", "[::]", "[fe80::7]", "[2001:db8::1]"):
        for node in (alpha, bravo):
            node.check(cfg[node].replace(bind, f"{addr}:{ports['survival']}"), False)
    bravo.check(host.replace(bind, f"localhost:{ports['survival']}"), False)
    assert not list(bravo.root.glob("*/starts"))
    print("ok service names, ownership, private address boundaries and check without launch", flush=True)


def authorization(nodes, cfg):
    alpha, bravo, charlie = nodes
    correct = alpha.env["RIFT_CLUSTER_TOKEN"]
    alpha.env["RIFT_CLUSTER_TOKEN"] = secrets.token_hex(24)
    for node in nodes:
        node.start(cfg[node])
    online(charlie)
    assert not any(peer["connected"] for peer in alpha.command("cluster")["peers"])
    assert service(alpha)["status"] == "unreachable"
    rejected(alpha, "WrongToken")
    assert server(bravo)["state"] == "stopped"
    alpha.stop()
    alpha.env["RIFT_CLUSTER_TOKEN"] = correct
    alpha.start(cfg[alpha])
    for node in nodes:
        until(lambda: node.command("cluster"), lambda c: all(p["connected"] for p in c["peers"]))
    assert online(alpha)["owner"] == "bravo"
    assert alpha.command("servers")["servers"] == []
    for line in ("start survival", "stop survival", "restart survival", "logs survival",
                 "console survival say forged", "backup survival", "restore survival"):
        alpha.command(line, ok=False)
    online(alpha, "not_exported", "hidden")
    online(alpha, "blocked", "manual")
    rejected(alpha, "Hidden", "hidden")
    rejected(charlie, "Manual", "manual")
    assert server(bravo, "hidden")["state"] == server(bravo, "manual")["state"] == "stopped"
    # Even a reachable game on the configured TCP port cannot bypass a
    # refused owner grant.
    bravo.command("start hidden")
    state(bravo, "running", "hidden")
    rejected(alpha, "Unlisted", "hidden")
    bravo.command("stop hidden")
    bravo.command("start manual")
    online(charlie, "running", "manual")
    with closing(login(charlie, "Allowed", "manual")) as p:
        assert p.where() == "manual"
        demand(bravo, 1, name="manual")
    demand(bravo, 0, name="manual")
    bravo.command("stop manual")
    state(bravo, "stopped", "manual")
    print("ok authenticated peers, unexported and manually controlled games, owner-only commands", flush=True)


def shared_wake(nodes, cfg):
    alpha, bravo, charlie = nodes
    with ExitStack() as live, ThreadPoolExecutor(max_workers=3) as pool:
        starts = [pool.submit(login, node, f"Player{i}") for i, node in enumerate(nodes)]
        try:
            demand(bravo, 0, 3)
            bravo.command("stop survival", ok=False)
        finally:
            (bravo.root / "survival/open").touch()
        first, local, last = [live.enter_context(closing(task.result(timeout=10))) for task in starts]
        assert first.where() == local.where() == last.where() == "survival"
        assert len((bravo.root / "survival/starts").read_text().splitlines()) == 1
        demand(bravo, 3)
        assert server(bravo)["players"] == server(bravo)["reservations"] == 3
        assert demand(alpha, 1)["status"] == demand(charlie, 1)["status"] == "running"
        bravo.command("restart survival", ok=False)
        for node, change in ((alpha, (DELEGATED, "owners={survival='charlie'}")),
                             (bravo, (EXPORTED, "exports={'manual'}"))):
            node.command("reload")
            node.config.write_text(cfg[node].replace(*change))
            node.command("reload", ok=False)
            node.config.write_text(cfg[node])
            node.command("reload")
        local.close()
        demand(bravo, 2)
        first.command("server lobby")
        first.moved()
        assert first.where() == "lobby"
        demand(bravo, 1)
        demand(alpha, 0)
        # Repeated renewals must replace, not add to, Charlie's hold.
        time.sleep(1.1)
        assert last.where() == "survival"
        demand(bravo, 1)
        bravo.command("drain survival on")
        online(alpha, "blocked")
        rejected(alpha, "Drained")
        assert last.where() == "survival"
        demand(bravo, 1)
        bravo.command("drain survival off")
        online(alpha, "running")
        first.command("server survival")
        first.moved()
        assert first.where() == "survival"
        demand(bravo, 2)
    demand(bravo, 0)
    state(bravo, "stopped")
    assert (bravo.root / "survival/stopped").is_file()
    bravo.command("stop survival")
    online(charlie, "blocked")
    rejected(charlie, "Disabled")
    bravo.command("start survival")
    state(bravo, "running")
    state(bravo, "stopped")
    print("ok one cold start, local and remote holds, transfer, reload, cordon and idle shutdown", flush=True)


def cancellation(nodes, cfg, ports):
    alpha, bravo, charlie = nodes
    online(alpha)
    gate = bravo.root / "survival/open"
    gate.unlink()
    try:
        # Keep the same process gated across a cancelled transfer, an
        # abandoned initial login and a successful retry on the same seat.
        with closing(login(alpha, "Transfer", "lobby")) as p:
            p.command("server survival")
            demand(bravo, 0, 1)
            state(bravo, "starting")
            assert p.where() == "lobby"
        demand(bravo, 0, timeout=2)
        demand(alpha, 0, timeout=2)
        assert server(bravo)["state"] == "starting"
        with Client(alpha.game, 2, 774) as client:
            client.send(0, login_start("Return", offline("Return"), 774))
            demand(bravo, 0, 1, timeout=2)
        demand(alpha, 0, timeout=2)
        demand(bravo, 0, timeout=2)
        assert server(bravo)["state"] == "starting"
        with ThreadPoolExecutor(max_workers=1) as pool:
            retry = pool.submit(login, alpha, "Return")
            try:
                demand(bravo, 0, 1, timeout=2)
            finally:
                gate.touch()
            with closing(retry.result(timeout=7)) as p:
                assert p.where() == "survival"
                demand(bravo, 1)
    finally:
        gate.touch()
    demand(bravo, 0)
    state(bravo, "stopped")
    rejected(alpha, "BootFailure", "slow")
    state(bravo, "failed", "slow")
    demand(bravo, 0, name="slow")
    demand(alpha, 0, name="slow")
    charlie.stop()
    charlie.start(source(charlie, nodes, ports, wait=150))
    online(charlie)
    gate.unlink()
    try:
        rejected(charlie, "WaitTimeout")
        state(bravo, "starting")
        demand(charlie, 0)
        demand(bravo, 0)
        assert server(bravo)["state"] == "starting"
    finally:
        gate.touch()
    state(bravo, "stopped")
    charlie.stop()
    charlie.start(cfg[charlie])
    online(charlie)
    print("ok cancelled transfer and initial login, retry, owner startup and delegated wait timeouts", flush=True)


def failure_recovery(nodes, cfg):
    alpha, bravo, charlie = nodes
    online(alpha)
    with closing(login(alpha, "Relog")) as old, closing(login(charlie, "Hold")) as other:
        demand(bravo, 2)
        assert old.where() == "survival"
        pid = server(bravo)["pid"]
        crash(alpha)
        alpha.start(cfg[alpha])
        # Fresh process epoch replaces a lost process's nonzero snapshot.
        online(alpha, "running")
        demand(bravo, 1, timeout=4)
        with closing(login(alpha, "Relog")) as fresh:
            assert fresh.where() == other.where() == "survival"
            demand(bravo, 2)
            assert server(bravo)["pid"] == pid
            crash(alpha)
        time.sleep(.6)
        demand(bravo, 2, timeout=1)
        # A dead proxy can no longer renew. Expiration leaves other proxies'
        # players alone even after many more idle periods.
        demand(bravo, 1, timeout=9)
        assert other.where() == "survival"
        assert server(bravo)["pid"] == pid
    demand(bravo, 0)
    state(bravo, "stopped")
    alpha.start(cfg[alpha])
    online(alpha)
    bravo.stop()
    online(alpha, "unreachable")
    rejected(alpha, "OwnerAway")
    bravo.start(cfg[bravo])
    online(alpha)
    with closing(login(alpha, "Restored")) as p:
        assert p.where() == "survival"
        demand(bravo, 1)
        bravo.command("shutdown")
        until(lambda: bravo.command("status"), lambda s: s["draining"])
        assert p.where() == "survival"
    assert bravo.process.wait(timeout=6) == 0
    bravo.process = None
    print("ok crash, rejoin, lease expiry, owner restart, recovery and graceful drain", flush=True)


def kept_restart(nodes, cfg):
    if sys.platform not in ("darwin", "linux"):
        return
    alpha, bravo, charlie = nodes
    online(alpha, "unreachable")
    host = cfg[bravo].replace("directory='survival',", "directory='survival',keep_running=true,keep_timeout_ms=15000,")
    bravo.start(host)
    try:
        online(alpha)
        with closing(login(alpha, "Stay")) as player:
            demand(bravo, 1)
            pid = server(bravo)["pid"]
            crash(bravo)
            online(alpha, "unreachable")
            assert player.where() == "survival"
            # The keeper still accepts TCP. A lost owner's stale readiness
            # cannot authorize a new login to that working endpoint.
            rejected(charlie, "NoOwner")
            bravo.start(host)
            online(alpha, "running")
            demand(bravo, 1)
            attached = server(bravo)
            assert attached["reattached"] and attached["pid"] == pid
            assert player.where() == "survival"
    finally:
        if bravo.process is None:
            bravo.start(host)
        demand(bravo, 0)
        bravo.command("stop survival")
        state(bravo, "stopped")
    print("ok kept world stayed connected through owner replacement, with fresh admission required", flush=True)


def shared_queue(nodes, ports):
    alpha, bravo, charlie = nodes
    for node in nodes:
        node.start(source(node, nodes, ports, queues=True))
    for node in nodes:
        until(lambda: node.command("cluster"), lambda c: c["queues"]["ready"] and c["claims"]["ready"], 15)
    online(alpha)
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(login, alpha, "First")
        try:
            demand(bravo, 0, 1)
            rejected(charlie, "Second")
        finally:
            (bravo.root / "survival/open").touch()
        with closing(task.result(timeout=10)) as player:
            assert player.where() == "survival"
            demand(bravo, 1)
            rejected(bravo, "NoCapacity")
    demand(bravo, 0)
    until(lambda: charlie.command("cluster"), lambda c: c["queues"]["reserved"] == 0)
    with closing(login(charlie, "Next")) as player:
        assert player.where() == "survival"
    demand(bravo, 0)
    print("ok delegated wake shares the committed queue with local and remote players", flush=True)


def maximum_snapshot(binary):
    # Maximum-length names, all backend slots and a snapshot larger than
    # one QUIC datagram. Reverse the declaration order on the owner.
    with network(binary, ["alpha", "bravo"]) as nodes:
        alpha, bravo = nodes
        # Check ports in small batches so the fixture works with a 1024-fd limit.
        available = set()
        while len(available) < 1024:
            count = min(64, 1024 - len(available))
            first = free_range(count)
            available.update(range(first, first + count))
        ports = {f"world_{i:026}": port for i, port in enumerate(sorted(available))}
        target = next(reversed(ports))
        for node in nodes:
            names = list(reversed(ports)) if node is bravo else list(ports)
            servers = ",".join(f"{key}='{HOST}:{ports[key]}'" for key in names)
            games = ""
            if node is bravo:
                services = "exports={" + ",".join(f"'{key}'" for key in names) + "}"
                defs = ",".join(f"{key}={{directory='{key}',command={{'unused'}}}}" for key in names)
                games = "managed_servers={" + defs + "},"
            else:
                services = "owners={" + ",".join(f"{key}='bravo'" for key in names) + "}"
            storage = f"storage_path='state-{node.name}',bootstrap=true,"
            (node.root / f"state-{node.name}").mkdir()
            node.start(high_slots(f"""
return {{
  listeners={{play='{HOST}:{node.game}'}}, admin={{listen='{HOST}:{node.admin}'}},
  backends={{{servers}}}, routes={{play='{target}'}},
  {games}
  {membership(node, nodes, services, storage)}
}}
""", voters=2))
        online(alpha, "sleeping", target)
        assert [node.command("cluster")["slot"] for node in nodes] == [254, 255]
        bravo.command(f"stop {target}")
        online(alpha, "blocked", target)
        rows = alpha.command("cluster")["services"]
        assert len(rows) == len(ports)
        assert [r["name"] for r in rows if r["status"] != "sleeping"] == [target]
    print("ok maximum snapshot with 1024 independent 32-byte names on remote route 254", flush=True)


def main():
    binary = binary_argument()
    maximum_snapshot(binary)
    for queues in (False, True):
        with network(binary, ["alpha", "bravo", "charlie"]) as nodes, closing(Backend("lobby")) as lobby:
            start = free_range(4)
            games = ["survival", "manual", "hidden", "slow"]
            ports = dict(zip(games, range(start, start + len(games))), lobby=lobby.port)
            for name in games:
                (nodes[0].root / name).mkdir()
            try:
                if queues:
                    shared_queue(nodes, ports)
                else:
                    cfg = {n: source(n, nodes, ports) for n in nodes}
                    check_config(nodes, cfg, ports)
                    authorization(nodes, cfg)
                    shared_wake(nodes, cfg)
                    cancellation(nodes, cfg, ports)
                    failure_recovery(nodes, cfg)
                    kept_restart(nodes, cfg)
                assert not lobby.errors, lobby.errors
            except BaseException:
                for n in nodes:
                    if n.log.exists():
                        print(n.log.name, n.log.read_text()[-4000:], file=sys.stderr)
                raise


if __name__ == "__main__":
    main()
