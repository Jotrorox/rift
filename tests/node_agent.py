#!/usr/bin/env python3
"""Exercise game-only hosts, setup, shared placement and operator control over QUIC.

    python tests/node_agent.py --binary ./rift
"""
from contextlib import closing
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import time

from bus_gyr import binary_argument, CLUSTER_MEMBERS, HOST, network
from managed_files import exercise, request
from managed_groups import operation, slots, wait_count
from managed_gyr import command, free_range
from managed_hosts import api, machines
from managed_peers import demand, login, membership, online, service, until


def invoke(node, *args, ok=True):
    result = subprocess.run([node.binary, *args], cwd=node.root, env=node.env,
                            capture_output=True, timeout=15, text=True)
    assert (result.returncode == 0) == ok, (args, result.stderr)
    return result.stdout


def start_agent(node, source, *, watch=False, identity=None):
    node.config.write_text(source)
    env = {k: v for k, v in node.env.items() if k not in (
        "RIFT_CLUSTER_TOKEN", "RIFT_PEER", "RIFT_ADMIN_TOKEN", "RIFT_BUS_TOKEN")}
    with node.log.open("ab") as log:
        begin = log.tell()
        node.process = subprocess.Popen([node.binary, "node", "--config", node.config, *(["--watch"] if watch else [])],
                                        cwd=node.root, env=env, stdout=log, stderr=log)

    def alive():
        assert node.process.poll() is None, node.log.read_text()
        return node.log.read_bytes()[begin:].decode()

    until(alive, lambda text: f"game host {identity or node.name} started" in text)
    return alive


def connections(node, n):
    return until(lambda: machines(node), lambda rows: sum(row["state"] == "online" for row in rows.values()) == n)


def strict_reload(proxy):
    def check():
        result = subprocess.run([proxy.binary, "check", "--strict", proxy.config], cwd=proxy.root,
                                env=proxy.env, capture_output=True, timeout=15, text=True)
        return result.returncode, result.stdout, result.stderr

    # The health record for a running deployment is refreshed every 500 ms.
    _, stdout, _ = until(check, lambda result: result[0] == 0, timeout=5)
    assert "checked running deployment" in stdout, stdout
    proxy.command("reload")


def set_credential(proxy, host):
    token = secrets.token_hex(32)
    key = "RIFT_NODE_" + re.sub(r"[^A-Z0-9]", "_", host.name.upper()) + "_TOKEN"
    proxy.env[key] = host.env["RIFT_NODE_TOKEN"] = token
    return token


def generated(proxy, host, port):
    args = ("node", "init", host.name, "--address", HOST, "--port", str(port),
            "--controller", f"{HOST}:{proxy.bus}", "--controller-name", proxy.name,
            "--certificate", f"{proxy.name}.pem", "--private-key", f"{proxy.name}.key")
    before = set(proxy.root.iterdir())
    first = invoke(proxy, *args)
    secret = re.search(r"^RIFT_NODE_EAST_1_TOKEN=([a-f0-9]{64})$", first, re.M)[1]
    assert f"RIFT_NODE_TOKEN={secret}\n" in first
    assert secret not in invoke(proxy, *args)
    assert first.split("# /etc/systemd/system/rift-node.service\n")[1] == (
        Path(__file__).resolve().parents[1] / "examples/rift-node.service").read_text()
    assert before == set(proxy.root.iterdir()), "node init wrote files"
    assert "--controller" in invoke(proxy, "node", "init", "--help")
    assert "--config" in invoke(host, "node", "--help")
    token = set_credential(proxy, host)
    for extra in (("--server-name", "unrelated.invalid"), ("--binary", "relative"),
                  ("--user", "bob\nUser=root"), ("--root", "/../root"),
                  ("--game", "bad'quote"), ("--ca", "proxy.pem"), ("--address", HOST)):
        assert token not in invoke(proxy, *args, *extra, ok=False)
    for invalid in ("0.0.0.0", "224.1.1.1", "test.example", "10.0.1.2:7445"):
        invoke(proxy, *args[:4], invalid, *args[5:], ok=False)
    invoke(proxy, *args[:2], "local", *args[3:], ok=False)
    proxy.env["RIFT_NODE_EAST_1_TOKEN"] = "short"
    invoke(proxy, *args, ok=False)
    proxy.env["RIFT_NODE_EAST_1_TOKEN"] = token
    output = invoke(proxy, *args, "--root", str(host.root), "--user", "games", "--binary", "/opt/rift")
    assert "ExecStart=/opt/rift node " in output and "User=games" in output and output.count(token) == 2
    controller = output.split("# rift.lua\n")[1].split("\n\n#")[0]
    agent = output.split("# /etc/rift/node.lua\n")[1].split("\n\n#")[0].replace("/etc/rift/ca.pem", "ca.pem")
    proxy.check(controller, True)
    game = host.root / "servers/survival"
    game.mkdir(parents=True)
    host.check(agent, True)
    assert not (game / "starts").exists()
    discovered = invoke(proxy, "node", "init", host.name, "--address", HOST, "--config", proxy.config)
    assert f"['{proxy.name}'] = '{HOST}:{proxy.bus}'" in discovered and discovered.count(token) == 2
    alternate = proxy.env["EXISTING_NODE_KEY"] = secrets.token_hex(32)
    proxy.config.write_text(controller.replace("['east-1'] = {}", "['east-1'] = {token_env='EXISTING_NODE_KEY'}"))
    custom = invoke(proxy, "node", "init", host.name, "--address", HOST, "--config", proxy.config)
    assert "token_env = 'EXISTING_NODE_KEY'" in custom and f"EXISTING_NODE_KEY={alternate}\n" in custom
    assert custom.count(alternate) == 2 and token not in custom
    controller = controller.replace("return {", f"""return {{
        admin={{listen='{HOST}:{proxy.admin}'}}, shutdown_timeout_ms=1500,
        backups={{directory='mirror',interval_ms=0}},""", 1).replace("127.0.0.1:25565", f"{HOST}:{proxy.game}")
    agent = agent.replace("command = { 'java', '-jar', 'server.jar', '--nogui', '--port', '{port}' }", command())
    agent = agent.replace("return {", """return {
        backups={directory='snapshots',interval_ms=0}, shutdown_timeout_ms=1500,""", 1)
    return controller, agent, game


def named(nodes):
    proxy, host, spare = nodes
    port = free_range(2)
    controller, agent, game = generated(proxy, host, port)
    token = host.env["RIFT_NODE_TOKEN"]
    for entry in ("listeners={play='127.0.0.1:0'}", "routes={play='survival'}", "limits={max_players=2}",
                  "cluster={}", "admin={}", "web={}", "messaging={}"):
        host.check(agent.replace("return {", "return {" + entry + ","), False)
    host.check(agent.replace("exports = { 'survival' }", "exports = {}"), False)
    host.check(agent.replace("controllers = { 'proxy' }", "controllers = { 'unknown' }"), False)
    host.check(agent.replace("ca.pem", "proxy.pem"), False)
    host.check(agent.replace("controllers = { 'proxy' }", "controllers = { 'proxy', 'proxy' }"), False)
    for bad_name in ("bad..name", "*.example", "[::1]"):
        host.check(agent.replace("node = {", f"node = {{server_name='{bad_name}',"), False)
    for bad_endpoint in ("bad..name:7445", "localhost:0", "[::]:7445"):
        host.check(agent.replace(f"{HOST}:{proxy.bus}", bad_endpoint), False)
    host.env["CUSTOM_NODE_KEY"] = token
    custom = agent.replace("node = {", "node = {token_env='CUSTOM_NODE_KEY',")
    host.check(custom, True)
    host.env["NOT-AN-ENV-KEY"] = token
    host.check(custom.replace("CUSTOM_NODE_KEY", "NOT-AN-ENV-KEY"), False)
    host.check(custom.replace("command={", "inherit_env={'CUSTOM_NODE_KEY'},command={"), False)
    proxy.check(controller.replace("['east-1'] = {}", "['east-1'] = {}, other={token_env='RIFT_NODE_EAST_1_TOKEN'}"), False)
    proxy.check(controller.replace("['east-1'] = {}", "['east-1'] = {token_env='MISSING_NODE_TOKEN'}"), False)
    proxy.check(controller, True)
    unsupported = agent.replace("command={", "permissions=true,command={")
    host.check(unsupported, False)
    invoke(host, "node", "--config", host.config, ok=False)
    host.check(agent, True)
    invoke(host, "--config", host.config, ok=False)
    invoke(proxy, "node", "--config", proxy.config, ok=False)
    with closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as conflict:
        conflict.bind((HOST, proxy.bus))
        refused = subprocess.run([proxy.binary, "check", "--strict", proxy.config], cwd=proxy.root,
                                 env=proxy.env, capture_output=True, timeout=15)
        assert refused.returncode != 0 and b"nodes.listen" in refused.stderr, refused
    print("ok provisioned agent and controller configurations, unit, certificate, roles and token checks", flush=True)

    set_credential(proxy, spare)
    proxy.env["ALTERNATE_KEY"] = host.env["ALTERNATE_KEY"] = secrets.token_hex(32)
    proxy.start(controller)
    assert not proxy.command("cluster")["enabled"] and not proxy.command("cluster")["peers"]
    assert machines(proxy)[host.name]["state"] == "offline"
    for wrong, credential in [(agent, secrets.token_hex(32)), (agent.replace("node = {", "node = {server_name='bad.invalid',"), token)]:
        host.env["RIFT_NODE_TOKEN"] = credential
        log = start_agent(host, wrong)
        until(log, lambda text: "cannot authenticate controller" in text)
        assert not connections(proxy, 0)[host.name]["can_control"]
        assert service(proxy)["status"] == "unreachable"
        assert not (game / "starts").exists()
        host.stop()
    host.env["RIFT_NODE_TOKEN"] = token
    start_agent(host, agent.replace(f"{HOST}:{port}", f"{HOST}:{port+1}"))
    online(proxy, "not_exported")
    proxy.command("start survival", ok=False)
    host.stop()
    start_agent(host, agent, watch=True)
    assert online(proxy)["can_control"]
    assert connections(proxy, 1)[host.name]["can_control"]
    with socket.create_server((HOST, host.game)), socket.create_server((HOST, host.admin)):
        with closing(login(proxy, "Adventurer")) as player:
            assert player.where() == "survival"
            demand(proxy, 1)
            online(proxy, "running")
            proxy.command("stop survival", ok=False)
            # Adding a host that sorts earlier cannot move an active route.
            host_row = "['east-1'] = {}"
            extended = controller.replace(host_row, host_row + ", alpha={}")
            proxy.config.write_text(extended)
            strict_reload(proxy)
            duplicate = agent.replace(str(game), str(game.parent / "spare")).replace("'snapshots'", "'spare-snapshots'")
            spare_source = duplicate.replace("east-1", "alpha").replace(f"{HOST}:{port}", f"{HOST}:{port+1}")
            (game.parent / "spare").mkdir()
            start_agent(spare, spare_source)
            connections(proxy, 2)
            proxy.config.write_text(extended.replace(host_row + ", ", ""))
            proxy.command("reload", ok=False)
            connections(proxy, 2)
            proxy.config.write_text(controller)
            strict_reload(proxy)
            assert list(connections(proxy, 1)) == [host.name]
            assert player.where() == "survival"
            assert "disconnected" not in host.log.read_text().split("game host east-1 started")[-1]
            spare.stop()
            # A second agent with the same credential cannot take over a
            # running host, even if it reports the same endpoint.
            spare.env["RIFT_NODE_TOKEN"] = token
            log = start_agent(spare, duplicate, identity=host.name)
            until(log, lambda text: "cannot authenticate controller" in text)
            assert player.where() == "survival"
            assert not (game.parent / "spare/starts").exists()
            spare.stop()
    demand(proxy, 0)
    cursor = api(proxy, "servers/survival/logs")["cursor"]
    line = "say " + "x" * 4092
    proxy.command("console survival " + line)
    page = until(lambda: api(proxy, f"servers/survival/logs?cursor={cursor}"),
                 lambda row: "received " + line in row["text"])
    assert not page["truncated"] and not page["has_more"] and page["cursor"] > cursor
    proxy.command("console survival " + line + "!", ok=False)
    exercise(proxy, "servers/survival", game)
    request(proxy, "servers/survival/marker", "PUT", b"stored")
    proxy.command("backup survival")
    result = until(lambda: proxy.command("backups survival")["servers"][0], lambda row: row["job"] == "idle", timeout=20)
    assert not result["last_error"] and result["snapshots"][0]["flushed"], result
    assert proxy.command("backups survival --from-here")["servers"][0]["snapshots"] == result["snapshots"]
    assert not list(host.root.rglob("raft.state"))
    proxy.config.write_text(controller.replace(host_row, "['east-1'] = {token_env='ALTERNATE_KEY'}"))
    strict_reload(proxy)
    online(proxy, "unreachable")
    host.config.write_text(agent.replace("node = {", "node = {token_env='ALTERNATE_KEY',"))
    online(proxy, "running")
    print("ok reload adds and removes an idle host, fences old credentials and leaves unrelated games online", flush=True)
    proxy.stop()
    old = (game / "starts").read_text()
    proxy.start(proxy.config.read_text())
    online(proxy, "running")
    assert (game / "starts").read_text() == old
    for action, expected in (("cordon", "cordoned"), ("uncordon", "active")):
        proxy.command(f"node {action} {host.name}")
        until(lambda: machines(proxy)[host.name], lambda row: row["schedule"] == expected)
    proxy.command("stop survival")
    operation(proxy, "survival", "stop")
    online(proxy, "blocked")
    host.stop()
    online(proxy, "unreachable")
    proxy.command("logs survival", ok=False)
    assert token not in proxy.log.read_text() and token not in host.log.read_text()
    print("ok agent-only wake, login, console, logs, files, backup mirror, restart and node scheduling", flush=True)


def pool_sources(nodes, first, *, elastic=False):
    proxy, *hosts = nodes
    roles = ",".join(f"{h.name}={{}}" for h in hosts)
    spans = ",".join(f"{{peer='{h.name}',address='{HOST}',port_range={{{first+j},{first+j}}}}}"
                     for j, h in enumerate(hosts))
    policy = "scaling={min_instances=0,max_instances=1,capacity_per_instance=5,cooldown_ms=300}" if elastic else "instances=0"
    common = f"hosts={{{spans}}},{policy},"
    sources = {proxy: f"""
return {{
  admin={{listen='{HOST}:{proxy.admin}'}}, listeners={{play='{HOST}:{proxy.game}'}},
  backends={{}}, routes={{play='arena'}}, shutdown_timeout_ms=1500,
  service_groups={{arena={{{common}}}}},
  nodes={{name='{proxy.name}',listen='{HOST}:{proxy.bus}',certificate='{proxy.name}.pem',
    private_key='{proxy.name}.key',hosts={{{roles}}},services={{wait_timeout_ms=4000}}}}
}}
"""}
    (proxy.root / "seed").mkdir()
    (proxy.root / "seed/marker").write_text("trusted game template")
    for h in hosts:
        set_credential(proxy, h)
        sources[h] = f"""
return {{
  backends={{}}, managed_state='{h.name}.json', shutdown_timeout_ms=1500,
  templates={{game={{directory='seed'}}}},
  service_groups={{arena={{{common} directory='{h.name}/{{name}}',template='game',{command()}}}}},
  node={{name='{h.name}',controllers={{{proxy.name}='{HOST}:{proxy.bus}'}},ca='ca.pem',
    services={{groups={{arena={{controllers={{'{proxy.name}'}}}}}},labels={{'games'}},capacity={{max_instances=1}}}}}}
}}
"""
    return sources


def pool(nodes, elastic):
    proxy, east, west = nodes
    sources = pool_sources(nodes, free_range(2), elastic=elastic)
    for node in nodes:
        node.check(sources[node], True)
    east.check(sources[east].replace("controllers={'proxy'}", "controllers={'west'}"), False)
    for node in (east, west):
        start_agent(node, sources[node])
    proxy.start(sources[proxy])
    assert all(row["max_instances"] == 1 for row in connections(proxy, 2).values())
    if not elastic:
        until(lambda: slots(proxy), lambda rows: len(rows) == 2 and all(r["status"] == "inactive" for r in rows.values()))
        proxy.command("create arena west")
        operation(proxy, "arena-2", "create")
        proxy.command("create arena")
        operation(proxy, "arena", "create")
        wait_count(proxy, 2)
        proxy.command("start arena-2")
        online(proxy, "running", "arena-2")
        assert request(proxy, "servers/arena-2/marker") == b"trusted game template"
        assert (west.root / "west/arena-2/starts").exists() and not (east.root / "east/arena/starts").exists()
        print("ok two game hosts share a group with targeted creation and trusted local templates", flush=True)
        return
    ready = until(lambda: slots(proxy), lambda rows: sum(v["status"] == "available" for v in rows.values()) == 1)
    owner = next(row["owner"] for row in ready.values() if row["status"] == "available")
    with closing(login(proxy, "First", "arena")):
        wait_count(proxy, 1)
        time.sleep(1.5)
        assert sum(row["active"] for row in slots(proxy).values()) == 1
        assert not any(row["status"] == "available" for row in slots(proxy).values())
    stopped = east if owner == east.name else west
    stopped.stop()
    connections(proxy, 1)
    replacement = until(lambda: slots(proxy), lambda rows: any(
        v["owner"] != owner and v["status"] == "available" for v in rows.values()), timeout=13)
    assert not any(v["owner"] == owner and v["active"] for v in replacement.values())
    print("ok a shared capacity permit moves to the remaining host after a disconnect", flush=True)


def multiple(nodes):
    alpha, beta, host = nodes
    port = free_range(1)
    token = set_credential(alpha, host)
    beta.env["RIFT_NODE_EAST_TOKEN"] = token
    game = host.root / "survival"
    game.mkdir()
    connections_ = f"alpha='{HOST}:{alpha.bus}',beta='{HOST}:{beta.bus}'"
    agent = f"""
return {{
  backends={{survival='{HOST}:{port}'}},
  managed_servers={{survival={{directory='survival',{command()}}}}},
  node={{name='east',controllers={{{connections_}}},ca='ca.pem',
    services={{exports={{'survival'}},groups={{survival={{controllers={{'alpha'}}}}}}}}}}
}}
"""
    start_agent(host, agent)
    for proxy in (alpha, beta):
        peer = membership(proxy, (alpha, beta), "owners={survival='east'}")
        # Use the last agent route on one controller and the first on the
        # other. Neither roster consumes IDs in the proxy cluster.
        entries = ["east={}"]
        if proxy is alpha:
            for i in range(CLUSTER_MEMBERS - 2):
                name = f"a{i:03}"
                proxy.env[f"RIFT_NODE_{name.upper()}_TOKEN"] = secrets.token_hex(16)
                entries.append(name + "={}")
        source = f"""
return {{
  listeners={{play='{HOST}:{proxy.game}'}},admin={{listen='{HOST}:{proxy.admin}'}},
  backends={{survival='{HOST}:{port}'}},routes={{play='survival'}},
  nodes={{listen='{HOST}:{proxy.bus}',certificate='{proxy.name}.pem',private_key='{proxy.name}.key',hosts={{{','.join(entries)}}}}},
  {peer}
}}
"""
        proxy.check(source.replace(f"{HOST}:{proxy.bus}", f"{HOST}:{proxy.peer}"), False)
        if proxy is alpha:
            proxy.env["RIFT_NODE_EXTRA_TOKEN"] = secrets.token_hex(16)
            proxy.check(source.replace("east={}", "east={},extra={}"), False)
        proxy.start(source)
    for proxy in (alpha, beta):
        online(proxy)
        cluster = until(lambda: proxy.command("cluster"), lambda row: row["peers"][0]["connected"])
        assert [p["name"] for p in cluster["peers"]] == ["beta" if proxy is alpha else "alpha"]
    assert len(machines(alpha)) == CLUSTER_MEMBERS - 1
    assert list(machines(beta)) == ["east"]
    with closing(login(alpha, "PlayerOne")), closing(login(beta, "PlayerTwo")):
        until(lambda: service(alpha), lambda row: row["owner_players"] == 2)
        beta.command("console survival say not-authorized", ok=False)
        alpha.command("console survival say visible")
        until(lambda: alpha.command("logs survival"), lambda text: "received say visible" in text)
        beta.command("logs survival", ok=False)
        assert len((game / "starts").read_text().splitlines()) == 1
    print("ok two clustered controllers share demand and retain separate operator grants", flush=True)


def run_case(binary, names, function, *args):
    with network(binary, names) as nodes:
        try:
            function(nodes, *args)
        except BaseException:
            for node in nodes:
                if node.log.exists():
                    print(node.log.name, node.log.read_text()[-4000:], file=sys.stderr)
            raise


def main():
    binary = binary_argument()
    run_case(binary, ("proxy", "east-1", "alpha"), named)
    for elastic in (False, True):
        run_case(binary, ("proxy", "east", "west"), pool, elastic)
    run_case(binary, ("alpha", "beta", "east"), multiple)


if __name__ == "__main__":
    main()
