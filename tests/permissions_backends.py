#!/usr/bin/env python3
"""Exercise permission adapters on an ephemeral Rift, optionally including the built client artifacts."""

import argparse
import asyncio
import ctypes as c
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import shutil
import sys
from unittest.mock import patch
from uuid import UUID, uuid4

from bus_gyr import CLUSTER_MEMBERS, HOST, failure, high_slot_members, network, request, service
from managed_gyr import free_range
from proxy import Backend, Player, offline

ROOT = Path(__file__).resolve().parents[1]
ID = str(offline("Builder"))
SUBJECT = "rift.perms.subject.get"
COMMAND = "rift.perms.command"
CONTEXT = "rift.perms.context"
REPORT = {"uuid": ID, "contexts": {"region": "Spawn", "tag": ["event", "red"]}}


def backend_commands(node):
    """Audit the backend's permission commands through the operator API."""
    with closing(node.admin_client()) as client:
        client.request("GET", "/api/audit",
                       headers={"Authorization": "Bearer " + node.env["RIFT_ADMIN_TOKEN"]})
        response = client.getresponse()
        assert response.status == 200, response.status
        events = json.loads(response.read())["events"]
    return [event["status"] for event in events
            if event["actor"] == "bus:server.lobby" and event["action"] == "perms.command"]


def configuration(node, lobby, games):
    node.env["RIFT_BACKEND_TOKEN"] = secrets.token_hex(24)
    node.env["RIFT_OPERATOR_TOKEN"] = secrets.token_hex(24)
    node.env["RIFT_OTHER_TOKEN"] = secrets.token_hex(24)
    node.env["RIFT_WARM_TOKEN"] = secrets.token_hex(24)
    principals = """
      {name="server.lobby", token_env="RIFT_BACKEND_TOKEN", preset="backend",
       publish={"game.>"},
       subscribe={"game.>","_INBOX.server.lobby.>","rift.events.players","rift.events.servers"}},
      {name="server.games", token_env="RIFT_OTHER_TOKEN", publish={"rift.perms.command","rift.perms.context"}},
      {name="warm", token_env="RIFT_WARM_TOKEN", publish={"rift.perms.revision","rift.perms.hello","rift.perms.groups.get"},
       subscribe={"rift.perms.update","rift.perms.update.>"}},
      {name="automation", token_env="RIFT_OPERATOR_TOKEN", control=true, players=true, publish={"rift.perms.command","rift.perms.revision",
        "rift.perms.subject.get","rift.perms.groups.get","rift.perms.group.get","rift.perms.context","rift.control.*",
        "rift.perms.hello","rift.perms.apply","rift.perms.sync","rift.players.*",
        "rift.players.lookup","rift.players.search","rift.players.set_language"},
       subscribe={"rift.events.control","rift.perms.update","rift.perms.update.>"}},
    """
    rules = """
      players = {record_ip=false},
      permissions = {
        report_contexts = {"region", "tag", "rift:zone"},
        groups = {
          default = { permissions = { ["chat.read"] = true } },
          builder = {
            weight = 7, prefix = "[Build] ",
            meta = { ["rift.visible-to"] = {value="staff.see",contexts={region="spawn"}} },
            permissions = {
              ["build.*"] = true,
              ["build.delete"] = false,
              ["world.edit"] = {value=true,contexts={world="spawn",server="lobby"}},
              ["zone.named"] = {value=true,contexts={["rift:zone"]="north shore"}},
              ["zone.enter"] = {value=true,contexts={region="spawn",tag={"event","red"}}},
              ["rift.perms.check"] = true,
            },
          },
        },
        users = { ["%s"] = {inherits={"builder"}} },
      },
      on_message = function(m) if m.reply then rift.publish(m.reply, m.payload) end end,
    """ % ID
    source = node.source(backend=lobby.port, callback=rules, subscriptions='{subject="game.echo"}',
                         extra='streams={jobs={subjects={"game.jobs.>"}}},')
    source = source.replace("principals = {", "principals = {" + principals)
    return source.replace("backends = {", f'backends = {{ games = "{HOST}:{games.port}",')


async def permissions(node):
    async with node.client("RIFT_BACKEND_TOKEN") as client:
        watch = await service(client, "rift.perms.revision", {"watch": True})
        assert watch["started"] > 0 and watch["revision"] > 0 and watch["expires"] == 0
        groups = await service(client, "rift.perms.groups.get")
        assert any(g["name"] == "builder" and g["weight"] == 7 for g in groups)
        group = await service(client, "rift.perms.group.get", {"name": "BUILDER"})
        assert group["primary_group"] == "builder" and group["prefix"][0]["t"] == "[Build] "
        assert any(e["key"] == "chat.read" and e["rank"] > 0 for e in group["entries"])
        assert await service(client, "rift.perms.group.get", {"name": "missing"}) is None
        await service(client, "rift.perms.group.get", {"name": "bad group"}, ok=False)
        ids = [ID] + [str(uuid4()) for _ in range(15)]
        batch = await service(client, SUBJECT, {"uuids": ids})
        assert [item["uuid"] for item in batch] == [key.replace("-", "") for key in ids]
        assert batch[0] == await service(client, SUBJECT, {"uuid": ID})
        assert batch[0]["primary_group"] == "builder" and batch[-1]["primary_group"] == "default"
        for bad in [[], ["not-a-uuid"], [ID] * 17, [ID, 42], ID]:
            await service(client, SUBJECT, {"uuids": bad}, ok=False)
        await service(client, SUBJECT, {"uuid": ID, "uuids": ids}, ok=False)
        line = {"line": "check Builder build.place"}
        for actor in [None, "", "Builder", str(uuid4())]:
            await service(client, COMMAND, dict(line, actor=actor), ok=False)
        await service(client, COMMAND, line, ok=False)
        result = await service(client, COMMAND, dict(line, actor=ID))
        assert result["accepted"] and result["text"].endswith(" = true"), result
        denied = await service(client, COMMAND, {"line": "user Builder permission set owner", "actor": ID})
        assert not denied["accepted"]
        assert backend_commands(node)[-2:] == [200, 400]
        assert node.command("perms check Builder owner").endswith("undefined")
        await service(client, COMMAND, {"actor": ID, "line": "a" * 1025}, ok=False)
    async with node.client("RIFT_TEST_SERVICE") as broad:
        # Even a control principal must grant the write subject literally.
        failure(await request(broad, COMMAND, json.dumps(line).encode()), 1)
        failure(await request(broad, CONTEXT, json.dumps(REPORT).encode()), 1)
    async with node.client("RIFT_OTHER_TOKEN") as other:
        await service(other, COMMAND, dict(line, actor=ID), ok=False)
        await service(other, CONTEXT, REPORT, ok=False)
    async with node.client("RIFT_OPERATOR_TOKEN") as operator:
        # A non-server control principal cannot supply live player contexts.
        failure(await request(operator, CONTEXT, json.dumps(REPORT).encode()), 1)
        write = {"line": f'user {ID} meta setprefix 100 "Hello Backup" server=other'}
        assert (await service(operator, COMMAND, write))["accepted"]
        assert "bus:automation" in node.command("perms log --limit 1")
        await vault_decorations(node, operator)
        for cmd in ['export denied.json', '"IMPORT" denied.json']:
            assert not (await service(operator, COMMAND, {"line": cmd}))["accepted"]
        assert not (node.root / "denied.json").exists()


async def vault_decorations(node, operator):
    async def edit(line, accepted=True):
        reply = await service(operator, COMMAND, {"line": line})
        assert reply["accepted"] is accepted, (line, reply)
        return reply["revision"]

    async def own():
        subject = await service(operator, SUBJECT, {"uuid": ID})
        return {entry["p"]: entry["t"] for entry in subject["suffix"] if entry["rank"] == 0}

    scope = "server=lobby world=arena"
    await edit(f"user {ID} permission set rift.perms.user.meta.setsuffix true")
    async with node.client("RIFT_BACKEND_TOKEN") as backend:
        line = f"user {ID} meta setsuffix 100 forbidden --vault {scope}"
        assert not (await service(backend, COMMAND, {"actor": ID, "line": line}))["accepted"]
    await edit(f"user {ID} permission unset rift.perms.user.meta.setsuffix")
    await edit(f"group builder meta setsuffix 2147483640 inherited {scope}")
    line = f"user {ID} meta setsuffix 100 winner --vault {scope}"
    revision = await edit(line)
    assert await own() == {2147483647: "winner"}
    assert await edit(line) == revision
    await edit(f"user {ID} meta setsuffix 2147483647 manual {scope}")
    await edit(line, accepted=False)
    await edit(f"user {ID} meta removesuffix 100 --vault {scope}")
    assert await own() == {2147483647: "manual"}
    await edit(f"user {ID} meta removesuffix 2147483647 {scope}")
    await edit(f"group builder meta removesuffix 2147483640 {scope}")


def in_zone(node):
    return node.command("perms check Builder zone.enter").endswith(" = true")


async def contexts(node, source):
    async with node.client("RIFT_BACKEND_TOKEN") as client:
        assert not in_zone(node)
        assert await service(client, CONTEXT, REPORT)
        assert in_zone(node)
        hidden = await service(client, "rift.network.player", {"player": ID})
        assert not hidden["listed"] and hidden["visible_to"] == "staff.see"
        for value in [None, "spawn", [], {"tag": []}, {"region": 4}, {"tag": ["a", 3]},
                      {"gamemode": "creative"}, {"Server": "lobby"}, {"tag": "red", "extra": "denied"},
                      {"tag": "a" * 257}, {"tag": [str(i) for i in range(257)]}]:
            await service(client, CONTEXT, dict(REPORT, contexts=value), ok=False)
        for ttl in [-1, 0, 499, 15001, "500", None]:
            await service(client, CONTEXT, dict(REPORT, ttl_ms=ttl), ok=False)
        await service(client, CONTEXT, {"uuid": ID}, ok=False)
        for actor in ["Builder", str(uuid4()), None]:
            await service(client, CONTEXT, dict(REPORT, uuid=actor), ok=False)
        assert in_zone(node), "bad reports must leave the previous report intact"
        # Two small reports share a page. Grow one through both size
        # classes and into a dedicated row without changing its neighbor.
        with closing(Player(node.game, "Neighbor", 774)) as adjacent:
            assert adjacent.where() == "lobby"
            other = {"uuid": str(offline("Neighbor")), "contexts": {"region": "next"}}
            assert await service(client, CONTEXT, other)
            medium = {"region": "Spawn", "tag": ["event", "red", "x" * 256]}
            full = {"rift:zone": "North Shore", "region": "Spawn",
                    "tag": [*medium["tag"], *[str(i) for i in range(251)]]}
            for values in (medium, full, medium, REPORT["contexts"], full):
                assert await service(client, CONTEXT, dict(REPORT, contexts=values))
                assert in_zone(node), "the built-in server must fit alongside a full report"
                assert "region=next" in node.command("perms user Neighbor info")
            assert node.command("perms check Builder zone.named").endswith(" = true")
            assert await service(client, CONTEXT, dict(REPORT, contexts={}))
            assert not in_zone(node)
            assert "region=next" in node.command("perms user Neighbor info")
        assert await service(client, CONTEXT, dict(REPORT, ttl_ms=500))
        assert in_zone(node)
        await asyncio.sleep(.60)
        assert not in_zone(node), "a stalled calculator must lose its lease"
        row = (await service(client, "rift.network.players"))[0]
        assert row["listed"] and row["visible_to"] is None
        assert await service(client, CONTEXT, REPORT)
        # Reload must revoke reports and preserve rejected policy updates atomically.
        node.config.write_text(source.replace('{"region", "tag", "rift:zone"}', '{"gamemode"}'))
        node.command("reload", ok=False)
        assert in_zone(node)
        node.config.write_text(source.replace('{"region", "tag", "rift:zone"}', '{}'))
        node.command("reload")
        assert not in_zone(node)
        await service(client, CONTEXT, REPORT, ok=False)
        node.config.write_text(source)
        node.command("reload")
        assert not in_zone(node), "old reports must not revive"
        assert await service(client, CONTEXT, REPORT)
        assert in_zone(node)


async def prelogin(node, cmd):
    """Only a stamped login push can satisfy a client with no subject.get grant."""
    env = dict(os.environ, RIFT_BUS_ADDRESS=f"{HOST}:{node.bus}", RIFT_BUS_SERVER_NAME="localhost",
               RIFT_BUS_CERT=str(node.root / "ca.pem"), RIFT_BUS_TOKEN=node.env["RIFT_WARM_TOKEN"],
               RIFT_SERVER_NAME="lobby")
    env.pop("RIFT_BUS_ADDRESSES", None)
    process = await asyncio.create_subprocess_exec(*cmd, "--prelogin", ID, cwd=node.root, env=env,
                                                   stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        while (line := await asyncio.wait_for(process.stdout.readline(), 25)).strip() != b"LISTENING":
            assert line, node.log.read_text()
        with closing(Player(node.game, "Builder", 774)) as player:
            assert player.where() == "lobby"
            # Give a separate QUIC connection time to deliver the publication before the join callback.
            await asyncio.sleep(.4)
            process.stdin.write(b"\n")
            await process.stdin.drain()
            assert await asyncio.wait_for(process.wait(), 20) == 0, node.log.read_text()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    print("Passed pre-login snapshot reuse without a subject fetch grant.")


async def probe(node, source, cmd, java):
    env = dict(os.environ, RIFT_BUS_ADDRESS=f"{HOST}:{node.bus}", RIFT_BUS_SERVER_NAME="localhost",
               RIFT_BUS_CERT=str(node.root / "ca.pem"), RIFT_BUS_TOKEN=node.env["RIFT_BACKEND_TOKEN"],
               RIFT_OPERATOR_TOKEN=node.env["RIFT_OPERATOR_TOKEN"], RIFT_SERVER_NAME="lobby")
    env.pop("RIFT_BUS_ADDRESSES", None)
    player = Player(node.game, "Builder", 774)
    process = None
    try:
        assert player.where() == "lobby"
        assert not in_zone(node), "context leaked into the next session"
        process = await asyncio.create_subprocess_exec(*cmd, ID, cwd=node.root, env=env,
                                                       stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)

        async def expect(marker):
            while True:
                data = await asyncio.wait_for(process.stdout.readline(), 35)
                if data.strip() == marker.encode():
                    return
                assert data, (marker, node.log.read_text())

        await expect("READY")
        assert in_zone(node)
        if java:
            registered = node.command("perms registered")
            assert "java.example [server.lobby demo]" in registered and "demo.node." not in registered, registered
            assert b"plain" in player.message() and b"rich" in player.message()
            assert b"plain" in player.client.receive()[1] and b"rich" in player.client.receive()[1]
            for times, title in [((5, 40, 10), b"plain"), ((10, 70, 20), b"rich")]:
                assert player.client.receive()[1] == b"".join(t.to_bytes(4, "big") for t in times)
                player.client.receive()  # subtitle
                assert title in player.client.receive()[1]
            assert b"plain" in player.message() and b"rich" in player.message()
        node.command(f"perms user {ID} permission set build.place false")
        if java:
            await expect("MOVING")
            player.moved()
            assert player.where() == "games"
            assert not in_zone(node), "a report must be discarded on transfer"
        await expect("STOP")
        player.close()
        player = None
        node.stop()
        await expect("OFFLINE")
        node.start(source)
        await expect("RECOVERED")
        if java:
            # Registration is asynchronous and independent of the subject cache.
            # Keep the client connected until the replacement reached the new proxy.
            async with asyncio.timeout(10):
                while "java.example [server.lobby demo]" not in node.command("perms registered"):
                    await asyncio.sleep(.1)
            process.stdin.write(b"\n")
            await process.stdin.drain()
        assert await asyncio.wait_for(process.wait(), 10) == 0
    finally:
        if player is not None:
            player.close()
        if process and process.returncode is None:
            process.kill()
            await process.wait()


async def c_client(node, target, rejected=None):
    """Call the installed ABI through the exact shared library produced by Cargo."""
    library = {"darwin": "librift_perms.dylib", "win32": "rift_perms.dll"}.get(sys.platform, "librift_perms.so")
    abi = c.CDLL(str((target / library).resolve(strict=True)))
    ptr, text, num = c.c_void_p, c.c_char_p, c.c_uint64
    observer = c.CFUNCTYPE(None, ptr, num, ptr)

    def bind(name, result, *args):
        fun = getattr(abi, "rift_perms_" + name)
        fun.argtypes = args
        fun.restype = result
        return fun

    connect = bind("connect", ptr, text, c.POINTER(ptr))
    close = bind("close", None, ptr)
    check = bind("check", c.c_int, ptr, ptr, text, text)
    meta = bind("meta", ptr, ptr, ptr, text)
    revision = bind("revision", num, ptr)
    apply = bind("apply", c.c_int, ptr, text, text, c.POINTER(ptr))
    subscribe = bind("subscribe", None, ptr, observer, ptr)
    join = bind("join", c.c_int, ptr, ptr)
    leave = bind("leave", None, ptr, ptr)
    free = bind("free", None, ptr)

    def read(raw):
        assert raw
        try:
            return json.loads(c.string_at(raw))
        finally:
            free(raw)

    config = dict(address=f"{HOST}:{node.bus}", server_name="localhost", ca=str(node.root / "ca.pem"),
                  server="lobby", token_env="RIFT_OPERATOR_TOKEN", join_timeout_ms=5000)
    if rejected:
        config["addresses"] = [config["address"]]
        config["address"] = f"{HOST}:{rejected.bus}"
    error = ptr()
    with patch.dict(os.environ, RIFT_OPERATOR_TOKEN=node.env["RIFT_OPERATOR_TOKEN"]):
        handle = connect(json.dumps(config).encode(), c.byref(error))
    assert handle and not error.value, c.string_at(error) if error.value else None
    uuid = UUID(ID).bytes
    seen = []

    @observer
    def changed(player, rev, _):
        seen.append((c.string_at(player, 16), rev))

    try:
        subscribe(handle, changed, None)
        assert check(handle, uuid, b"build.place", None) == -2
        assert join(handle, uuid) == 1
        assert check(handle, uuid, b"build.place", None) == 1
        assert check(handle, uuid, b"build.delete", None) == 0
        assert check(handle, uuid, b"world.edit", None) == -1
        assert check(handle, uuid, b"world.edit", b'{"world":"spawn"}') == 1
        info = read(meta(handle, uuid, None))
        assert info["prefix"] == "[Build] " and info["primary_group"] == "builder", info
        before = revision(handle)
        change = {"op": "set_node", "subject": {"user": UUID(ID).hex},
                  "node": {"kind": "permission", "key": "c.example", "value": True}}
        result = ptr()
        assert apply(handle, None, json.dumps(change).encode(), c.byref(result)) == 0
        applied = read(result)
        assert applied["ops"] == 1 and applied["revision"] > before, applied
        for _ in range(250):
            if (uuid, applied["revision"]) in seen and check(handle, uuid, b"c.example", None) == 1:
                break
            await asyncio.sleep(.02)
        else:
            raise AssertionError((seen, applied))
        assert revision(handle) == applied["revision"]
        leave(handle, uuid)
        assert check(handle, uuid, b"c.example", None) == -2
    finally:
        close(handle)
    print("Passed C ABI join, context checks, metadata, edits, callbacks and leave.")


async def paper_hooks(node):
    env = dict(os.environ, RIFT_BUS_ADDRESS=f"{HOST}:{node.bus}", RIFT_BUS_SERVER_NAME="localhost",
               RIFT_BUS_CERT=str(node.root / "ca.pem"), RIFT_BUS_TOKEN=node.env["RIFT_OPERATOR_TOKEN"],
               RIFT_BACKEND_TOKEN=node.env["RIFT_BACKEND_TOKEN"], RIFT_SERVER_NAME="lobby", RIFT_TEST_PLAYER=ID)
    command = "gradlew.bat" if os.name == "nt" else "./gradlew"
    process = await asyncio.create_subprocess_exec(command, "--quiet", "--max-workers=2", ":paper:interop",
                                                   cwd=ROOT / "java", env=env)
    try:
        assert await asyncio.wait_for(process.wait(), 180) == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    print("Passed Paper plugin lifecycle, calculator reports, Java control API, Vault and PlaceholderAPI with MockBukkit.")


def java_output(module):
    build = os.getenv("RIFT_JAVA_BUILD_DIR")
    return Path(build).resolve() / module if build else ROOT / "java" / module / "build"


def java_command(jar, probe_name):
    classes = java_output("client") / "classes/java/test"
    classpath = os.pathsep.join(map(str, (classes, jar.resolve(strict=True))))
    return [shutil.which("java") or "java", "-cp", classpath, "io.github.jotrorox.rift." + probe_name]


def operator_events(source):
    return (source.replace('"rift.perms.>", "rift.players.>"',
                           '"rift.perms.>", "rift.perms.hello", "rift.perms.apply", "rift.players.>"')
            .replace("control=true, players=true}",
                     'control=true, players=true, subscribe={"rift.events.>", "rift.perms.update", "rift.perms.update.>"}}'))


async def control_probe(node, cmd, *args, rejected=None, token="RIFT_TEST_SERVICE"):
    env = dict(os.environ, RIFT_BUS_ADDRESS=f"{HOST}:{node.bus}", RIFT_BUS_SERVER_NAME="localhost",
               RIFT_BUS_CERT=str(node.root / "ca.pem"), RIFT_BUS_TOKEN=node.env[token],
               RIFT_SERVER_NAME="lobby", RIFT_SERVER_GROUP="")
    env.pop("RIFT_BUS_ADDRESSES", None)
    if rejected:
        env["RIFT_BUS_ADDRESS"] = f"{HOST}:{rejected.bus}"
        env["RIFT_BUS_ADDRESSES"] = f"{HOST}:{rejected.bus},{HOST}:{node.bus}"
    process = await asyncio.create_subprocess_exec(*cmd, *args, cwd=node.root, env=env)
    try:
        assert await asyncio.wait_for(process.wait(), 40) == 0, node.log.read_text()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def java_control(node, jar, *args, rejected=None, token="RIFT_TEST_SERVICE"):
    await control_probe(node, java_command(jar, "ControlProbe"), *args, rejected=rejected, token=token)


async def directory_control(args, slots):
    """Keep the two highest voter IDs live with all lower IDs assigned to offline learners."""
    from cluster_gyr import eventually
    from managed_peers import membership

    with closing(Backend("lobby")) as lobby, closing(Backend("games")) as games:
        with network(args.binary.resolve(strict=True), ["first", "last"]) as (first, last):
            members = high_slot_members((first, last))
            learners = ",".join(f'"{peer.name}"' for peer in members[:-2])
            for node in (first, last):
                store = f"state-{node.name}"
                (node.root / store).mkdir()
                storage = f'storage_path="{store}", bootstrap=true, learners={{{learners}}},'
                cluster = membership(node, members, "", storage)
                source = configuration(node, lobby, games).replace("return {", "return {" + cluster, 1)
                node.start(source)
            status = await eventually(lambda: first.command("cluster"), lambda s: s["state"]["ready"])
            assert status["state"]["voters"] == [slots - 1, slots], status["state"]
            # Quorum can precede listener startup on either voter. The
            # observer needs the first broker and the player needs the last
            # game port. The other slots are intentionally offline.
            for node in (first, last):
                await eventually(lambda: node.command("status"), lambda s: s["ready"])
            with closing(Player(last.game, "Builder", 774)) as player:
                assert player.where() == "lobby"
                async with first.client("RIFT_TEST_SERVICE") as observer:
                    async with asyncio.timeout(10):
                        while not (row := await service(observer, "rift.network.player", {"player": ID})):
                            await asyncio.sleep(.05)
                    session = row["connection_id"]
                    assert row["peer"] == "last" and session >> 45 == slots and session < 2**53, row
                if args.java:
                    version = (ROOT / "VERSION").read_text().strip()
                    jar = java_output("client") / "libs" / f"rift-client-{version}-all.jar"
                    await java_control(first, jar, "directory", str(slots), str(session), rejected=last)
                    assert b"java.directory" in player.message()
                    await java_control(last, jar, "report", str(session), rejected=first, token="RIFT_BACKEND_TOKEN")
                if args.sdk:
                    exe = "backend.exe" if os.name == "nt" else "backend"
                    backend = (args.sdk / "examples" / exe).resolve(strict=True)
                    await control_probe(first, [backend], "--directory", str(slots), str(session), rejected=last)
                    assert b"rust.directory" in player.message()
                    await c_client(last, args.sdk, rejected=first)
                if args.pumpkin:
                    await control_probe(last, [args.pumpkin.resolve(strict=True)], "--directory", ID, rejected=first)
    print(f"Passed SDK failover and remote session checks at peer slot {slots} with two live proxies.")


async def cluster_control(binary, jar):
    from cluster_gyr import ready, source

    with closing(Backend("lobby")) as lobby, network(binary, ["east", "west", "north"]) as nodes:
        for node in nodes:
            node.start(operator_events(source(node, nodes, lobby, True)))
        states = await asyncio.gather(*(ready(node) for node in nodes))
        leader = next(node for node in nodes if node.name == states[0]["state"]["leader"])
        target = next(node for node in nodes if node != leader)
        await java_control(leader, jar, "cluster", target.name)
    print("Passed Java peer and membership directories, leadership transfer and election events.")


async def managed_clients(args):
    """Run the actual SDKs as children of the supervisor, using only their issued credentials."""
    commands = {}
    if args.java:
        version = (ROOT / "VERSION").read_text().strip()
        jar = java_output("client") / "libs" / f"rift-client-{version}-all.jar"
        commands["java"] = java_command(jar, "ManagedProbe")
    if args.sdk:
        exe = "backend.exe" if os.name == "nt" else "backend"
        commands["rust"] = [str((args.sdk / "examples" / exe).resolve(strict=True)), "--managed"]
    if args.pumpkin:
        commands["pumpkin"] = [str(args.pumpkin.resolve(strict=True)), "--managed"]
    if not commands:
        return

    def launch(cmd):
        argv = ",".join(json.dumps(arg) for arg in cmd)
        return (f"command={{{argv}}},autostart=true,start_timeout_ms=30000,stop_timeout_ms=3000,"
                "messaging={preset='backend'},env={RIFT_BUS_TOKEN='forged',RIFT_SERVER_NAME='forged'}")

    with network(args.binary.resolve(strict=True), ["managed", "unavailable"]) as (node, unavailable):
        # A trusted broker with no grant for these logins rejects the first
        # handshake. The supervisor must supply a working second endpoint.
        unavailable.start(unavailable.source())
        first = free_range(len(commands) + 2)
        groups = [f"{name}={{instances=1,port_range={{{port},{port}}},{launch(cmd)}}}"
                  for port, (name, cmd) in enumerate(commands.items(), first + 1)]
        expected = [f"managed.{name} [server.{name} sdk]" for name in commands]
        cfg = ""
        if args.java:
            extra_port = first + len(commands) + 1
            spare = launch(commands["java"]).replace("autostart=true", "autostart=false")
            groups.append(f"spare={{instances=0,port_range={{{extra_port},{extra_port}}},{spare}}}")
            (node.root / "game").mkdir()
            cfg += "managed_servers={lobby={directory='game'," + launch(commands["java"]) + "}},"
            expected.append("managed.java [server.lobby sdk]")
            component = node.binary.with_name("rift-component" + node.binary.suffix).is_file()
            if component:
                shutil.copy(ROOT / "components/tests/guard.wasm", node.root / "guard.wasm")
                cfg += 'components={guard={path="guard.wasm",config_json="{}"}},'
        cfg += "service_groups={" + ",".join(groups) + "},"
        settings = (f'ca="ca.pem",advertise="{HOST}:{unavailable.bus}",advertise_server_name="localhost",'
                    f'failover={{"{HOST}:{node.bus}"}},')
        node.start(operator_events(node.source(backend=first, callback=cfg, extra=settings)))
        deadline = asyncio.get_running_loop().time() + 45
        while True:
            registry = node.command("perms registered")
            if all(item in registry for item in expected):
                break
            states = {s["name"]: s["state"] for s in node.command("servers")["servers"]}
            if "failed" in states.values() or asyncio.get_running_loop().time() >= deadline:
                raise AssertionError(("Managed SDK registration failed", states, registry))
            await asyncio.sleep(.2)
        if args.java:
            async with node.client("RIFT_TEST_SERVICE") as observer:
                rows = await service(observer, "rift.network.servers")
                reports = {s["name"]: s["properties"] for s in rows}
                assert reports["lobby"] == {"sdk": "java", "group": "none"}, reports
                assert reports["java"] == {"sdk": "java", "group": "java"}, reports
            await java_control(node, jar, "managed", *(["plugin"] if component else []))
            print("Passed Java managed hosts, instance lifecycle controls and all typed permission mutations.")
            if component:
                print("Passed Java component details, logs, restart and lifecycle events.")
        for name in [*commands, *(["lobby"] if args.java else [])]:
            node.command("stop " + name)
    print("Passed managed SDK launches, broker failover, server/group identities, private inboxes and registry grants.")
    if args.java:
        await cluster_control(args.binary.resolve(strict=True), jar)


async def run(args):
    with closing(Backend("lobby")) as lobby, closing(Backend("games")) as games:
        with network(args.binary.resolve(strict=True), ["solo"]) as (node,):
            source = configuration(node, lobby, games)
            for keys in ['{"Server"}', '{"group"}', '{"world"}', '{"dimension"}', '{"gameMode"}',
                         '{"region","REGION"}', '{"not a key"}', '{"region",false}']:
                node.check(source.replace('{"region", "tag", "rift:zone"}', keys), False)
            node.start(source)
            slots = node.command("cluster members")["slots"]
            assert slots == CLUSTER_MEMBERS, slots
            with closing(Player(node.game, "Builder", 774)) as player:
                assert player.where() == "lobby"
                await permissions(node)
                await contexts(node, source)
            print("Passed backend snapshots, actor ownership, grants, commands and expiring contexts.")
            if args.java:
                version = (ROOT / "VERSION").read_text().strip()
                jars = [java_output("client") / "libs" / f"rift-client-{version}-all.jar",
                        java_output("paper") / "libs" / f"RiftPerms-{version}.jar"]
                await prelogin(node, java_command(jars[0], "InteropProbe"))
                for jar in jars:
                    await probe(node, source, java_command(jar, "InteropProbe"), True)
                    print(f"Passed Java networking, permissions and reconnect with {jar.name}.")
                with closing(Player(node.game, "Builder", 774)) as player:
                    assert player.where() == "lobby"
                    await paper_hooks(node)
            if args.sdk:
                exe = "backend.exe" if os.name == "nt" else "backend"
                backend = (args.sdk / "examples" / exe).resolve(strict=True)
                await prelogin(node, [str(backend)])
                await probe(node, source, [str(backend)], False)
                print("Passed Rust bus, edits, events, disk recovery and reconnect.")
                await c_client(node, args.sdk)
            if args.pumpkin:
                (node.root / "config.toml").write_text('report_contexts = ["region", "tag"]\n')
                await probe(node, source, [str(args.pumpkin.resolve(strict=True))], False)
                print("Passed Pumpkin client permission checks, edits and reconnect.")
            assert not lobby.errors and not games.errors, (lobby.errors, games.errors)
    await managed_clients(args)
    if args.java or args.sdk or args.pumpkin:
        await directory_control(args, slots)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    parser.add_argument("--java", action="store_true", help="exercise the built standalone and Paper jars")
    parser.add_argument("--sdk", type=Path, help="Cargo profile directory containing the C library and Rust example")
    parser.add_argument("--pumpkin", type=Path, help="path to the built Pumpkin client probe")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
