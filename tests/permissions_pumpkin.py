#!/usr/bin/env python3
"""Exercise the native permission plugin on the exact Pumpkin server built alongside it.

Supply both local artifacts. A release binary built with another version of
Pumpkin or rustc cannot be used with a native Rust plugin.
"""

import argparse
import json
import os
from pathlib import Path
import secrets
import shutil
import time

from bus_gyr import HOST, network
from minecraft import process, pumpkin_config, status_ready, unused_port, wait_ready
from network_wire import NetworkClient, identity
from permissions_backends import backend_commands

PROTOCOL = 777
ID = identity("Builder")


def config(node, port):
    node.env["RIFT_BACKEND_TOKEN"] = secrets.token_hex(24)
    node.env["RIFT_FORWARDING_SECRET"] = secrets.token_hex(24)
    principal = """
      {name="server.lobby", token_env="RIFT_BACKEND_TOKEN",
       publish={"rift.perms.revision","rift.perms.subject.get","rift.perms.command","rift.perms.context",
                "rift.perms.hello","rift.perms.register","rift.perms.groups.get"},
       subscribe={"rift.perms.update","rift.perms.update.>"}},
    """
    rules = """
      forwarding = {mode="velocity"},
      network = {commands={rp=false}},
      permissions = {
        report_contexts = {"region"},
        groups = {
          default = { permissions = { ["chat.read"] = true } },
          builder = {
            permissions = {
              ["rift:perms"] = {value=true,contexts={server="lobby",gamemode="creative"}},
              ["rift.perms.check"] = true,
              ["zone.enter"] = {value=true,contexts={region="spawn"}},
              ["build.*"] = true,
            },
          },
        },
        users = { ["%s"] = {inherits={"builder"}} },
      },
    """ % ID
    return node.source(backend=port, callback=rules).replace("principals = {", "principals = {" + principal)


def check_player(node, regions):
    with NetworkClient(node.game, name="Builder", chat=False, protocol=PROTOCOL) as player:
        player.deadline = time.monotonic() + 60
        while True:
            kind, body = player.next_packet()
            assert kind != "disconnect", body
            if kind == "packet" and player.phase == "play" and body[0] == player.packets["keepalive"]:
                break

        def ask():
            # The proxy handles /perms directly. Its alias /rp belongs to Pumpkin.
            player.command("rp check Builder build.place")
            # A rejected Brigadier command also sends a separate context hint.
            # Ignore that hint and unrelated join messages.
            while True:
                answer = player.until("message")
                if b"command.unknown.command" in answer or b"Builder build.place = true" in answer:
                    return answer

        def expect(allowed):
            for _ in range(10):
                answer = ask()
                if (b" = true" in answer) == allowed:
                    return answer
                time.sleep(0.25)
            raise AssertionError((allowed, answer))

        assert b"green" in expect(True)
        assert backend_commands(node) == [200]
        scoped = "server=lobby gamemode=creative"
        if regions:
            # The second native plugin registers a calculator via the typed service.
            # Wait for the first fresh report from the permission plugin.
            deadline = time.monotonic() + 10
            while not node.command("perms check Builder zone.enter").endswith(" = true"):
                assert time.monotonic() < deadline, "missing native context report"
                time.sleep(0.1)
            scoped += " region=spawn"
        # The command is locally guarded by rift:perms. Removing the permission
        # must take effect on this connection, and never reach the proxy.
        node.command(f"perms user {ID} permission set rift:perms false {scoped}")
        assert b"command.unknown.command" in expect(False)
        previous = backend_commands(node)
        assert b"command.unknown.command" in ask()
        assert backend_commands(node) == previous
        node.command(f"perms user {ID} permission set rift:perms true {scoped}")
        expect(True)


def run(args):
    plugin = args.plugin.resolve(strict=True)
    pumpkin = args.server.resolve(strict=True)
    with network(args.binary.resolve(strict=True), ["solo"]) as (node,):
        port = unused_port()
        node.start(config(node, port))
        root = node.root / "pumpkin"
        (root / "plugins").mkdir(parents=True)
        shutil.copy2(plugin, root / "plugins" / plugin.name)
        if args.regions:
            regions = args.regions.resolve(strict=True)
            shutil.copy2(regions, root / "plugins" / regions.name)
        data = root / "plugins" / "data" / "rift-permissions-pumpkin"
        data.mkdir(parents=True)
        (data / "config.toml").write_text(
            'register_permissions = true\noffline_policy = "last_snapshot"\n' +
            ('report_contexts = ["region"]\n' if args.regions else '')
        )
        settings = pumpkin_config(port, True, "Rift permission tests")
        settings = settings.replace("[plugins]\nenabled = false", "[plugins]\nenabled = true")
        settings += '\n[networking.proxy]\nenabled = true\n[networking.proxy.velocity]\nenabled = true\n'
        settings += 'secret = "' + node.env["RIFT_FORWARDING_SECRET"] + '"\n'
        (root / "pumpkin.toml").write_text(settings)
        log = root / "server.log"
        env = dict(os.environ, RIFT_BUS_ADDRESS=f"{HOST}:{node.bus}", RIFT_BUS_SERVER_NAME="localhost",
                   RIFT_BUS_CERT=str(node.root / "ca.pem"), RIFT_BUS_TOKEN=node.env["RIFT_BACKEND_TOKEN"],
                   RIFT_SERVER_NAME="lobby")
        try:
            with process([str(pumpkin)], root, log.name, server=True, env=env) as server:
                wait_ready(server, lambda: status_ready(port, PROTOCOL), log)
                wait_ready(server, lambda: "Rift permissions started" in log.read_text(), log, timeout=15)
                check_player(node, args.regions is not None)
                assert "rift:perms [server.lobby" in node.command("perms registered")
                assert server.poll() is None
            assert server.returncode == 0, server.returncode
            cache = json.loads((data / "replica.json").read_text())
            assert any(row["uuid"] == ID.hex and row["revision"] == cache["revision"] for row in cache["subjects"])
            print("Passed Pumpkin permission discovery and snapshot persistence.")
            print("Passed native Pumpkin login, Velocity UUID forwarding, local permission checks, edits and commands.")
            if args.regions:
                print("Passed native Pumpkin service registration, custom calculator and proxy context reports.")
        except Exception:
            print(log.read_text()[-4000:])
            print(node.log.read_text()[-1500:])
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    parser.add_argument("--server", type=Path, required=True, help="matching Pumpkin binary")
    parser.add_argument("--plugin", type=Path, required=True, help="built native dylib, so or dll")
    parser.add_argument("--regions", type=Path, help="built regions example plugin")
    run(parser.parse_args())
