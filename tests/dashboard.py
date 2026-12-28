"""Run embedded assets against real proxy, cluster, game and backup APIs."""

import argparse
import asyncio
from contextlib import closing, ExitStack
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading

from admin_gyr import EXECUTOR, OBSERVER, WEB, configuration, run
from admin_parity import HTTP, ROTATED, SUPERVISOR, USER, source as operator_source
from bus_gyr import network
from cluster_configuration import applied, source
from managed_groups import configs, wait_count, wait_for_slots
from managed_gyr import Proxy, await_condition, command, free_range, wait_job
from managed_peers import until
from proxy import Backend, Player
import s3_gyr as s3
from templates_gyr import JAR, mirror, pinned, repository


def exercise(suite, web, **settings):
    subprocess.run(
        ["node", Path(__file__).with_name("dashboard") / "check.cjs"],
        input=json.dumps(dict(suite=suite, web=web, operator=WEB, **settings)),
        text=True,
        check=True,
        timeout=60,
    )


def basic(binary):
    with (
        tempfile.TemporaryDirectory() as directory,
        closing(Backend("lobby")) as lobby,
        run(binary, Path(directory), configuration(lobby=lobby.port)) as proxy,
    ):
        with closing(Player(proxy.ports["listening"], "Alicia", 774)) as player:
            assert player.where() == "lobby"
        exercise("basic", proxy.ports["web"], status=proxy.ports["status"], viewer=OBSERVER)
        assert proxy.cli("directory", "Alicia")["player"]["language"] == "fr_CA"
        assert proxy.path.read_text() == proxy.source
        # Five structured edits, one rollback and a save/restore in the source editor.
        assert proxy.cli("status")["generation"] == 9
        assert proxy.cli("config")["source"] == proxy.source
        print("PASS restored configuration on disk and in the running proxy")
        first = proxy.source + "-- first host edit\n"
        second = proxy.source + "-- second host edit\n"
        for source_text in (first, second):
            proxy.path.write_text(source_text)
            assert proxy.cli("reload")["ok"]
        proxy.path.write_text("invalid edit on disk")
        assert proxy.cli("reload", success=False)
        exercise("fileReload", proxy.ports["web"], active=second, previous=first)
        assert proxy.path.read_text() == proxy.cli("config")["source"] == first


def cluster(binary):
    with closing(Backend("lobby")) as lobby, network(binary, ["alpha", "bravo", "charlie"]) as nodes:
        alpha = nodes[0]
        port = free_range(1)
        alpha.env["RIFT_WEB_TOKEN"] = WEB
        shared = source(nodes, 123).replace(":25566", f":{lobby.port}").replace("  admin =", f"""
  web = rift.peer == "alpha" and {{listen = "127.0.0.1:{port}"}} or false,
  admin =""")
        modules = alpha.root / "lua"
        modules.mkdir()
        for peer in nodes:
            peer.env["RIFT_PEER"] = peer.name
            (peer.root / ("state-" + peer.name)).mkdir()
            initial = modules / f"initial_{peer.name}.lua"
            initial.write_text("return true")
            peer.start(shared)
            initial.write_text("return false")
        asyncio.run(applied(nodes, shared, 123))
        alpha.config.write_text(shared + "-- uncommitted local edit\n")
        with ExitStack() as visitors:
            for i in range(81):
                client = visitors.enter_context(closing(Player(nodes[1].game, f"Visitor{i:02d}", 774)))
                assert client.where() == "lobby"
            await_condition(lambda: alpha.command("cluster")["remote_players"] == 81)
            exercise("cluster", port)
        asyncio.run(applied(nodes, shared + "-- published in dashboard\n", 123))


def access(binary):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        shutil.copy(Path(__file__).resolve().parents[1] / "components/tests/guard.wasm", root)
        base = free_range(5)
        extra = f"""
        components={{guard={{path="guard.wasm", config_json="{{}}"}}}},
        service_groups={{
            red={{instances=2,port_range={{{base+2},{base+3}}},{command()}}},
            blue={{instances=1,port_range={{{base+4},{base+4}}},{command()}}}
        }},backups={{directory="backups"}},"""
        source = configuration(base, base+1).replace("return {", "return {" + extra)
        source = source.replace('permissions = { "read" }', '''groups={"red"},
            permissions={"read","servers","console","logs","audit","transfer","drain","backups","files"}''')
        source = source.replace("operators = {", 'operators = { trace={token_env="RIFT_EXECUTOR",permissions={"logs"}},')
        source = source.replace('public = "lobby"', 'public = {["*"]="red", ["blue.test"]="blue"}')
        with run(binary, root, source) as proxy, ExitStack() as visitors:
            for name, host in (("GuestOne", "localhost"), ("GuestTwo", "blue.test")):
                player = visitors.enter_context(closing(Player(proxy.ports["listening"], name, 774, host)))
                assert not player.kicked, player.kicked
            assert {p["name"]: p["server"] for p in proxy.http("/api/players")["players"]} == {
                "GuestOne": "red", "GuestTwo": "blue"}
            matches = proxy.http("/api/players?q=gUeSt&limit=1", OBSERVER)
            assert [row["name"] for row in matches["players"]] == ["GuestOne"] and "next_offset" not in matches
            assert proxy.http("/api/players?q=blue", OBSERVER) == {"players": []}
            assert proxy.http("/api/players?q=guest&offset=1", OBSERVER) == {"players": []}
            for query in ("q=a&q=b", "q=%ff", "q=" + "a" * 97):
                proxy.http("/api/players?" + query, OBSERVER, expected=400)
            exercise("access", proxy.ports["web"], viewer=OBSERVER, logs=EXECUTOR)
            assert proxy.command("plugins status guard")["restarts"] == 1


def parity(binary):
    with tempfile.TemporaryDirectory() as directory, run(binary, Path(directory), operator_source()) as proxy:
        changes = [
            {"op": "create_group", "name": "staff", "weight": 4},
            {"op": "create_group", "name": "senior", "weight": 10},
            {"op": "set_track", "name": "ranks", "groups": ["default", "staff", "senior"]},
        ]
        for subject, node in [
            ({"group": "default"}, {"kind": "permission", "key": "example.*", "value": False}),
            ({"group": "staff"}, {"kind": "inherit", "group": "default", "value": True}),
            ({"group": "staff"}, {"kind": "permission", "key": "example.use", "value": True,
                                  "contexts": {"server": "lobby"}}),
            ({"group": "staff"}, {"kind": "meta", "key": "color", "value": "blue"}),
            ({"group": "senior"}, {"kind": "inherit", "group": "staff", "value": True}),
            ({"user": USER}, {"kind": "inherit", "group": "senior", "value": True}),
        ]:
            changes.append({"op": "set_node", "subject": subject, "node": node})
        proxy.http("/api/perms/apply", method="POST", body=json.dumps({"change": {"op": "batch", "changes": changes}}))
        assert proxy.save(proxy.source + "-- dashboard test\n", proxy.cli("config")["revision"])["applied"]
        exercise("parity", proxy.ports["web"], status=proxy.ports["status"], reader=ROTATED,
                 editor=EXECUTOR, deployer=SUPERVISOR, extension=HTTP)
        proxy.path.write_text(proxy.source.replace("  web = {", "  web = {api=false,"))
        assert proxy.command("reload")["ok"]
        exercise("extensionOnly", proxy.ports["web"], extension=HTTP)


def services(binary):
    with (
        network(binary, ["alpha", "bravo", "charlie"]) as nodes,
        closing(Backend("lobby")) as lobby,
        mirror() as artifacts,
    ):
        alpha = nodes[0]
        base = free_range(5)
        port = base + 4
        alpha.env["RIFT_WEB_TOKEN"] = WEB
        caps = {"bravo": "memory_mb=1024", "charlie": "max_instances=1,memory_mb=4096"}
        cfg = configs(nodes, base, lobby.port, budgets=caps)
        repo, first = repository(alpha.root)
        artifacts.catalog["/file"] = JAR
        cfg[alpha] = cfg[alpha].replace("return {", f"""
return {{
  web={{listen='127.0.0.1:{port}'}},
  template_sources={{world={{git='{repo.as_uri()}',ref='main'}}}},
  templates={{seed={{source='world',directory='base',{pinned(artifacts.url + '/file')}}}}},""")
        for peer in nodes:
            peer.start(cfg[peer])
        wait_for_slots(alpha, "inactive")
        exercise("services", port)
        wait_count(alpha, 1)
        until(lambda: alpha.command("templates"),
              lambda value: value["sources"][0]["commit"] == first and value["software"][0]["cached"])
        assert artifacts.calls["/file"] == 1


def backups(binary):
    with tempfile.TemporaryDirectory() as directory, s3.Bucket() as bucket:
        root = Path(directory)
        (root / "game").mkdir()
        progress = root / "game" / "progress"
        progress.write_text("saved")
        base = free_range(4)
        port = base + 3
        settings = f"""web={{listen='127.0.0.1:{port}'}},
          managed_servers={{lobby={{directory='game', {command()}}}}},
          backups={{directory='snapshots',keep=2,
                   s3={{bucket='{s3.BUCKET}',region='{s3.REGION}',prefix='{s3.PREFIX}',
                        session_token_env='TEST_SESSION',endpoint='http://127.0.0.1:{bucket.server_port}'}}}}"""
        proxy = Proxy(binary, root, base, f"lobby='127.0.0.1:{base+2}'", "lobby", settings)
        proxy.env.update(RIFT_WEB_TOKEN=WEB, RIFT_BACKUP_ACCESS_KEY=s3.ACCESS,
                         RIFT_BACKUP_SECRET_KEY=s3.SECRET, TEST_SESSION=s3.TOKEN)
        thread = threading.Thread(target=bucket.serve_forever, daemon=True)
        thread.start()
        try:
            with proxy.running():
                proxy.request("start lobby")
                proxy.wait("lobby", "running")
                proxy.request("stop lobby")
                proxy.wait("lobby", "stopped")
                proxy.request("backup lobby")
                wait_job(proxy, "lobby")
                progress.write_text("unsaved")
                exercise("backups", port)
                wait_job(proxy, "lobby")
                assert not bucket.errors, bucket.errors
                assert progress.read_text() == "saved"
        finally:
            bucket.shutdown()
            thread.join()


if __name__ == "__main__":
    suites = (basic, parity, access, cluster, services, backups)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    parser.add_argument("--only", choices=[f.__name__ for f in suites])
    args = parser.parse_args()
    for suite in suites:
        if not args.only or args.only == suite.__name__:
            suite(args.binary.resolve(strict=True))
