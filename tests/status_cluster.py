"""Anonymous status must exclude invisible local and remote players everywhere."""
import asyncio
from contextlib import closing, ExitStack
import http.client
import json

from bus_gyr import HOST, addresses, binary_argument, network
from cluster_gyr import eventually, ready, source
from minecraft import status as server_list
from proxy import Backend, Player, offline


def get(port, path="/status"):
    with closing(http.client.HTTPConnection(HOST, port, timeout=4)) as client:
        client.request("GET", path)
        response = client.getresponse()
        data = response.read()
        assert response.status == 200
        return json.loads(data) if path == "/status" else data.decode()


def witness_controls(nodes, backend):
    from cluster_membership import config as membership

    witness = nodes[-1]
    port, = addresses(1)
    web = f'web={{listen="{HOST}:{port}",token_env="RIFT_TEST_VIEW"}},'
    config = membership(witness, nodes, backend, witnesses=[witness])
    # Exercise the local store path without starting a cluster permission
    # transaction. The witness should reject writes before either path.
    config = config.replace("permissions = true", "permissions = false")
    witness.start(config.replace("return {", "return {" + web, 1))
    before = witness.command("perms")["revision"]
    denied = witness.command("perms group staged create", ok=False)
    assert "witness" in denied["error"]
    assert witness.command("perms")["revision"] == before
    headers = {"Authorization": "Bearer " + witness.env["RIFT_TEST_VIEW"]}
    for path, body in (("perms", None), ("perms/revision", None), ("command", "perms listgroups")):
        with closing(http.client.HTTPConnection(HOST, port, timeout=4)) as client:
            client.request("POST" if body else "GET", "/api/" + path, headers=headers, body=body)
            response = client.getresponse()
            assert response.status == 409 and "witness" in json.loads(response.read())["error"]


async def check(nodes, backend, backstage):
    ports = addresses(len(nodes))
    for node, port in zip(nodes, ports):
        config = source(node, nodes, backend, True)
        config = config.replace("backends = {", f'backends = {{ backstage = "{HOST}:{backstage.port}",')
        config = config.replace('public = "lobby"', 'public = {["*"]="lobby", ["private.test"]="backstage"}')
        options = f'''server_list={{motd="Test network"}},
          status={{listen="{HOST}:{port}",exposure="public",backends={{lobby="Lobby",backstage=false}}}},'''
        if node is nodes[0]:
            options += f'''permissions={{users={{["{offline("HiddenUser")}"]={{meta={{["rift.visible-to"]="staff.hidden"}}}}}}}},'''
        node.start(config.replace("return {", "return {" + options, 1))
    await asyncio.gather(*(ready(node) for node in nodes))

    async def verify(visible, connections, backstage_players=0):
        for node, port in zip(nodes, ports):
            await eventually(lambda: node.command("cluster"),
                             lambda s: s["players"] == connections)
            data = await eventually(lambda: get(port), lambda s: s["players_online"] == visible)
            assert data["players"] == visible and len(data["backends"]) == 1, data
            assert data["backends"][0]["players"] == visible - backstage_players, data
            assert data["backends"][0]["display"] == "Lobby"
            assert all(value not in json.dumps(data) for value in ("HiddenUser", "127.0.0.1", "backstage"))
            assert f"Rift: {visible} online" in get(port, "/badge.svg")
            await eventually(lambda: server_list(node.game, 767), lambda s: s["players"]["online"] == visible)
            assert node.command("status")["players_online"] == connections

    with ExitStack() as stack:
        def join(node, name):
            player = stack.enter_context(closing(Player(node.game, name, 767)))
            assert player.where() == "lobby"
            return player

        hidden = join(nodes[0], "HiddenUser")
        await verify(0, 1)
        join(nodes[0], "VisibleAlpha")
        join(nodes[1], "VisibleBravo")
        await verify(2, 3)
        hidden.close()
        await verify(2, 2)
        # A hidden backend still contributes its visible players to the network.
        guest = stack.enter_context(closing(Player(nodes[2].game, "Guest", 767, "private.test")))
        assert guest.where() == "backstage"
        await verify(3, 3, backstage_players=1)
    await verify(0, 0)


def main():
    binary = binary_argument()
    with (
        closing(Backend("lobby")) as backend,
        closing(Backend("backstage")) as backstage,
        network(binary, ["alpha", "bravo", "charlie"]) as nodes,
    ):
        asyncio.run(asyncio.wait_for(check(nodes, backend, backstage), 60))
    with closing(Backend("lobby")) as backend, network(binary, ["alpha", "bravo", "witness"]) as nodes:
        witness_controls(nodes, backend)
    print("Visibility-filtered status JSON, badge, server-list and backend counts passed on three real peers.")


if __name__ == "__main__":
    main()
