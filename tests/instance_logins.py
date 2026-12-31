#!/usr/bin/env python3
"""Exercise issued credentials with disposable loopback games and a real QUIC client."""
import asyncio
import json
import os
from pathlib import Path
import signal
import socket
import sys
import time

from bus_gyr import (HOST, OK, binary_argument, failure, frame, high_slot_members, network, publish, read_frame,
                     request, send_one, service, string, subscribe, unpack_message)
from cluster_membership import closed_ports
from cluster_streams import converge
from managed_gyr import free_range
from managed_peers import crash, membership, online, state, until


def game(path):
    identity = {key: value for key, value in os.environ.items()
                if key.startswith(("RIFT_SERVER_", "RIFT_BUS_"))}
    assert "RIFT_ADMIN_TOKEN" not in os.environ and "RIFT_TEST_BUS" not in os.environ
    # Out-of-band test fixture. Never put the credentials in the game tree.
    dest = Path(path) / (identity["RIFT_SERVER_NAME"] + ".identity")
    temp = dest.with_suffix(".temporary")
    with socket.create_server((HOST, int(identity["RIFT_SERVER_PORT"]))):
        temp.write_text(json.dumps({**identity, "pid": os.getpid()}))
        temp.replace(dest)
        for message in sys.stdin:
            if message.strip() == "stop":
                break


def launch(node):
    command = ",".join(json.dumps(arg) for arg in (sys.executable, str(Path(__file__).resolve()),
                                                "--game-child", str(node.root)))
    return (f"command={{{command}}},autostart=true,start_timeout_ms=5000,stop_timeout_ms=800,"
            "env={RIFT_SERVER_NAME='forged',RIFT_BUS_ADDRESS='forged',RIFT_BUS_ADDRESSES='forged',"
            "RIFT_SERVER_GROUP='forged',RIFT_BUS_TOKEN='forged'},"
            "messaging={preset='backend',publish={'game.login'},subscribe={'game.login'}}")


async def identity(node, name, group="", before=None, reattached=False, alternates=()):
    end = time.monotonic() + 8
    while time.monotonic() < end:
        servers = node.command("servers")["servers"]
        entry = next((game for game in servers if game["name"] == name), {})
        if entry.get("state") == "running" and entry.get("reattached") == reattached:
            # The console can report readiness before the child writes its record.
            try:
                value = json.loads((node.root / f"{name}.identity").read_text())
            except (FileNotFoundError, json.JSONDecodeError):
                value = None
            if value and (before is None or value["pid"] != before["pid"]):
                break
        await asyncio.sleep(.04)
    else:
        raise AssertionError((name, servers, node.log.read_text()))
    assert value["RIFT_SERVER_NAME"] == name and value["RIFT_SERVER_GROUP"] == group
    assert value["RIFT_BUS_ADDRESS"] == f"{HOST}:{node.bus}"
    assert value["RIFT_BUS_SERVER_NAME"] == "localhost"
    if alternates:
        assert value["RIFT_BUS_ADDRESSES"] == ",".join(f"{HOST}:{n.bus}" for n in (node, *alternates))
    else:
        assert "RIFT_BUS_ADDRESSES" not in value
    cert = Path(value["RIFT_BUS_CERT"])
    assert cert.is_absolute() and cert.name == "rift-bus.pem"
    assert cert.read_bytes() == (node.root / ("ca.pem" if alternates else f"{node.name}.pem")).read_bytes()
    assert value["RIFT_BUS_TOKEN"].startswith(f"ri2.{name}.")
    assert value["RIFT_BUS_TOKEN"] not in node.log.read_text()
    if before:
        assert value["RIFT_BUS_TOKEN"] != before["RIFT_BUS_TOKEN"]
    return value


async def refused(node, env):
    async with node.client(None) as client:
        try:
            result = await send_one(client, frame(1, string(env["RIFT_BUS_TOKEN"])))
        except asyncio.IncompleteReadError:
            return
        assert result != OK


async def automatic(node):
    first = free_range(3)
    (node.root / "game").mkdir()
    config = f"""managed_servers={{lobby={{directory='game',{launch(node)}}}}},
    service_groups={{arena={{instances=2,port_range={{{first + 1},{first + 2}}},{launch(node)}}}}},"""
    source = node.source(callback=config, backend=first)
    node.check(source, True)
    node.check(source.replace("preset='backend'", "preset='invalid'"), False)
    node.check(source.replace("subscribe={'game.login'}", "subscribe={'_INBOX.>'}"), False)
    node.check(source.replace('name="viewer"', 'name="server.lobby"'), False)
    node.check(source.replace("messaging={preset=", "messaging={players=true,preset="), False)
    solo = source[:source.index("    principals =")] + source[source.index("    subscriptions ="):]
    node.check(solo, True)
    node.check(solo.replace("    listen =", "    advertise ="), False)
    node.start(source)
    lobby = await identity(node, "lobby")
    arena = await identity(node, "arena", "arena")
    other = await identity(node, "arena-2", "arena")
    assert len({v["RIFT_BUS_TOKEN"] for v in (lobby, arena, other)}) == 3
    node.env["INSTANCE"] = other["RIFT_BUS_TOKEN"]
    async with node.client("INSTANCE") as client, node.client() as observer:
        assert isinstance(await service(client, "rift.perms.revision"), int)
        failure(await request(client, "rift.control.status", b"{}"), 1)
        failure(await request(client, "rift.perms.sync", b"{}"), 1)
        failure(await send_one(client, frame(6, string("_INBOX.server.arena.>"), string(""))), 1)
        _inbox, _hold = await subscribe(client, "_INBOX.server.arena-2.>")
        changes, _events = await subscribe(observer, "rift.events.servers")
        await service(client, "rift.server.state", {"server": "arena", "state": "playing"}, ok=False)
        await service(client, "rift.server.state", {"state": "Stopped"}, ok=False)
        await service(client, "rift.server.state", {"properties": {"bad key": "x"}}, ok=False)
        failure(await send_one(client, frame(5, string("rift.server.state"), string(""),
                                             b'{"state":"private diagnostic"}')), 2)
        log = node.log.read_text()
        assert log.count("refused rift.server.state from server.arena-2") == 4, log
        assert "private diagnostic" not in log
        data = {"state": "playing", "properties": {"map": "Dunes", "mode": "solo"}, "draining": True}
        result = await service(client, "rift.server.state", data)
        assert result == {**data, "server": "arena-2", "self_draining": True}, result
        event = json.loads(unpack_message(await read_frame(changes))[2])
        assert event == {**data, "server": "arena-2", "event": "state"}, event
        await publish(client, "rift.server.state", b'{"properties":{"map":null}}')
        rows = await service(client, "rift.network.servers", {"server": "arena-2"})
        assert len(rows) == 1 and rows[0]["self_draining"] and rows[0]["properties"] == {"mode": "solo"}, rows
        assert rows[0]["service_state"] == "playing"
        node.command("drain arena-2 on")
        reply = await service(client, "rift.server.state", {"draining": False, "state": None, "replace": True})
        assert reply["draining"] and not reply["self_draining"] and reply["properties"] == {} and reply["state"] is None
        node.command("drain arena-2 off")
        node.command("remove arena-2")
        await asyncio.wait_for(client.wait_closed(), 4)
    await refused(node, other)
    node.command("create arena")
    replacement = await identity(node, "arena-4", "arena", before=other)
    node.command("stop arena-2", ok=False)
    await refused(node, other)
    node.env["INSTANCE"] = replacement["RIFT_BUS_TOKEN"]
    async with node.client("INSTANCE") as client:
        report = await service(client, "rift.server.state")
        assert report["server"] == "arena-4" and not report["self_draining"]
        _inbox, _hold = await subscribe(client, "_INBOX.server.arena-4.>")
        node.config.write_text(source.replace("'game.login'", "'game.second'"))
        node.command("reload")
        await asyncio.wait_for(client.wait_closed(), 4)
    async with node.client("INSTANCE") as client:
        failure(await request(client, "game.login", b"{}"), 1)
        await publish(client, "game.second", b"allowed")
    node.stop()
    print("ok: bound server identities, private inboxes, self-drain, state events, retirement and ACL reload")


async def kept(node):
    if os.name != "posix":
        return
    (node.root / "kept").mkdir()
    spec = f"directory='kept',keep_running=true,keep_timeout_ms=5000,{launch(node)}"
    source = node.source(callback=f"managed_servers={{lobby={{{spec}}}}},", backend=free_range(1))
    node.start(source)
    first = await identity(node, "lobby")
    node.stop()
    node.start(source)
    reattached = await identity(node, "lobby", reattached=True)
    assert reattached == first
    node.env["INSTANCE"] = first["RIFT_BUS_TOKEN"]
    async with node.client("INSTANCE") as client:
        assert (await service(client, "rift.server.state", {"state": "idle"}))["state"] == "idle"
    node.command("stop lobby")
    end = time.monotonic() + 5
    while node.command("servers")["servers"][0]["state"] != "stopped":
        assert time.monotonic() < end
        await asyncio.sleep(.05)
    await refused(node, first)
    node.command("start lobby")
    await identity(node, "lobby", before=first)
    await refused(node, first)
    node.command("shutdown all")
    node.process.wait(timeout=8)
    print("ok: authenticated keeper reattachment preserves live login and rotates on restart")


async def failover(nodes):
    owner, alternate, mismatched = nodes
    members = high_slot_members(nodes)
    (owner.root / "shared").mkdir()
    port = free_range(1)
    addresses = ",".join(f"'{HOST}:{n.bus}'" for n in nodes[1:])
    config = owner.source(
        callback=f"managed_servers={{lobby={{directory='shared',{launch(owner)}}}}},",
        cluster=membership(owner, members, "exports={'lobby'}"),
        extra=f"ca='ca.pem',failover={{{addresses}}},", backend=port)
    grants = "{preset='backend',publish={'game.login'},subscribe={'game.login'}}"

    def settings(node, acl):
        return node.source(cluster=membership(node, members, "owners={lobby='owner'}"), backend=port,
                           extra=f"delegated={{lobby={acl}}},")

    follower = settings(alternate, grants)
    owner.check(config.replace(addresses, "'localhost:0'"), False)
    owner.check(config.replace(addresses, "'example:22,another:7443'"), False)
    owner.check(config.replace(addresses, addresses + "," + addresses), False)
    # The game's independent address list is bounded by the launch
    # environment. This limit must never cap the owner's broker route.
    endpoints = [f"'{HOST}:{31000 + n}'" for n in range(31)]
    owner.check(config.replace(addresses, ",".join(endpoints[:30])), True)
    owner.check(config.replace(addresses, ",".join(endpoints)), False)
    alternate.check(follower.replace("owners={lobby='owner'}", "owners={}"), False)
    alternate.start(follower)
    mismatched.start(settings(mismatched, grants.replace("game.login", "game.>")))
    owner.start(config)
    first = await identity(owner, "lobby", alternates=nodes[1:])
    for node in nodes[1:]:
        online(node, "running", "lobby")
        route = until(lambda: node.command("cluster")["peers"][-1], lambda row: row["connected"])
        assert route["name"] == owner.name and route["slot"] == len(members), route
        node.env["INSTANCE"] = first["RIFT_BUS_TOKEN"]
    # A configured peer with broader grants must not gain access to this login.
    await refused(mismatched, first)
    async with alternate.client("INSTANCE") as client:
        assert isinstance(await service(client, "rift.perms.revision"), int)
        failure(await request(client, "rift.control.status", b"{}"), 1)
        await publish(client, "game.login", b"secondary")
        result = await service(client, "rift.server.state", {"state": "playing", "properties": {"map": "Hill"}})
        assert result["state"] == "playing"
        for node in (owner, mismatched):
            until(lambda: node.command("status")["backends"][0],
                  lambda b: b.get("service_state") == "playing" and b["properties"] == {"map": "Hill"})
        # Revocations also close subscriptions authenticated on another broker.
        owner.config.write_text(config.replace("game.login", "game.other"))
        owner.command("reload")
        await asyncio.wait_for(client.wait_closed(), 5)
    await refused(alternate, first)
    alternate.config.write_text(follower.replace("game.login", "game.other"))
    alternate.command("reload")
    async with alternate.client("INSTANCE") as client:
        await publish(client, "game.other", b"matching grants")
        owner.command("stop lobby")
        await asyncio.wait_for(client.wait_closed(), 5)
    await refused(alternate, first)
    until(lambda: owner.command("servers")["servers"][0], lambda row: row["state"] == "stopped")
    owner.command("start lobby")
    second = await identity(owner, "lobby", before=first, alternates=nodes[1:])
    online(alternate, "running", "lobby")
    await refused(alternate, first)
    alternate.env["INSTANCE"] = second["RIFT_BUS_TOKEN"]
    async with alternate.client("INSTANCE") as client:
        assert isinstance(await service(client, "rift.perms.revision"), int)
        owner.stop()
        await asyncio.wait_for(client.wait_closed(), 6)
    await refused(alternate, second)
    print("ok: final owner slot, broker failover, matching grants, report relay and remote revocation")


async def kept_cluster(nodes, mismatched=False):
    owner, alternate, third = nodes
    for node in nodes:
        (node.root / f"state-{node.name}").mkdir()

    def cluster(node, services):
        return membership(node, nodes, services, f"storage_path='state-{node.name}',bootstrap=true,")

    port = free_range(1)
    (owner.root / "shared").mkdir()
    spec = f"directory='shared',keep_running=true,keep_timeout_ms=60000,{launch(owner)}"
    addresses = ",".join(f"'{HOST}:{n.bus}'" for n in nodes[1:])
    config = owner.source(
        callback=f"managed_servers={{lobby={{{spec}}}}},", backend=port,
        cluster=cluster(owner, "exports={'lobby'}"), extra=f"ca='ca.pem',failover={{{addresses}}},")
    grants = "{preset='backend',publish={'game.login'},subscribe={'game.login'}}"
    sources = {owner: config}
    for node in nodes[1:]:
        acl = grants.replace("game.login", "game.>") if mismatched and node is third else grants
        sources[node] = node.source(cluster=cluster(node, "owners={lobby='owner'}"), backend=port,
                                    extra=f"delegated={{lobby={acl}}},")
        node.start(sources[node])
    owner.start(config)
    leader = await converge(nodes)
    if leader is not owner:
        leader.command("cluster transfer-leader owner")
        until(lambda: owner.command("cluster")["state"], lambda s: s["ready"] and s["leader"] == "owner")
        await converge(nodes)
    first = await identity(owner, "lobby", alternates=nodes[1:])
    for node in nodes[1:]:
        online(node, "running", "lobby")
        node.env["INSTANCE"] = first["RIFT_BUS_TOKEN"]
    restart = {node: source.replace("bootstrap=true", "bootstrap=false") for node, source in sources.items()}
    return first, restart, port


async def kept_failover(nodes):
    """Keep a launch alive across an election without extending service authority."""
    owner, alternate, third = nodes
    first, restart, port = await kept_cluster(nodes, mismatched=True)
    async with alternate.client("INSTANCE", idle_timeout=20) as client:
        messages, _hold = await subscribe(client, "game.login")
        crash(owner)
        await converge(nodes[1:])
        online(alternate, "unreachable", "lobby")
        # Exceed the original owner reply's entire lifetime. Only the
        # detached keeper can confirm that this is still the same launch.
        await asyncio.sleep(3.2)
        await publish(client, "game.login", b"existing")
        assert unpack_message(await read_frame(messages))[2] == b"existing"
        await refused(third, first)
        async with alternate.client("INSTANCE") as fresh:
            await publish(fresh, "game.login", b"reconnected")
            assert isinstance(await service(fresh, "rift.perms.revision"), int)
            await service(fresh, "rift.server.state", {"state": "idle"}, ok=False)
            failure(await request(fresh, "rift.control.status", b"{}"), 1)
            failure(await request(fresh, "game.other", b"{}"), 1)
            assert unpack_message(await read_frame(messages))[2] == b"reconnected"
        owner.start(restart[owner])
        await converge(nodes)
        assert first == await identity(owner, "lobby", reattached=True, alternates=nodes[1:])
        online(alternate, "running", "lobby")
        await publish(client, "game.login", b"reattached")
        assert unpack_message(await read_frame(messages))[2] == b"reattached"
        owner.command("stop lobby")
        await asyncio.wait_for(client.wait_closed(), 5)
    await refused(alternate, first)
    state(owner, "stopped", "lobby")
    for node in nodes[1:]:
        until((node.root / f"state-{node.name}" / ".rift-broker-logins").exists, lambda exists: not exists)
    owner.command("start lobby")
    second = await identity(owner, "lobby", before=first, alternates=nodes[1:])
    online(alternate, "running", "lobby")
    await refused(alternate, first)
    alternate.env["INSTANCE"] = second["RIFT_BUS_TOKEN"]
    async with alternate.client("INSTANCE", idle_timeout=20) as client:
        owner.stop()
        await converge(nodes[1:])
        online(alternate, "unreachable", "lobby")
        await publish(client, "game.login", b"still running")
        os.kill(second["pid"], signal.SIGTERM)
        until(lambda: (owner.root / "shared.rift-keeper/session").exists(), lambda present: not present)
        # A different listener on the old game port cannot vouch for it.
        with socket.create_server((HOST, port)):
            await asyncio.wait_for(client.wait_closed(), 6)
            await refused(alternate, second)
    owner.start(restart[owner])
    await converge(nodes)
    last = await identity(owner, "lobby", before=second, alternates=nodes[1:])
    online(alternate, "running", "lobby")
    alternate.env["INSTANCE"] = last["RIFT_BUS_TOKEN"]
    async with alternate.client("INSTANCE", idle_timeout=20) as client:
        crash(owner)
        await converge(nodes[1:])
        online(alternate, "unreachable", "lobby")
        crash(third)
        until(lambda: alternate.command("cluster")["state"], lambda s: not s["ready"])
        await refused(alternate, last)
        await asyncio.wait_for(client.wait_closed(), 6)
        with socket.create_connection((HOST, port), timeout=2):
            await refused(alternate, last)
    owner.start(restart[owner])
    await converge([owner, alternate])
    assert last == await identity(owner, "lobby", reattached=True, alternates=nodes[1:])
    owner.command("shutdown all")
    assert owner.process.wait(timeout=8) == 0
    print("ok: kept broker login survives owner loss, election and reattachment, expires on death or partition")


async def broker_restart(nodes):
    """Prove a previously delegated launch again after all brokers restart."""
    owner, alternate, third = nodes
    game, restart, port = await kept_cluster(nodes)

    def cache(node):
        return node.root / f"state-{node.name}" / ".rift-broker-logins"

    def checkpoint(node, previous=None):
        path = cache(node)
        until(lambda: path.is_file() and path.read_bytes() != previous, bool)
        sealed = path.read_bytes()
        assert path.stat().st_mode & 0o777 == 0o600 and sealed.startswith(b"GYR\x01")
        assert game["RIFT_BUS_TOKEN"].encode() not in sealed
        assert game["RIFT_BUS_TOKEN"] not in node.log.read_text()
        return sealed

    records = {}
    for node in nodes[1:]:
        record = checkpoint(node)
        records[node] = record
        archive = node.root / f"portable-{node.name}.rift"
        assert node.command(f"cluster backup {archive}")["ok"]
        backup = archive.read_bytes()
        assert record not in backup and game["RIFT_BUS_TOKEN"].encode() not in backup
    assert not cache(owner).exists()
    for node in nodes:
        crash(node)
    alternate.start(restart[alternate])
    assert not alternate.command("cluster")["state"]["ready"]
    closed_ports(alternate)
    third.start(restart[third])
    await converge(nodes[1:])
    for node in nodes[1:]:
        records[node] = checkpoint(node, records[node])
        async with node.client("INSTANCE") as client:
            await publish(client, "game.login", b"resumed")
            failure(await request(client, "game.other", b"{}"), 1)
            assert isinstance(await service(client, "rift.perms.revision"), int)
            await service(client, "rift.server.state", {"state": "idle"}, ok=False)

    # Changing grants consumes the old authorization. Restoring the
    # original config cannot reactivate it while the owner is absent.
    for source in (restart[alternate].replace("game.login", "game.other"), restart[alternate]):
        crash(alternate)
        alternate.start(source)
        await converge(nodes[1:])
        await refused(alternate, game)
        assert not cache(alternate).exists()

    # Each restart above also costs the third peer its quorum. It may have
    # withdrawn the delegation by now, so damage the record that is known
    # to have restored this same launch.
    crash(third)
    path = cache(third)
    sealed = records[third]
    path.write_bytes(sealed[:-1] + bytes([sealed[-1] ^ 1]))
    third.start(restart[third])
    await converge(nodes[1:])
    await refused(third, game)
    assert not path.exists()

    # A new owner confirmation restores eligibility. Even a matching
    # registration and record cannot replace proof from the same keeper.
    owner.start(restart[owner])
    await converge(nodes)
    assert game == await identity(owner, "lobby", reattached=True, alternates=nodes[1:])
    for node in nodes[1:]:
        checkpoint(node)

    crash(owner)
    await converge(nodes[1:])
    online(alternate, "unreachable", "lobby")
    # Removing a delegation also drops the verifier already in memory.
    disabled = "".join(line for line in restart[alternate].splitlines(True) if "delegated=" not in line)
    for source in (disabled, restart[alternate]):
        alternate.config.write_text(source)
        alternate.command("reload")
        await refused(alternate, game)
        assert not cache(alternate).exists()

    crash(third)
    os.kill(game["pid"], signal.SIGTERM)
    until(lambda: (owner.root / "shared.rift-keeper/session").exists(), lambda present: not present)
    with socket.create_server((HOST, port)):
        third.start(restart[third])
        await converge(nodes[1:])
        await refused(third, game)
        await asyncio.sleep(3.2)
        await refused(third, game)
        assert not cache(third).exists()
    print("ok: alternate restart needs a live keeper, quorum, matching grants and an intact local record")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--game-child":
        game(sys.argv[2])
    else:
        binary = binary_argument()
        with network(binary, ["solo"]) as (node,):
            asyncio.run(automatic(node))
            asyncio.run(kept(node))
        with network(binary, ["owner", "alternate", "mismatched"]) as nodes:
            asyncio.run(failover(nodes))
        if sys.platform in ("darwin", "linux"):
            with network(binary, ["owner", "alternate", "third"]) as nodes:
                asyncio.run(kept_failover(nodes))
            with network(binary, ["owner", "alternate", "third"]) as nodes:
                asyncio.run(broker_restart(nodes))
