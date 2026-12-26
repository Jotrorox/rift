#!/usr/bin/env python3
"""Exercise permission adapters on an ephemeral Rift, optionally including the built client artifacts."""

import argparse
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
from uuid import uuid4

from bus_gyr import HOST, failure, network, request, service
from proxy import Backend, Player, offline

ROOT = Path(__file__).resolve().parents[1]
ID = str(offline("Builder"))
SUBJECT = "rift.perms.subject.get"
COMMAND = "rift.perms.command"
CONTEXT = "rift.perms.context"
REPORT = {"uuid": ID, "contexts": {"region": "Spawn", "tag": ["event", "red"]}}


def configuration(node, lobby, games):
    node.env["RIFT_BACKEND_TOKEN"] = secrets.token_hex(24)
    node.env["RIFT_OPERATOR_TOKEN"] = secrets.token_hex(24)
    node.env["RIFT_OTHER_TOKEN"] = secrets.token_hex(24)
    principals = """
      {name="server.lobby", token_env="RIFT_BACKEND_TOKEN",
       publish={"rift.perms.revision","rift.perms.subject.get","rift.perms.groups.get","rift.perms.group.get","rift.perms.command",
                "rift.perms.context","rift.network.*","game.>"}, subscribe={"game.>","rift.events.players"}},
      {name="server.games", token_env="RIFT_OTHER_TOKEN", publish={"rift.perms.command","rift.perms.context"}},
      {name="automation", token_env="RIFT_OPERATOR_TOKEN", control=true, publish={"rift.perms.command","rift.perms.revision",
        "rift.perms.subject.get","rift.perms.groups.get","rift.perms.group.get","rift.perms.context","rift.control.*"}},
    """
    rules = """
      permissions = {
        report_contexts = {"region", "tag"},
        groups = {
          default = { permissions = { ["chat.read"] = true } },
          builder = {
            weight = 7, prefix = "[Build] ",
            meta = { ["rift.visible-to"] = {value="staff.see",contexts={region="spawn"}} },
            permissions = {
              ["build.*"] = true,
              ["build.delete"] = false,
              ["world.edit"] = {value=true,contexts={world="spawn",server="lobby"}},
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
        for cmd in ['export denied.json', '"IMPORT" denied.json']:
            assert not (await service(operator, COMMAND, {"line": cmd}))["accepted"]
        assert not (node.root / "denied.json").exists()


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
                      {"tag": "a" * 189}, {"tag": [str(i) for i in range(17)]}]:
            await service(client, CONTEXT, dict(REPORT, contexts=value), ok=False)
        for ttl in [-1, 0, 499, 15001, "500", None]:
            await service(client, CONTEXT, dict(REPORT, ttl_ms=ttl), ok=False)
        await service(client, CONTEXT, {"uuid": ID}, ok=False)
        for actor in ["Builder", str(uuid4()), None]:
            await service(client, CONTEXT, dict(REPORT, uuid=actor), ok=False)
        assert in_zone(node), "bad reports must leave the previous report intact"
        assert await service(client, CONTEXT, dict(REPORT, contexts={}))
        assert not in_zone(node)
        assert await service(client, CONTEXT, dict(REPORT, ttl_ms=500))
        assert in_zone(node)
        await asyncio.sleep(.60)
        assert not in_zone(node), "a stalled calculator must lose its lease"
        row = (await service(client, "rift.network.players"))[0]
        assert row["listed"] and "visible_to" not in row
        assert await service(client, CONTEXT, REPORT)
        # Reload must revoke reports and preserve rejected policy updates atomically.
        node.config.write_text(source.replace('{"region", "tag"}', '{"gamemode"}'))
        node.command("reload", ok=False)
        assert in_zone(node)
        node.config.write_text(source.replace('{"region", "tag"}', '{}'))
        node.command("reload")
        assert not in_zone(node)
        await service(client, CONTEXT, REPORT, ok=False)
        node.config.write_text(source)
        node.command("reload")
        assert not in_zone(node), "old reports must not revive"
        assert await service(client, CONTEXT, REPORT)
        assert in_zone(node)


async def probe(node, source, cmd, java):
    env = dict(os.environ, RIFT_BUS_ADDRESS=f"{HOST}:{node.bus}", RIFT_BUS_SERVER_NAME="localhost",
               RIFT_BUS_CERT=str(node.root / "ca.pem"), RIFT_BUS_TOKEN=node.env["RIFT_BACKEND_TOKEN"],
               RIFT_SERVER_NAME="lobby")
    player = Player(node.game, "Builder", 774)
    process = None
    try:
        assert player.where() == "lobby"
        assert not in_zone(node), "context leaked into the next session"
        process = await asyncio.create_subprocess_exec(*cmd, ID, cwd=node.root, env=env, stdout=asyncio.subprocess.PIPE)

        async def expect(marker):
            while True:
                data = await asyncio.wait_for(process.stdout.readline(), 35)
                if data.strip() == marker.encode():
                    return
                assert data, (marker, node.log.read_text())

        await expect("READY")
        assert in_zone(node)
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
        assert await asyncio.wait_for(process.wait(), 10) == 0
    finally:
        if player is not None:
            player.close()
        if process and process.returncode is None:
            process.kill()
            await process.wait()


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


async def run(args):
    with closing(Backend("lobby")) as lobby, closing(Backend("games")) as games:
        with network(args.binary.resolve(strict=True), ["solo"]) as (node,):
            source = configuration(node, lobby, games)
            for keys in ['{"Server"}', '{"group"}', '{"world"}', '{"dimension"}', '{"gameMode"}',
                         '{"region","REGION"}', '{"not a key"}', '{"region",false}']:
                node.check(source.replace('{"region", "tag"}', keys), False)
            node.start(source)
            with closing(Player(node.game, "Builder", 774)) as player:
                assert player.where() == "lobby"
                await permissions(node)
                await contexts(node, source)
            print("Passed backend snapshots, actor ownership, grants, commands and expiring contexts.")
            if args.java:
                version = (ROOT / "VERSION").read_text().strip()
                build = os.getenv("RIFT_JAVA_BUILD_DIR")

                def output(module):
                    return Path(build).resolve() / module if build else ROOT / "java" / module / "build"

                jars = [output("client") / "libs" / f"rift-client-{version}-all.jar",
                        output("paper") / "libs" / f"RiftPerms-{version}.jar"]
                for jar in jars:
                    classes = output("client") / "classes/java/test"
                    classpath = os.pathsep.join(map(str, (classes, jar.resolve(strict=True))))
                    await probe(node, source, ["java", "-cp", classpath, "io.github.jotrorox.rift.InteropProbe"], True)
                    print(f"Passed Java networking, permissions and reconnect with {jar.name}.")
                with closing(Player(node.game, "Builder", 774)) as player:
                    assert player.where() == "lobby"
                    await paper_hooks(node)
            if args.pumpkin:
                (node.root / "config.toml").write_text('report_contexts = ["region", "tag"]\n')
                await probe(node, source, [str(args.pumpkin.resolve(strict=True))], False)
                print("Passed Pumpkin client permission checks, edits and reconnect.")
            assert not lobby.errors and not games.errors, (lobby.errors, games.errors)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    parser.add_argument("--java", action="store_true", help="exercise the built standalone and Paper jars")
    parser.add_argument("--pumpkin", type=Path, help="path to the built Pumpkin client probe")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
