#!/usr/bin/env python3
"""Exercise RiftPerms on a disposable copy of a configured Paper runtime.

Supply an existing Paper installation with a populated libraries directory,
cache, versions and its own accepted eula.txt. Nothing in that tree is changed.
"""

import argparse
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import time
from zipfile import ZipFile

from bus_gyr import HOST, network
from minecraft import process, read_varint, status_ready, string, unused_port, varint, wait_ready
from network_gyr import settings_id
from network_wire import NetworkClient, identity, read_string
from permissions_backends import backend_commands
from presentation_gyr import component, plain

PROTOCOL = 777
ID = identity("Builder")
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "paper"


def setup(directory, runtime, plugin, port, secret):
    if "eula=true" not in (runtime / "eula.txt").read_text().splitlines():
        raise ValueError("use an existing configured Paper server with its own accepted eula.txt")
    directory.mkdir()
    for name in ("server.jar", "eula.txt"):
        shutil.copyfile(runtime / name, directory / name)
    for name in ("libraries", "versions", "cache"):
        shutil.copytree(runtime / name, directory / name)

    plugins = directory / "plugins"
    plugins.mkdir()
    data = plugins / "RiftPerms"
    data.mkdir()
    (data / "config.yml").write_text("register_permissions: true\noffline_policy: last_snapshot\n")
    shutil.copyfile(plugin, plugins / plugin.name)
    classes = directory / "classes"
    libraries = os.pathsep.join(map(str, (directory / "libraries").rglob("*.jar")))
    subprocess.run(["javac", "-proc:none", "--release", "21", "-d", classes, "-cp", libraries,
                    FIXTURE / "RiftPermissionProbe.java"], check=True, timeout=60)
    with ZipFile(plugins / "probe.jar", "w") as jar:
        jar.write(FIXTURE / "plugin.yml", "plugin.yml")
        for path in classes.rglob("*.class"):
            jar.write(path, path.relative_to(classes))

    (directory / "whitelist.json").write_text(json.dumps([{"uuid": str(ID), "name": "Builder"}]))
    (directory / "server.properties").write_text(
        f"server-ip={HOST}\nserver-port={port}\nonline-mode=false\nenforce-secure-profile=false\n"
        "enable-rcon=false\nenable-query=false\nview-distance=2\nsimulation-distance=2\n"
        "level-type=minecraft:flat\ngenerate-structures=false\nspawn-monsters=false\n"
        'generator-settings={"biome":"minecraft:plains","layers":[{"block":"minecraft:stone","height":2}]}\n'
        "gamemode=creative\nwhite-list=true\nmax-players=4\n"
    )
    (directory / "config").mkdir()
    (directory / "config/paper-global.yml").write_text(
        "proxies:\n  velocity:\n    enabled: true\n    online-mode: false\n"
        f"    secret: '{secret}'\n"
    )


def configure(node, port):
    node.env["RIFT_BACKEND_TOKEN"] = secrets.token_hex(24)
    node.env["RIFT_FORWARDING_SECRET"] = secrets.token_hex(24)
    principal = """
      {name="server.lobby", token_env="RIFT_BACKEND_TOKEN",
       publish={"rift.perms.revision","rift.perms.subject.get","rift.perms.groups.get",
                "rift.perms.group.get","rift.perms.command","rift.perms.hello","rift.perms.register"},
       subscribe={"rift.perms.update","rift.perms.update.>"}},
    """
    rules = """
      forwarding = {mode="velocity"},
      network = {commands={rp=false}},
      permissions = {
        groups = {
          default = { permissions = { ["chat.read"] = true } },
          builder = {
            permissions = {
              ["rift.perms.check"] = true,
              ["world.enter"] = {value=true,contexts={server="lobby",world="world",gamemode="creative"}},
              ["build.*"] = true,
            },
          },
        },
        users = { ["%s"] = {inherits={"builder"}} },
      },
    """ % ID
    return node.source(backend=port, callback=rules).replace("principals = {", "principals = {" + principal)


def check_player(node):
    previous = backend_commands(node)
    with NetworkClient(node.game, name="Builder", chat=False, protocol=PROTOCOL) as player:
        player.deadline = time.monotonic() + 60
        while True:
            kind, body = player.next_packet()
            assert kind != "disconnect", body
            if kind == "packet" and player.phase == "play" and body[0] == player.packets["position"]:
                break

        def expect(allowed):
            wanted = f"local {ID} build={str(allowed).lower()} world=true missing=false".encode()
            until = time.monotonic() + 10
            while True:
                player.command("riftlocalcheck")
                answer = player.until("message", b"local ")
                if wanted in answer:
                    return
                assert time.monotonic() < until, (answer, wanted)
                time.sleep(0.35)

        expect(True)
        for line, choice in [("/rp c", "check"), ("/rp check Bu", "Builder"),
                             ("/rp check Builder rift.chat.c", "rift.chat.color")]:
            player.send(settings_id(PROTOCOL) + 1, varint(63) + string(line))
            _, payload = player.until("packet", 16 if PROTOCOL >= 778 else 15)
            data = io.BytesIO(payload)
            assert read_varint(data) == 63
            assert read_varint(data) == line.rfind(" ") + 1
            assert read_varint(data) == len(line.split(" ")[-1])
            assert read_varint(data) == 1 and read_string(data) == choice, (line, payload)
        player.command("rp check Builder build.place")
        raw = player.until("message")
        assert b"click_event" not in raw and b"open_url" not in raw, raw
        answer = component(io.BytesIO(raw), PROTOCOL)
        assert "Builder build.place = true" in plain(answer), answer
        assert b"green" in raw, answer
        assert backend_commands(node) == previous + [200]
        node.command(f"perms user {ID} permission set build.place false")
        expect(False)
        node.command(f"perms user {ID} permission unset build.place")
        expect(True)


def run(args):
    with network(args.binary.resolve(strict=True), ["solo"]) as (node,):
        port = unused_port()
        config = configure(node, port)
        root = node.root / "paper"
        setup(root, args.server_dir.resolve(strict=True), args.plugin.resolve(strict=True), port,
              node.env["RIFT_FORWARDING_SECRET"])
        node.start(config)
        env = dict(os.environ, RIFT_BUS_ADDRESS=f"{HOST}:{node.bus}", RIFT_BUS_SERVER_NAME="localhost",
                   RIFT_BUS_CERT=str(node.root / "ca.pem"), RIFT_BUS_TOKEN=node.env["RIFT_BACKEND_TOKEN"],
                   RIFT_SERVER_NAME="lobby")
        command = ["java", "-Xms256M", "-Xmx1024M", "-XX:ActiveProcessorCount=3", "-jar", "server.jar", "nogui"]
        log = root / "server.log"
        try:
            with process(command, root, log.name, server=True, env=env) as server:
                wait_ready(server, lambda: status_ready(port, PROTOCOL) and "Done (" in log.read_text(), log)
                check_player(node)
                registration = "rift.chat.color [server.lobby RiftPerms]"
                assert registration in node.command("perms registered")
                # Keep the same Paper JVM and plugin alive across a broker restart.
                node.stop()
                node.start(config)
                started = time.monotonic()
                while registration not in node.command("perms registered"):
                    assert time.monotonic() - started < 8, "RiftPerms did not re-register after proxy restart"
                    time.sleep(0.1)
                print(f"RiftPerms registered again in {time.monotonic() - started:.2f}s")
                check_player(node)
            cache = json.loads((root / "plugins/RiftPerms/replica.json").read_text())
            assert any(row["uuid"] == ID.hex and row["revision"] == cache["revision"] for row in cache["subjects"])
            print("Passed Paper permission discovery and snapshot persistence.")
        except Exception:
            print(log.read_text(errors="replace")[-5500:])
            raise
        contents = log.read_text()
        assert "Disabling RiftPerms" in contents, contents[-1000:]
        assert 0 <= contents.find("before join build=true") < contents.find("at join build=true"), contents[-2000:]
        assert "HorriblePlayerLoginEventHack" not in contents, "plugin disables Paper reconfiguration"
    print("ok: Paper login, Velocity UUID forwarding, Bukkit permission checks, contexts, edits and /rp")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--server-dir", type=Path, required=True)
    parser.add_argument("--plugin", type=Path, required=True)
    parser.add_argument("--protocol", type=int, default=PROTOCOL, help="the server's own protocol, 777 for 26.3 or 779 for 26.4.1")
    options = parser.parse_args()
    PROTOCOL = options.protocol
    run(options)
