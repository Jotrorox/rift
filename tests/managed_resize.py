#!/usr/bin/env python3
"""Exercise live service-group ceilings, old state images and the first-member alias."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import tempfile

from managed_gyr import Proxy, await_condition, command, free_range
from minecraft import concurrent_action
from proxy import Backend


def scaled(binary, root):
    base = free_range(6)
    extra = f"""managed_state='state.json',
        service_groups={{
          arena={{port_range={{{base + 2},{base + 4}}}, {command()},
            scaling={{min_instances=1,max_instances=1,capacity_per_instance=10,cooldown_ms=60000}}}},
          zoo={{port_range={{{base + 5},{base + 5}}}, {command()}}}
        }}"""
    return Proxy(binary, root, base, "", "arena", extra)


def ceiling(proxy):
    return next(g["max_instances"] for g in proxy.request()["groups"] if g["name"] == "arena")


def limit(proxy, n, minimum=1):
    source = proxy.source.replace("max_instances=1", f"max_instances={n}")
    proxy.path.write_text(source.replace("min_instances=1", f"min_instances={minimum}"))


def live(binary, root):
    proxy = scaled(binary, root)
    with proxy.running():
        original = proxy.wait("arena", "running")
        proxy.request("create arena", success=False)
        later = proxy.state("zoo")["address"]
        with closing(proxy.player("Stayed")) as player:
            assert player.where() == "arena"
            for n in (2, 3):
                limit(proxy, n)
                proxy.request("reload")
                assert ceiling(proxy) == n
                proxy.request("create arena")
                proxy.wait(f"arena-{n}", "running")
                proxy.request("create arena", success=False)
                assert proxy.state("arena")["pid"] == original["pid"]
                assert proxy.state("zoo")["address"] == later
                assert player.where() == "arena"
        # A stopped member still owns a seat. Reject the entire candidate
        # until the operator explicitly removes that registration.
        proxy.request("stop arena-2")
        proxy.wait("arena-2", "stopped")
        limit(proxy, 2)
        proxy.request("reload", success=False)
        assert ceiling(proxy) == 3
        proxy.request("remove arena-2")
        proxy.request("reload")
        assert ceiling(proxy) == 2
        survivor = proxy.state("arena-3")
        proxy.request("stop arena-1")
        proxy.wait("arena", "stopped")
        proxy.request("remove arena-1")
        limit(proxy, 1)
        proxy.request("reload")
        assert ceiling(proxy) == 1
        assert proxy.state("arena-3")["pid"] == survivor["pid"]
        proxy.request("create arena", success=False)
        proxy.request("drain arena-1 on", success=False)
        with closing(proxy.player("AfterShrink")) as player:
            assert player.where() == "arena-3"
    proxy.check()
    with proxy.running():
        assert proxy.wait("arena-3", "running")["address"] == survivor["address"]
        limit(proxy, 2)
        proxy.request("reload")
        proxy.request("create arena")
        replacement = proxy.wait("arena-4", "running")
        assert replacement["address"] == original["address"]
        proxy.request("drain arena-1 on", success=False)
        proxy.request("drain arena-4 on")
        assert proxy.state("arena-4")["draining"] and not proxy.state("arena-3")["draining"]
        proxy.request("drain arena-4 off")
    limit(proxy, 1)
    proxy.check(False)
    limit(proxy, 3, 2)
    proxy.check()
    with proxy.running():
        assert proxy.wait("arena-4", "running")["instance_id"] == 4
        assert proxy.wait("arena-3", "running")["address"] == survivor["address"]
    print("ok live growth, rejected shrink, sparse active slots and replacement identities on restart")


def layout(binary, root):
    base = free_range(3)
    extra = """service_groups={
        arena={port_range={35000,36023},command={'unused'},
            scaling={min_instances=0,max_instances=1,capacity_per_instance=10}},
        zoo={port_range={36024,37047},command={'unused'},
            scaling={min_instances=0,max_instances=1,capacity_per_instance=10}}
    }"""
    proxy = Proxy(binary, root, base, "", "arena", extra)
    proxy.path.write_text(proxy.source.replace("max_instances=1", "max_instances=513"))
    proxy.check(False, timeout=30)
    proxy.path.write_text(proxy.source)
    with proxy.running(startup_timeout=30):
        sizes = {g["name"]: g["reserved_ports"] for g in proxy.request()["groups"]}
        assert sizes == {"arena": 512, "zoo": 512}, sizes
        assert not proxy.request()["servers"]
    print("ok overlapping backend budgets preserve both groups' requested ceilings")


def during_launch(binary, root):
    proxy = scaled(binary, root)
    proxy.source = proxy.source.replace(command(), command("gate"))
    proxy.path.write_text(proxy.source)
    with proxy.running():
        proxy.wait("arena", "starting")
        limit(proxy, 2)
        proxy.request("reload")
        (root / "servers/arena/open").touch()
        proxy.wait("arena", "running")
        assert ceiling(proxy) == 2
        assert len((root / "servers/arena/starts").read_text().splitlines()) == 1
    print("ok ceiling changes during a cold launch preserve the in-flight child")


def legacy(binary, root):
    # The earlier Gyr controller used max_instances as its generation
    # stride. Some replacement labels now coincide with reserved slot keys.
    for ids in ((2,), (5,), (3, 4), (7, 2)):
        case = root / str(ids[0])
        case.mkdir()
        proxy = scaled(binary, case)
        limit(proxy, len(ids), len(ids))
        rows = [dict(name=f"arena-{serial}", group="arena", port=proxy.front + 2 + i,
                     slot="arena" if i == 0 else f"arena-{i + 1}", instance_id=serial,
                     active=True, disabled=False, paused=False, removing=False)
                for i, serial in enumerate(ids)]
        state = case / "state.json"
        image = dict(version=2, slots=rows, slot_count=len(rows), schedule=0, revision=19)
        state.write_text(json.dumps(image))
        if len(ids) == 2:
            duplicate = [dict(row, name="arena-6", instance_id=6) for row in rows]
            state.write_text(json.dumps(dict(image, slots=duplicate)))
            proxy.check(False)
            state.write_text(json.dumps(image))
        before = state.read_bytes()
        proxy.check()
        assert state.read_bytes() == before
        for attempt in range(2):
            with proxy.running():
                for row in rows:
                    old = proxy.wait(row["name"], "running")
                    assert old["slot"] == row["slot"] and old["instance_id"] == row["instance_id"]
                    assert old["address"] == f"127.0.0.1:{row['port']}"
                proxy.request("drain arena-1 on", success=False)
                proxy.request(f"drain {rows[0]['name']} on")
                assert proxy.state(rows[0]["name"])["operator_draining"]
                proxy.request(f"drain {rows[0]['name']} off")
                if attempt == 0:
                    proxy.request("group mode arena dev")
                    limit(proxy, len(ids) + 1, len(ids))
                    proxy.request("reload")
                    proxy.request("create arena")
                    added = next(row for row in proxy.request()["servers"]
                                 if row["group"] == "arena" and row["instance_id"] not in ids)
                    assert added["instance_id"] > max(ids), added
                    proxy.wait(added["name"], "running")
                    limit(proxy, len(ids) + 1, len(ids) + 1)
                else:
                    assert proxy.wait(added["name"], "running")["address"] == added["address"]
    print("ok old v2 registrations survive stride changes, name collisions, reload and restart")


def first(binary, root):
    base = free_range(5)
    with closing(Backend("lobby")) as lobby:
        group = f"""service_groups={{arena={{instances=2,port_range={{{base + 2},{base + 3}}},{command()} }}}}"""
        proxy = Proxy(binary, root, base, f"lobby='127.0.0.1:{lobby.port}'", "lobby", group)
        proxy.path.write_text(proxy.source.replace("backends={", f"backends={{['arena-1']='127.0.0.1:{base + 4}',"))
        proxy.check(False)
        proxy.path.write_text(proxy.source)
        with proxy.running():
            assert proxy.state("arena")["destination"] == "arena-1"
            with closing(proxy.player("Alice")) as alice, closing(proxy.player("Bob")) as bob:
                alice.command("server arena-1")
                alice.moved()
                assert alice.where() == "arena"
                with concurrent_action(proxy.request, "transfer Bob arena-1"):
                    bob.moved()
                assert bob.where() == "arena"
                proxy.request("drain arena-1 on")
                proxy.request("reload")
                assert proxy.state("arena")["draining"] and not proxy.state("arena-2")["draining"]
                with closing(proxy.player("Cara")) as cara:
                    cara.command("server arena")
                    cara.moved()
                    assert cara.where() == "arena-2"
                proxy.request("drain arena-1 off")
                assert not proxy.state("arena")["draining"]
            await_condition(lambda: all(s["players"] == 0 for s in proxy.request()["servers"]))
            proxy.path.write_text(proxy.source.replace(group, """
                network={hub='arena-1', access={['arena-1']={deny={'Denied'}}}},
            """ + group))
            proxy.request("reload")
            with closing(proxy.player("Hub")) as hub:
                hub.command("server arena-2")
                hub.moved()
                hub.command("hub")
                hub.moved()
                assert hub.where() == "arena"
            with closing(proxy.player("Denied")) as denied:
                denied.command("server arena-1")
                assert denied.message() and denied.where() == "lobby"
                denied.command("server arena")
                denied.moved()
                assert denied.where() == "arena-2"
            # A route and a configured fallback may share a physical
            # endpoint. The alias must still try an eligible sibling.
            mapped = proxy.source.replace("public='lobby'", "public={['*']='arena-1',['exact.test']='arena-1'}")
            mapped = mapped.replace(group, "fallbacks={['arena-1']={'arena'}}, " + group)
            mapped = mapped.replace(group, "authentication={allow_offline_hooks=true}, " + group)
            proxy.path.write_text("""
rift.on("handshake", function(p)
    assert(p.default_backend == "arena-1")
    return p.default_backend
end)
rift.on("initial_server", function(p)
    assert(p.default_server == "arena-1")
    if p.name == "Pinned" then return p.default_server end
end)
""" + mapped)
            proxy.request("reload")
            status = proxy.request(endpoint="/api/status")
            assert status["listeners"][0]["default_backend"] == status["routes"][0]["backend"] == "arena-1"
            with closing(proxy.player("Direct")) as one, closing(proxy.player("Pinned")) as two:
                assert one.where() == two.where() == "arena"
            proxy.request("drain arena-1 on")
            with closing(proxy.player("Backup")) as backup:
                assert backup.where() == "arena-2"
        proxy.path.write_text(proxy.source.replace(group, """
            network={initial={'arena-1','arena'}},
            queue={capacity={arena=5,['arena-1']=1}},
        """ + group))
        with proxy.running():
            with closing(proxy.player("Single")) as first_player, closing(proxy.player("Next")) as second:
                assert first_player.where() == "arena" and second.where() == "arena-2"
            proxy.path.write_text(proxy.source.replace(group, "draining={'arena-1'}, network={initial={'arena'}}, " + group))
            proxy.request("reload")
            assert proxy.state("arena")["draining"] and not proxy.state("arena-2")["draining"]
            with closing(proxy.player("Unpinned")) as player:
                assert player.where() == "arena-2"
    print("ok first-member commands, drain, routes, fallbacks and per-member admission")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    binary = parser.parse_args().binary.resolve(strict=True)
    for test in (live, legacy, first, layout, during_launch):
        with tempfile.TemporaryDirectory() as directory:
            test(binary, Path(directory))


if __name__ == "__main__":
    main()
