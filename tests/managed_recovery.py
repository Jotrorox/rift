#!/usr/bin/env python3
"""Check automatic recovery from managed game crashes with real children.

    python tests/managed_recovery.py --binary ./rift
    python tests/managed_recovery.py --binary ./rift --quic
"""
import argparse
import json
import tempfile
import time
from contextlib import closing
from pathlib import Path

from managed_gyr import Proxy, await_condition, command, free_range
from proxy import Player


def arena(binary, root, *, slots=1, minimum=1, cooldown=100, storage="disposable", retries=0, mode="normal"):
    port = free_range(slots + 2)
    (root / "seed").mkdir()
    (root / "seed/map").write_text("fresh")
    extra = f"""
    templates={{game={{directory='seed'}}}}, managed_state='state.json',
    service_groups={{arena={{
        template='game',storage='{storage}',port_range={{{port + 2},{port + 1 + slots}}},
        {command(mode)},restart_retries={retries},restart_delay_ms=450,
        scaling={{min_instances={minimum},capacity_per_instance=10,cooldown_ms={cooldown}}}
    }}}}
    """
    return Proxy(binary, root, port, "", "arena", extra)


def full_group(binary, root):
    proxy = arena(binary, root, retries=1)
    old = root / "servers/arena"
    with proxy.running():
        proxy.wait("arena", "running")
        (old / "map").write_text("played")
        proxy.request("console arena crash")
        assert not proxy.wait("arena", "failed")["restart_exhausted"]
        retried = proxy.wait("arena", "running")
        assert retried["restart_attempts"] == 1 and (old / "map").read_text() == "played"
        proxy.request("console arena crash")
        new = proxy.wait("arena-2", "running")
        assert new["restart_attempts"] == 0 and new["address"] == retried["address"]
        assert new["instance_id"] == 2 and not old.exists()
        assert (root / "servers/arena-2/map").read_text() == "fresh"
        proxy.request("stop arena", success=False)
        with closing(proxy.player("Rejoined")) as player:
            assert player.where() == "arena-2"
    with proxy.running():
        assert proxy.wait("arena-2", "running")["instance_id"] == 2
        assert proxy.request()["groups"][0]["instances"] == 1
    print("ok retries preserve the game, exhaustion frees the only slot and the replacement survives restart")


def spare_slot(binary, root):
    proxy = arena(binary, root, slots=2, cooldown=500)
    old = root / "servers/arena"
    with proxy.running():
        first = proxy.wait("arena", "running")
        proxy.request("console arena crash")
        # Register on the spare port before retiring the failed game.
        await_condition(lambda: proxy.state("arena-2"))
        assert proxy.state("arena")["restart_exhausted"] and old.exists()
        new = proxy.wait("arena-2", "running")
        assert new["address"] != first["address"]
        with closing(proxy.player("OnSpare")) as player:
            await_condition(lambda: not old.exists())
            assert player.where() == "arena-2"
            assert proxy.request()["groups"][0]["instances"] == 1
            assert proxy.state("arena-2")["pid"] == new["pid"]
    print("ok a spare slot serves players while the previous game retires")


def simultaneous_failures(binary, root):
    proxy = arena(binary, root, slots=3, minimum=3, cooldown=300)
    original = ("arena", "arena-2", "arena-3")
    with proxy.running():
        proxy.request("group mode arena dev")
        for name in original:
            proxy.wait(name, "running")
            proxy.request(f"console {name} crash")
            proxy.wait(name, "failed")
        proxy.request("group mode arena active")
        # Reuse the first vacancy promptly, even if several siblings died
        # together. Count their simultaneous losses as one outage.
        await_condition(lambda: proxy.state("arena-4"))
        assert proxy.state("arena-2")["restart_exhausted"]
        for name in ("arena-4", "arena-5", "arena-6"):
            proxy.wait(name, "running")
        assert all(not (root / "servers" / name).exists() for name in original)
    print("ok concurrent crashes restore capacity as each slot becomes available")


def starting_sibling(binary, root):
    proxy = arena(binary, root, slots=2, mode="gate")
    games = root / "servers"
    with proxy.running():
        await_condition((games / "arena/starts").exists)
        (games / "arena/open").touch()
        ready = proxy.wait("arena", "running")
        proxy.request("create arena")
        await_condition((games / "arena-2/starts").exists)
        time.sleep(.4)
        assert proxy.state("arena")["pid"] == ready["pid"]
        assert proxy.state("arena-2")["state"] == "starting"
        (games / "arena-2/open").touch()
        await_condition(lambda: not (games / "arena-2").exists())
        assert proxy.state("arena")["pid"] == ready["pid"]
    print("ok scale-down waits for the later slot to finish starting and keeps the ready game")


def operator_controls(binary, root):
    proxy = arena(binary, root, minimum=0, storage="ephemeral")
    old = root / "servers/arena"
    with proxy.running():
        proxy.request("group mode arena dev")
        proxy.request("create arena")
        proxy.wait("arena", "running")
        proxy.request("console arena crash")
        proxy.wait("arena", "failed")
        time.sleep(.4)
        assert proxy.state("arena")["restart_exhausted"]
        proxy.request("stop arena")
        proxy.request("group mode arena active")
        time.sleep(.4)
        assert not proxy.state("arena")["automatic_enabled"]
        proxy.request("group mode arena dev")
        proxy.request("start arena")
        proxy.wait("arena", "running")
        proxy.request("console arena crash")
        proxy.wait("arena", "failed")
        proxy.request("group mode arena active")
        await_condition(lambda: not proxy.state("arena"))
        assert proxy.request()["groups"][0]["instances"] == 0
        assert (old / "rift-server.log").is_file() and not list(old.glob(".rift-run-*"))
        time.sleep(.25)
        with closing(proxy.player("NextMatch")) as player:
            assert player.where() == "arena-2"
    print("ok development mode and manual stop protect the registration, zero demand leaves the pool empty")


def protected_files(binary, root, storage):
    proxy = arena(binary, root, slots=2, storage=storage)
    old = root / "servers/arena"
    with proxy.running():
        proxy.wait("arena", "running")
        if storage == "disposable":
            (old / ".rift-instance").write_text("foreign")
        (old / "map").write_text("preserve")
        proxy.request("console arena crash")
        proxy.wait("arena-2", "running")
        time.sleep(.4)
        assert proxy.state("arena")["restart_exhausted"]
        assert (old / "map").read_text() == "preserve"
    print("ok the scaler preserves", "persistent worlds" if storage == "persistent" else "unowned directories")


def repeated_failure(binary, root):
    proxy = arena(binary, root, cooldown=125, mode="fail")

    def retired(generation):
        state = root / "state.json"
        if not state.exists():
            return False
        row, = json.loads(state.read_text())["slots"]
        return row["instance_id"] == generation and not row["active"] and not row["removing"]

    with proxy.running():
        await_condition(lambda: retired(4), timeout=12)
        # The fourth delay is a full second. A login during this interval
        # must not bypass backoff just because no member is registered.
        start = time.monotonic()
        proxy.path.write_text(proxy.source.replace(command("fail"), command()))
        proxy.request("reload")
        with closing(Player(proxy.front, "Early", 774)) as player:
            assert player.kicked
        await_condition(lambda: proxy.state("arena-5"))
        assert time.monotonic() - start >= .7
        proxy.wait("arena-5", "running")
    print("ok broken templates back off across empty intervals and recover after a launch fix")


def remote_recovery(nodes, first, lobby):
    from managed_groups import configs, group, wait_count
    from managed_peers import crash, demand, login, online, server, state, until

    alpha, bravo, charlie = nodes
    policy = "scaling={min_instances=1,max_instances=2,capacity_per_instance=10,cooldown_ms=100}"
    cfg = configs(nodes, first, lobby, policy=policy)
    for node in nodes:
        node.start(cfg[node].replace("template='game',", "template='game',storage='disposable',restart_retries=0,"))
    online(alpha, "running", "arena")
    # Wait for both owners to agree on the initial placement before
    # dropping the ingress. A heartbeat can still describe the previous
    # occupant of a slot after concurrent startup has settled locally.
    online(charlie, "running", "arena")
    online(bravo, "available", "arena-2")
    wait_count(charlie, 1)
    old = bravo.root / "bravo/arena"
    with closing(login(alpha, "Leased", "arena")) as player:
        assert player.where() == "arena"
        demand(bravo, 1, name="arena")
        crash(alpha)
        bravo.command("console arena crash")
        assert state(bravo, "failed", "arena")["restart_exhausted"]
        games = until(lambda: charlie.command("servers")["servers"],
                      lambda rows: any(s["slot"] == "arena-2" and s["state"] == "running" for s in rows))
        replacement = next(s for s in games if s["slot"] == "arena-2")
        online(bravo, "running", "arena-2")
        assert server(bravo, "arena")["reservations"] == 1 and old.exists()
        wait_count(bravo, 1)
        await_condition(lambda: not old.exists())
        assert group(bravo)["hosts"][0]["allocated_instances"] == 0
        assert server(charlie, replacement["name"])["pid"] == replacement["pid"]
    print("ok the owning host waits for a lost ingress lease while another host replaces the game")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    parser.add_argument("--quic", action="store_true")
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    if args.quic:
        from managed_groups import run
        run(binary, remote_recovery)
        return
    for case in (full_group, spare_slot, simultaneous_failures, starting_sibling, operator_controls, repeated_failure):
        with tempfile.TemporaryDirectory() as work:
            case(binary, Path(work))
    for storage in ("persistent", "disposable"):
        with tempfile.TemporaryDirectory() as work:
            protected_files(binary, Path(work), storage)


if __name__ == "__main__":
    main()
