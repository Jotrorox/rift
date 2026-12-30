#!/usr/bin/env python3
"""Exercise permissions = true on managed servers with disposable loopback games.

    python tests/managed_permissions.py --binary ./rift

The jar beside the test executable is a placeholder. An independent QUIC
client logs in with the credentials that each game receives from Rift.
"""
import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time

from bus_gyr import HOST, OK, binary_argument, failure, frame, network, request, send_one, service, string
from managed_gyr import free_range

VERSION = (Path(__file__).resolve().parents[1] / "VERSION").read_text().strip()


def game():
    """Record what the launch provided, then wait for the stop command."""
    keys = ("RIFT_SERVER_", "RIFT_BUS_")
    record = {k: v for k, v in os.environ.items() if k.startswith(keys)}
    plugins = Path("plugins")
    record["plugins"] = sorted(p.name for p in plugins.iterdir()) if plugins.is_dir() else []
    with socket.create_server((HOST, int(os.environ["RIFT_SERVER_PORT"]))):
        temporary = Path("record.temporary")
        temporary.write_text(json.dumps({**record, "pid": os.getpid()}))
        temporary.replace("record.json")
        for line in sys.stdin:
            if line.strip() == "stop":
                break


def configuration(node, first, extra="", lobby="permissions=true", more="", kept=""):
    command = ",".join(json.dumps(x) for x in (sys.executable, str(Path(__file__).resolve()), "--game-child"))
    launch = f"command={{{command}}},autostart=true,start_timeout_ms=5000,stop_timeout_ms=800"
    return f"""return {{
      authentication={{allow_offline_hooks=true}},
      listeners={{public="{HOST}:{node.game}"}}, routes={{public="lobby"}},
      backends={{lobby="{HOST}:{first}"}},
      admin={{listen="{HOST}:{node.admin}"}},
      permissions={{groups={{default={{permissions={{["build.place"]=true}}}}}}}},
      managed_servers={{lobby={{directory="lobby",{launch},{lobby},{kept}}}}},
      service_groups={{arena={{instances=1,port_range={{{first + 1},{first + 1}}},permissions=true,{launch}}}}},
      {more} {extra}
    }}"""


def launched(node, folder, before=None):
    end = time.monotonic() + 8
    while time.monotonic() < end:
        states = {s["name"]: s for s in node.command("servers")["servers"]}
        try:
            value = json.loads((node.root / folder / "record.json").read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            value = None
        name = Path(folder).name
        if value and states[name]["state"] == "running" and states[name]["pid"] and value["pid"] != before:
            return value
        time.sleep(.03)
    raise AssertionError((folder, states, node.log.read_text()))


async def ask(node, env):
    """Verify the broker with the game's own CA and read the permission revision."""
    node.env["GAME_TOKEN"] = env["RIFT_BUS_TOKEN"]
    host, _, port = env["RIFT_BUS_ADDRESS"].rpartition(":")
    assert host == HOST and env["RIFT_BUS_SERVER_NAME"] == "localhost"
    node.bus = int(port)
    shutil.copyfile(env["RIFT_BUS_CERT"], node.root / "ca.pem")
    async with node.client("GAME_TOKEN") as client:
        await service(client, "rift.perms.revision")
        subject = await service(client, "rift.perms.subject.get", {"uuid": "07" * 16})
        assert any(n["key"] == "build.place" and n["v"] for n in subject["entries"]), subject


async def refused(node, env):
    node.env["GAME_TOKEN"] = env["RIFT_BUS_TOKEN"]
    async with node.client(None) as client:
        try:
            assert await send_one(client, frame(1, string(env["RIFT_BUS_TOKEN"]))) != OK
        except asyncio.IncompleteReadError:
            pass


def restart(node, name):
    before = json.loads((node.root / name / "record.json").read_text())["pid"]
    node.command(f"restart {name}")
    return launched(node, name, before)


async def flag(node, jar):
    first = free_range(2)
    source = configuration(node, first)
    broker = node.root / "solo.lua.broker"
    (node.root / "lobby/plugins").mkdir()
    (node.root / "lobby/plugins/Other.jar").write_bytes(b"operator")
    (node.root / "lobby/plugins/RiftPermsBridge.jar").write_bytes(b"bridge")
    (node.root / "lobby/plugins/RiftPerms-old.jar").mkdir()

    # Checking a configuration must neither create keys nor touch a server.
    node.check(source, True)
    assert not broker.exists() and not (node.root / "lobby/plugins/RiftPerms.jar").exists()
    node.check(source.replace("permissions=true", "permissions='yes'"), False)
    node.check(source.replace("permissions=true", "permissions={}"), False)
    node.check(source.replace("permissions=true", "messaging=false,permissions=true"), False)
    node.check(configuration(node, first, extra="messaging=false,"), False)
    vanilla = "templates={game={software={type='vanilla',version='1.21.8'}}},"
    node.check(configuration(node, first, more=vanilla, lobby="template='game',permissions=true"), False)
    node.check(configuration(node, first, more=vanilla.replace("vanilla", "paper"),
                             lobby="template='game',permissions=true"), True)

    # A custom plugin is a launch asset even if the server has no template.
    custom = configuration(node, first, lobby="permissions={plugin='shared/plugin.jar'}")
    disposable = custom.replace("arena={", "arena={template='game',storage='disposable',").replace(
        "return {", "return {templates={game={directory='base'}},")
    backups = custom.replace("return {", "return {backups={directory='backups',interval_ms=0},")
    for protected in (disposable, backups):
        node.check(protected, True)
        node.check(protected.replace("shared/plugin.jar", "servers/arena/plugin.jar"), False)

    node.start(source)
    lobby, arena = launched(node, "lobby"), launched(node, "servers/arena")
    others = ["Other.jar", "RiftPermsBridge.jar", "RiftPerms-old.jar"]
    assert lobby["plugins"] == sorted(others + ["RiftPerms.jar"]) and arena["plugins"] == ["RiftPerms.jar"]
    assert (node.root / "lobby/plugins/RiftPerms.jar").read_bytes() == jar.read_bytes()
    assert (node.root / "lobby/plugins/Other.jar").read_bytes() == b"operator"
    assert arena["RIFT_SERVER_GROUP"] == "arena" and lobby["RIFT_BUS_TOKEN"] != arena["RIFT_BUS_TOKEN"]
    if os.name == "posix":
        assert broker.stat().st_mode & 0o777 == 0o700
        assert all(p.stat().st_mode & 0o777 == 0o600 for p in broker.iterdir())
    # The server gets the public certificate only.
    assert b"PRIVATE" not in Path(lobby["RIFT_BUS_CERT"]).read_bytes()
    await ask(node, lobby)
    await ask(node, arena)

    # An updated release reaches the server at its next launch. A jar that
    # the operator put there stays the only one.
    jar.write_bytes(b"next release" * 9000)
    again = restart(node, "lobby")
    assert (node.root / "lobby/plugins/RiftPerms.jar").read_bytes() == jar.read_bytes()
    await refused(node, lobby)
    await ask(node, again)
    node.command("stop lobby")
    (node.root / "lobby/plugins/RiftPerms.jar").rename(node.root / "lobby/plugins/RiftPerms-0.9.jar")
    pid = again["pid"]
    end = time.monotonic() + 5
    while next(s for s in node.command("servers")["servers"] if s["name"] == "lobby")["state"] != "stopped":
        assert time.monotonic() < end
        time.sleep(.03)
    node.command("start lobby")
    own = launched(node, "lobby", pid)
    assert own["plugins"] == sorted(others + ["RiftPerms-0.9.jar"]), own["plugins"]

    # A restarted proxy keeps its certificate and its port.
    files = {p.name: p.read_bytes() for p in broker.iterdir()}
    address = own["RIFT_BUS_ADDRESS"]
    node.stop()
    node.start(source)
    after = launched(node, "lobby", own["pid"])
    assert after["RIFT_BUS_ADDRESS"] == address
    assert files == {p.name: p.read_bytes() for p in broker.iterdir()}
    await ask(node, after)
    node.stop()
    # Another program may own that port in the meantime.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy:
        busy.bind((HOST, int(address.rpartition(":")[2])))
        node.start(source)
        moved = launched(node, "lobby", after["pid"])
        assert moved["RIFT_BUS_ADDRESS"] != address
        assert (broker / "port").read_text().strip() == moved["RIFT_BUS_ADDRESS"].rpartition(":")[2]
        await ask(node, moved)
        node.stop()


async def kept(node):
    """A game that outlives the proxy finds the same broker again."""
    first = free_range(2)
    source = configuration(node, first, kept="keep_running=true,keep_timeout_ms=30000")
    node.start(source)
    lobby = launched(node, "lobby")
    await ask(node, lobby)
    node.stop()
    # The kept process is bound to the original broker address. An
    # unsuccessful reattachment must leave it available for a retry.
    port = node.root / "solo.lua.broker/port"
    original = port.read_bytes()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as busy:
        busy.bind((HOST, int(original)))
        failed = subprocess.run([node.binary, "--config", node.config], cwd=node.root, env=node.env,
                                capture_output=True, timeout=10)
        assert failed.returncode != 0 and b"cannot claim kept server" in failed.stderr, failed.stderr
        assert port.read_bytes() == original
    node.start(source)
    assert launched(node, "lobby")["pid"] == lobby["pid"]
    await ask(node, lobby)
    node.command("stop lobby")
    end = time.monotonic() + 5
    while next(s for s in node.command("servers")["servers"] if s["name"] == "lobby")["state"] != "stopped":
        assert time.monotonic() < end
        time.sleep(.03)


async def custom(node, jar):
    """A native plugin keeps its name, and explicit grant lists stay small."""
    first = free_range(2)
    library = node.root / "librift_permissions_pumpkin.so"
    library.write_bytes(b"native")
    jar.unlink()
    source = configuration(node, first, lobby=f"permissions={{plugin='{library.name}'}},messaging={{publish={{'game.score'}}}}")
    source = source.replace("instances=1", "instances=0")
    node.start(source)
    lobby = launched(node, "lobby")
    assert lobby["plugins"] == [library.name]
    await ask(node, lobby)
    async with node.client("GAME_TOKEN") as client:
        failure(await request(client, "rift.perms.apply", b"{}"), 1)
    # Without the jar a server with the flag must not start unprotected.
    node.command("create arena")
    end = time.monotonic() + 5
    while "RiftPerms jar is missing" not in node.log.read_text():
        assert time.monotonic() < end, node.log.read_text()
        time.sleep(.03)
    assert not (node.root / "servers/arena/record.json").exists()


def main():
    binary = binary_argument()

    def run(check, limit, *, release=True):
        with network(binary, ["solo"]) as (node,):
            # Rift looks beside its real executable, so it needs its own name.
            folder = node.root / "release"
            folder.mkdir()
            node.binary = folder / binary.name
            try:
                os.link(binary, node.binary)
            except OSError:
                shutil.copy2(binary, node.binary)
            (node.root / "lobby").mkdir()
            jar = folder / f"RiftPerms-{VERSION}.jar"
            jar.write_bytes(b"this release" * 9000)
            asyncio.run(asyncio.wait_for(check(node, jar) if release else check(node), limit))

    run(flag, 60)
    if os.name == "posix":
        run(kept, 30, release=False)
    run(custom, 30)
    print("ok: permissions = true installs RiftPerms, issues logins and runs a private broker")


if __name__ == "__main__":
    if sys.argv[1:] == ["--game-child"]:
        game()
    else:
        main()
