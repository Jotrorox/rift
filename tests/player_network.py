#!/usr/bin/env python3
"""Exercise ordinary operator, Lua and component operations on another peer's player."""

import asyncio
from contextlib import ExitStack, closing
from http.server import ThreadingHTTPServer
import http.client
import io
import json
import os
import secrets
import shutil
import struct
import threading
from types import SimpleNamespace

from bus_gyr import (HOST, addresses, binary_argument, network, publish, read_frame,
                     service, subscribe, unpack_message)
from cluster_gyr import eventually, ready, source
from component_profile import Session, joined
from minecraft import concurrent_action, read_varint, string, varint
from presentation_gyr import Lobby, Viewer, component, nbt, plain, read_string
from proxy import Backend, Player, SECRET, offline


# Both runtimes on alpha can operate on bravo's player. Bravo has no UI
# callbacks. Any reply therefore has to return through the original owner.
ACTION = r'''
local players = rift.players
rift.command("probe", {console=true, run=function(ctx)
    local p=assert(players.get("hIdDeN"))
    if ctx.args=="visibility" then
        local watcher=assert(players.get("Watcher"))
        assert(players.visible(nil,watcher.name))
        assert(not players.visible(nil,p.connection_id))
        assert(rift.permissions.has(watcher.uuid,"staff.see","lobby"))
        assert(rift.permissions.has(watcher.name,"staff.see","lobby"))
        assert(players.visible(watcher.connection_id,p.name))
        return "verified"
    end
    if ctx.args=="broadcast" then
        assert(players.broadcast({message="welcome",args={who={text="Steve",color="gold"}}},"lobby")==2)
        return "published"
    end
    assert(p.name=="Hidden" and p.server=="lobby" and p.locale=="de_de" and p.protocol==771)
    assert(assert(players.get(p.uuid),p.uuid).name=="Hidden")
    assert(assert(players.get(p.connection_id),tostring(p.connection_id)).uuid==p.uuid)
    assert(players.names("hi")[1]=="Hidden" and players.count("lobby")==1)
    assert(players.list()[1].name=="Hidden" and players.visible(p.name,p.name))
    assert(p.peer=="bravo" and p.visible_to=="staff.see" and #p.properties==0)
    if ctx.args=="catalog" then
        local title={message="welcome",args={who={text="Steve",color="gold"}}}
        assert(players.message(p.name,title))
        assert(players.tab_list(p.uuid,title,"Footer"))
        local list={}
        for i=1,27 do list[i]={slot=i-1,item="paper",name=title,id="launch",close=true,
            payload={marker="payload",data=string.rep("secret",500)}} end
        assert(players.menu(p.uuid,{id="selector",title=title,rows=3,slots=list,state={secret="private"}}))
    elseif ctx.args=="menu" then
        assert(players.menu(p.uuid, {
            id="selector", type="hopper", title="Pick", state={secret="private"},
            layout={"  *  "}, keys={["*"]={
                id="play", item="stone", name="Run", close=true, payload={marker="payload"}
            }}
        }))
    elseif ctx.args=="patch" then
        assert(players.update_menu(p.name,"selector",{
            keys={["*"]={id="next",item="paper",name="Next",close=true,payload={marker="payload"}}}
        }))
    elseif ctx.args=="close" then
        assert(players.close_menu(p.connection_id))
    elseif ctx.args=="named" then
        players.close_menu(p.connection_id,"selector")
    elseif ctx.args=="dialog" then
        assert(players.dialog(p.name,{
            type="notice", title="Notice",
            inputs={{type="text",key="name",label="Name"}},
            action={label="Submit",action={type="dynamic/custom",id="submit",additions={token="private"}}}
        }))
    elseif ctx.args=="tab" then
        assert(players.tab_list(p.uuid,"Header","Footer"))
    elseif ctx.args=="message" then
        assert(players.message(p.connection_id,"hello from "..rift.cluster.peer()))
        assert(players.broadcast("broadcast","lobby")==1 and players.broadcast("wrong","games")==0)
    end
    return "queued"
end})
rift.on("menu",function(p)
    assert(p.menu=="selector" and p.state.secret=="private")
    if p.kind=="click" then
        assert(p.slot==2 and p.click=="left" and p.payload.marker=="payload")
        assert(players.message(p.name,"selected "..p.action))
    elseif p.kind=="close" then
        assert(players.message(p.name,"closed "..p.reason))
    end
end)
rift.on("dialog",function(p)
    assert(p.action=="submit" and p.values.secret==nil)
    assert(players.message(p.uuid,p.values.name..":"..p.payload.token))
end)
'''

LUA = r'''
rift.command("details", {console=true, run=function()
    local p=assert(rift.players.get("Hidden"))
    assert(p.peer=="bravo" and p.host=="localhost" and p.listener=="public" and p.ip=="127.0.0.1")
    assert(p.since>0 and p.language=="de_de" and not p.authenticated)
    assert(not rift.players.visible(nil,p.name) and #rift.players.list(nil,1)==0)
    return "valid"
end})
rift.command("moveplayer", {console=true, run=function(ctx)
    assert(rift.players.get(tonumber(ctx.args))==nil)
    assert(rift.players.transfer("Walker","lobby"))
    return "moving"
end})
'''

LOCAL_CLOSE = r'''
rift.command("dismiss", {console=true, run=function()
    assert(not rift.players.close_menu("Hidden","selector"))
    assert(rift.players.close_menu("Hidden"))
    return "dismissed"
end})
'''


def request(node, path, body=None, *, status=200, scoped=False):
    conn = http.client.HTTPConnection(HOST, node.web, timeout=5) if scoped else node.admin_client()
    with closing(conn):
        token = node.env["RIFT_SCOPE" if scoped else "RIFT_ADMIN_TOKEN"]
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json", "Connection": "close"}
        conn.request("GET" if body is None else "POST", "/api/" + path,
                     None if body is None else json.dumps(body).encode(), headers)
        response = conn.getresponse()
        data = response.read()
        assert response.status == status, (path, response.status, data, node.log.read_text())
        return json.loads(data)


def menu(viewer, title=True):
    if title:
        data = io.BytesIO(viewer.expect(viewer.open_id))
        window = read_varint(data)
        assert 101 <= window <= 127 and read_varint(data) == 16
        assert plain(component(data, viewer.protocol)) == "Pick"
    for slot in (range(5) if title else [2]):
        body = io.BytesIO(viewer.expect(viewer.slot_id))
        current = read_varint(body)
        state = read_varint(body)
        assert body.read(2) == struct.pack(">h", slot)
        item = body.read()
        assert b"private" not in item and b"payload" not in item
        if slot == 2:
            assert (b"Run" if title else b"Next") in item
    if title:
        assert viewer.expect(89) == b"\0"
    return current, state


def dialog(viewer):
    raw = viewer.expect(133)
    assert b"private" not in raw and raw[0] == 0
    data = nbt(io.BytesIO(raw[1:]))
    assert plain(data["title"]) == "Notice"
    action = string(data["action"]["action"]["id"])
    values = b"\12\10\0\4name\0\4John\1\0\6secret\1\0"
    packet = action + varint(len(values)) + values
    viewer.send(65, packet)
    assert plain(viewer.message()) == "John:private"
    viewer.send(65, packet)
    viewer.barrier()


def actions(node, viewer, command):
    def run(action):
        assert node.command(f"plugins run {command} {action}") == "queued"

    run("message")
    assert plain(viewer.message()) == "hello from alpha"
    assert plain(viewer.message()) == "broadcast"
    run("tab")
    viewer.header("Header" if command=="probe" else "Plugin", "Footer")
    run("menu")
    window, version = menu(viewer)
    run("patch")
    updated, state = menu(viewer, False)
    assert window == updated and state != version
    viewer.click(window, state)
    assert viewer.expect(17) == varint(window)
    assert plain(viewer.message()) == "selected next"
    assert plain(viewer.message()) == "closed button"
    run("dialog")
    dialog(viewer)


def translated_menu(node, viewer):
    # Only the issuing peer has the plugin or its translations. This menu
    # also exceeds both the compact worker and the short peer frame.
    assert node.command("plugins run componentprobe catalog") == "queued"
    message = viewer.message()
    assert plain(message) == "Hallo Steve" and "gold" in str(message)
    viewer.header("Hallo Steve", "Footer")
    data = io.BytesIO(viewer.expect(viewer.open_id))
    window = read_varint(data)
    assert read_varint(data) == 2 and plain(component(data, viewer.protocol)) == "Hallo Steve"
    for _ in range(27):
        body = io.BytesIO(viewer.expect(viewer.slot_id))
        assert read_varint(body) == window
        version = read_varint(body)
        raw = body.read()
        assert b"Hallo" in raw and b"gold" in raw and b"secret" not in raw
    assert viewer.expect(89) == b"\0"
    viewer.click(window, version)
    assert viewer.expect(17) == varint(window)
    assert plain(viewer.message()) == "selected launch"
    assert plain(viewer.message()) == "closed button"


def close_foreign_menu(alpha, bravo, viewer, opener, closer=None):
    assert alpha.command(f"plugins run {opener} menu") == "queued"
    window, _ = menu(viewer)
    if closer:
        # A named close from a different owner must leave this menu intact.
        assert alpha.command(f"plugins run {closer} named") == "queued"
        assert alpha.command(f"plugins run {opener} patch") == "queued"
        assert menu(viewer, False)[0] == window
        assert alpha.command(f"plugins run {closer} close") == "queued"
    else:
        assert bravo.command("plugins run dismiss") == "dismissed"
    assert viewer.expect(17) == varint(window)
    assert plain(viewer.message()) == "closed plugin"


def settings(node, nodes, lobby, games, with_plugin):
    cfg = source(node, nodes, lobby, True).replace(
        "backends = {", f'backends = {{ games="{HOST}:{games.port}", vip="{HOST}:{games.port}",')
    node.env["RIFT_LOBBY"] = secrets.token_hex(24)
    cfg = cfg.replace("principals = {", 'principals = {{name="server.lobby",preset="backend",token_env="RIFT_LOBBY"},')
    extra = '''
  translation={detect=false}, fallback=false,
  permissions={
    report_contexts={"region"},
    access={vip={permission="vip.access"}},
    users={
      ["%s"]={meta={["rift.visible-to"]="staff.see"}},
      ["%s"]={permissions={["vip.access"]={value=true,contexts={region="spawn"}}}},
      ["%s"]={permissions={["staff.see"]=true}},
    },
  },
''' % (offline("Hidden"), offline("Walker"), offline("Watcher"))
    if node is nodes[0]:
        cfg = cfg.replace("backends = {", f'backends = {{ unshared="{HOST}:{games.port}",')
        cfg = cfg.replace("control=true, players=true",
                          'control=true, players=true, subscribe={"_INBOX.player.*"}')
        node.web, = addresses(1)
        node.env["RIFT_SCOPE"] = secrets.token_hex(24)
        extra += f'''
  web={{listen="{HOST}:{node.web}",operators={{isolated={{token_env="RIFT_SCOPE",
        groups={{}},permissions={{"read","console","transfer"}}}}}}}},
'''
        if with_plugin:
            plugin = node.root / "plugins" / "remote"
            plugin.mkdir(parents=True)
            (plugin / "messages.toml").write_text('''[messages]
welcome = {text="Hello <who>", args=["who"]}
[languages.de]
welcome = "Hallo <who>"
''')
            (plugin / "init.lua").write_text(ACTION.replace('"probe"', '"componentprobe"').replace("Header", "Plugin"))
            extra += '  components={remote={path="plugins/remote/init.lua",trusted=true}},\n'
        cfg = ACTION + LUA + cfg
    else:
        cfg = LOCAL_CLOSE + cfg
    cfg = cfg.replace('public = "lobby"', 'public = {["*"]="lobby",["games.test"]="games"}')
    return cfg.replace("return {", "return {" + extra, 1)


async def test(binary):
    plugin = (binary.with_name("rift-luajit" + binary.suffix).is_file()
              or os.getenv("RIFT_LUAJIT") or shutil.which("luajit"))
    with ExitStack() as stack:
        lobby = Lobby("lobby", 32)
        games = Backend("games", 32)
        stack.callback(lobby.close)
        stack.callback(games.close)
        nodes = stack.enter_context(network(binary, ["alpha", "bravo"]))
        alpha, bravo = nodes
        for node in reversed(nodes):
            node.start(settings(node, nodes, lobby, games, plugin))
        for node in nodes:
            await ready(node)
        with Viewer(bravo.game, 771, "Hidden") as viewer:
            page = await eventually(lambda: request(alpha, "players"),
                                    lambda p: len(p["players"]) == 1 and p["players"][0]["locale"] == "de_de")
            player, = page["players"]
            assert player["peer"] == "bravo" and player["visible_to"] == "staff.see", page
            assert player["uuid"] == str(offline("Hidden")) and player["language"] == "de_de"
            assert alpha.command("players") == page
            assert alpha.command("players 1 1") == {"players": []}
            assert request(alpha, "players?offset=1&limit=1") == {"players": []}
            request(alpha, "players?limit=0", status=400)
            assert request(alpha, "players", scoped=True)["players"] == []
            assert request(alpha, "status", scoped=True)["players"] == []
            assert request(alpha, "status")["players"] == [player]
            for action, body in (("message", {"text": "no"}), ("kick", {"reason": "no"}),
                                 ("transfer", {"server": "games"})):
                request(alpha, "players/Hidden/" + action, body, scoped=True, status=403)
            # The request peer knows this destination, but the session
            # owner does not. Both operator paths must return its rejection.
            request(alpha, "players/Hidden/transfer", {"server": "unshared"}, status=409)
            denied = alpha.command("transfer Hidden unshared", ok=False)
            assert "owning peer declined" in denied["error"], denied
            async with alpha.client("RIFT_TEST_SERVICE") as client:
                for subject, body in (
                    ("rift.network.connect", {"player": "Hidden", "server": "unshared"}),
                    ("rift.players.transfer", {"target": "Hidden", "server": "unshared"}),
                    ("rift.control.transfer", {"connection_id": player["connection_id"], "backend": "unshared"}),
                ):
                    assert await service(client, subject, body) is False
                assert await service(client, "rift.players.message",
                                     {"target": "Hidden", "text": "acknowledged"}) is True
                assert plain(viewer.message()) == "acknowledged"
                inbox = "_INBOX.player.request"
                response, hold = await subscribe(client, inbox)
                await publish(client, "rift.players.transfer",
                              b'{"target":"Hidden","server":"unshared"}', inbox)
                destination, _, body = unpack_message(await read_frame(response))
                assert destination == inbox.encode() and json.loads(body) == {"ok": True, "data": False}
                hold.write_eof()
            request(alpha, "players/Unknown/message", {"text": "no"}, status=404)
            request(alpha, "players/Hidden/message", {"text": 12}, status=400)
            assert request(alpha, f"players/{player['uuid']}/message",
                           {"text": {"text": "rich", "color": "aqua"}}) == {"online": True}
            assert plain(viewer.message()) == "rich"
            assert request(alpha, f"players/{player['connection_id']}/message",
                           {"text": "json:literal"}) == {"online": True}
            assert plain(viewer.message()) == "json:literal"
            assert alpha.command(f"message #{player['connection_id']} via CLI") == "Player action queued."
            assert plain(viewer.message()) == "via CLI"
            assert alpha.command("plugins run details") == "valid"
            actions(alpha, viewer, "probe")
            close_foreign_menu(alpha, bravo, viewer, "probe")
            if plugin:
                actions(alpha, viewer, "componentprobe")
                translated_menu(alpha, viewer)
                close_foreign_menu(alpha, bravo, viewer, "probe", "componentprobe")
                close_foreign_menu(alpha, bravo, viewer, "componentprobe", "probe")
            with Viewer(bravo.game, 771, "Watcher", language="en_us") as watcher:
                await eventually(lambda: alpha.command("players"), lambda p: len(p["players"]) == 2)
                assert bravo.command("perms check Watcher staff.see").endswith(" = true")
                assert alpha.command("perms check Watcher staff.see").endswith(" = true")
                assert alpha.command("plugins run probe visibility") == "verified"
                if plugin:
                    assert alpha.command("plugins run componentprobe visibility") == "verified"
                    await eventually(lambda: request(alpha, "players")["players"],
                                     lambda players: any(p["language"] == "en_us" for p in players))
                    assert alpha.command("plugins run componentprobe broadcast") == "published"
                    assert plain(viewer.message()) == "Hallo Steve"
                    assert plain(watcher.message()) == "Hello Steve"
            await eventually(lambda: alpha.command("players"), lambda p: len(p["players"]) == 1)
            assert alpha.command("plugins run probe menu") == "queued"
            window, state = menu(viewer)
            alpha.command("reload")
            assert viewer.expect(17) == varint(window)
            viewer.click(window, state)
            viewer.barrier()
            assert request(alpha, "players/Hidden/kick", {"reason": {"text": "bye"}}) == {"online": True}
            assert b"bye" in viewer.receive()[1]
        await eventually(lambda: alpha.command("players"), lambda p: not p["players"])
        request(alpha, f"players/{player['connection_id']}/message", {"text": "stale"}, status=404)
        assert not lobby.forwarded
        with closing(Player(bravo.game, "Walker", 771, "games.test")) as walker:
            assert walker.where() == "games"
            await eventually(lambda: alpha.command("players"), lambda p: len(p["players"]) == 1)
            request(alpha, f"players/{player['connection_id']}/message", {"text": "stale"}, status=404)
            assert alpha.command(f"plugins run moveplayer {player['connection_id']}") == "moving"
            walker.moved()
            assert walker.client.receive()[0] == walker.ids["join"]
            walker.echo(b"routed")
            await eventually(lambda: alpha.command("players"),
                             lambda p: p["players"][0]["server"] == "lobby")
            # Only bravo knows the backend's live region. A remote operator
            # must get the same access decision as an operator on bravo.
            request(alpha, "players/Walker/transfer", {"server": "vip"}, status=409)
            async with bravo.client("RIFT_LOBBY") as client:
                context = {"uuid": offline("Walker").hex, "contexts": {"region": "spawn"}}
                assert await service(client, "rift.perms.context", context)
            with concurrent_action(request, alpha, "players/Walker/transfer", {"server": "vip"}) as response:
                walker.moved()
            assert response.result() == {"online": True, "transferred": True}
            assert walker.where() == "games"
            await eventually(lambda: alpha.command("players"),
                             lambda p: p["players"][0]["server"] == "vip")
            with concurrent_action(alpha.command, "transfer Walker lobby") as response:
                walker.moved()
            assert response.result() == "Player transferred."
            assert walker.client.receive()[0] == walker.ids["join"]
            walker.echo(b"routed again")
    print("ok: remote roster, visibility, scoped HTTP and CLI, menu patches, clicks, dialogs and reloads")


PROFILE = r'''
rift.command("profile", {console=true,run=function(ctx)
    local p=assert(rift.players.get(ctx.args))
    assert(p.peer=="bravo" and p.authenticated)
    if ctx.args=="Signed" then
        local v=p.properties
        assert(#v==3 and v[1].name=="textures" and #v[1].value==4097)
        assert(v[1].signature=="fixture-signature" and v[2].value=="café")
        assert(v[2].signature==nil and v[3].signature=="")
    else
        assert(#p.properties==0)
    end
    return "verified"
end})
rift.command("skull", {console=true,run=function(ctx)
    if ctx.args=="close" then
        assert(rift.players.close_menu("Bare","skin"))
    else
        assert(rift.players.menu("Bare",{id="skin",type="hopper",title="Skin",
            slots={{slot=2,item="player_head",head={player="Signed"}}}}))
    end
    return "ok"
end})
'''


async def skins(binary):
    with ExitStack() as stack:
        lobby = Backend("lobby", 32, forwarding=True)
        stack.callback(lobby.close)
        sessions = stack.enter_context(ThreadingHTTPServer((HOST, 0), Session))
        worker = threading.Thread(target=sessions.serve_forever, daemon=True)
        worker.start()
        stack.callback(worker.join)
        stack.callback(sessions.shutdown)
        nodes = stack.enter_context(network(binary, ["alpha", "bravo"]))
        alpha, bravo = nodes
        for node in nodes:
            node.env.update(RIFT_TEST_SESSION_URL=f"http://{HOST}:{sessions.server_port}/session/minecraft/hasJoined",
                            RIFT_FORWARDING_SECRET=SECRET.decode())
            cfg = source(node, nodes, lobby, True).rsplit("}", 1)[0] + """
              forwarding={mode="velocity"}, authentication={online_mode=true},
              translation={detect=false},
            }"""
            if node is bravo:
                cfg = cfg.replace("return {", """return {
                  permissions={groups={vip={weight=180}},
                    users={["11111111-1111-1111-1111-111111111111"]={prefix="VIP ",inherits={"vip"}}}},
                """, 1)
            if node is alpha:
                # The fixture backend serves two logical routes. Only the
                # observer's peer inserts network entries into the tab list.
                cfg = cfg.replace("backends = {", f'backends = {{ arena="{HOST}:{lobby.port}",')
                cfg = cfg.replace('public = "lobby"', 'public = "arena"')
                cfg = PROFILE + cfg.replace("return {", 'return { tab_list={players="network"},', 1)
            node.start(cfg)
        for node in nodes:
            await ready(node)
        proxy = SimpleNamespace(front=bravo.game, log=bravo.log, request=lambda path: request(bravo, path))
        local = SimpleNamespace(front=alpha.game, log=alpha.log, request=lambda path: request(alpha, path))
        with joined(local, "Bare") as viewer:
            for name, account in (("Signed", 0x11), ("Reused", 0x33)):
                with joined(proxy, name):
                    packet, body = viewer.client.receive()
                    assert packet == 68, (packet, body[:100])
                    data = io.BytesIO(body)
                    assert data.read(2) == (b"\x69\x01" if name == "Signed" else b"\x29\x01")
                    assert data.read(16) == bytes([account])*16 and read_string(data) == name
                    assert read_varint(data) == (3 if name == "Signed" else 0)
                    if name == "Signed":
                        assert read_string(data) == "textures" and read_string(data) == "x"*4097
                        assert data.read(1) == b"\1" and read_string(data) == "fixture-signature"
                        assert read_string(data) == "custom" and read_string(data) == "café"
                        assert data.read(1) == b"\0" and read_string(data) == "empty"
                        assert read_string(data) == "" and data.read(1) == b"\1" and read_string(data) == ""
                    if name == "Signed":
                        assert data.read(2) == b"\1\1"
                        assert plain(nbt(data)) == "VIP Signed"
                        assert read_varint(data) == 180 and not data.read()
                    else:
                        assert data.read() == b"\1\0"
                    assert alpha.command("plugins run profile " + name) == "verified"
                    if name == "Signed":
                        assert alpha.command("plugins run skull") == "ok"
                        assert viewer.client.receive()[0] == 57
                        for slot in range(5):
                            kind, item = viewer.client.receive()
                            assert kind == 20
                            if slot == 2:
                                assert b"fixture-signature" in item and b"x"*4097 in item
                        assert viewer.client.receive() == (94, b"\0")
                        assert alpha.command("plugins run skull close") == "ok"
                        assert viewer.client.receive()[0] == 17
                assert viewer.client.receive() == (67, b"\1" + bytes([account])*16)
    print("ok: remote authenticated profile properties and tab skins survive slot reuse")


async def exercise(binary):
    await test(binary)
    await skins(binary)


if __name__ == "__main__":
    asyncio.run(exercise(binary_argument()))
