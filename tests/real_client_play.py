#!/usr/bin/env python3
"""Check vanilla 26.4 and 26.4.1 client state across a live Rift transfer."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from pathlib import Path
import re
import subprocess
import time
from zipfile import ZipFile

from bus_gyr import network
import real_client as rc


def compile_probe(prepared, directory):
    java = Path(rc.find_java(prepared.java_major))
    source = rc.HERE / "fixtures/real-client/GameplayProbe.java"
    subprocess.run([java.with_name("javac"), "-proc:none", "-cp", os.pathsep.join(map(str, prepared.classpath)),
                    "-d", directory, source], check=True, timeout=60)
    agent = directory / "gameplay.jar"
    with ZipFile(agent, "w") as jar:
        jar.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\r\nPremain-Class: GameplayProbe\r\n\r\n")
        jar.write(directory / "GameplayProbe.class", "GameplayProbe.class")
    return agent


def configuration(node, lobby, arena):
    return f"""
rift.command("shop", {{console=true, run=function(p)
  assert(rift.menu(p.args, {{id="shop", title="Rift shop", rows=1,
    slots={{{{slot=0, item="emerald"}}}}}}))
  return "opened"
end}})
return {{
  authentication={{allow_offline_hooks=true}},
  listeners={{public="127.0.0.1:{node.game}"}},
  admin={{listen="127.0.0.1:{node.admin}"}},
  backends={{
    lobby={{address="127.0.0.1:{lobby.port}", version=778}},
    arena={{address="127.0.0.1:{arena.port}", version=779}},
  }},
  routes={{public="lobby"}},
}}
"""


def exercise(node, version, root, lobby, arena):
    name = rc.default_name()
    agent = compile_probe(rc.setup(version), root)

    def drive(result):
        (Path(result.log_dir) / "joined").touch()
        for backend, server, block, item, mob in [
            ("lobby", lobby, "gold_block", "diamond_sword", "pig"),
            ("arena", arena, "diamond_block", "iron_axe", "cow"),
        ]:
            if backend == "arena":
                node.command(f"transfer {name} arena")
            assert server.wait_for(f"{name} joined the game", 10), server.log()[-1200:]
            server.command(f"tp {name} 8.5 65 8.5")
            server.command(f"execute unless block 8 64 8 minecraft:{block} run setblock 8 64 8 minecraft:{block}")
            server.command(f"give {name} minecraft:{item}")
            server.command(f"summon minecraft:{mob} 8.5 65 8.5 {{NoAI:1b,NoGravity:1b}}")
            for opened in (False, True):
                if opened:
                    assert node.command(f"plugins run shop {name}") == "opened"
                state = rf"\[rift-gameplay\] {backend} item=true mob=true menu={str(opened).lower()} chunks=[1-9]\d*"
                deadline = time.monotonic() + 10
                while True:
                    log = Path(result.client_log).read_text(errors="replace")
                    if observed := re.search(state, log):
                        print(version, observed.group())
                        break
                    assert time.monotonic() < deadline, (state, server.log()[-1200:])
                    time.sleep(0.1)
            server.command(f"say ready-{backend}")
            # A console write only queues the command. Do not disconnect the
            # backend for the transfer until the client has received its reply.
            deadline = time.monotonic() + 10
            while not any(f"ready-{backend}" in line for line in result.chat):
                assert time.monotonic() < deadline, (backend, result.chat)
                time.sleep(0.1)

    with ThreadPoolExecutor(max_workers=1) as pool:
        tasks = []
        result = rc.join(version, "127.0.0.1", node.game, name=name, stay=35, log_dir=root,
                         probe=agent, on_joined=lambda result: tasks.append(pool.submit(drive, result)),
                         expect_chat=["ready-lobby", "ready-arena"])
        print(result.report())
        for task in tasks:
            task.result()
        assert tasks and result.ok, result.reason


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--accept-eula", action="store_true", required=True,
                        help="accept the Minecraft EULA (https://aka.ms/MinecraftEULA)")
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--log-dir", type=Path)
    args = parser.parse_args()
    if not __debug__:
        parser.error("run with Python assertions enabled")
    root = rc.run_dir("play", args.log_dir)
    print("Logs:", root)
    with ExitStack() as cleanup:
        lobby = rc.Server("26.4", root / "lobby")
        cleanup.callback(lobby.stop)
        arena = rc.Server("26.4.1", root / "arena")
        cleanup.callback(arena.stop)
        with network(args.binary.resolve(strict=True), ["solo"]) as (node,):
            node.start(configuration(node, lobby, arena))
            for version in ("26.4.1", "26.4"):
                exercise(node, version, root, lobby, arena)


if __name__ == "__main__":
    main()
