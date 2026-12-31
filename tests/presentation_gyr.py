#!/usr/bin/env python3
"""Check server-list pings, formatted text, tab lists and screens over TCP.

No server jars, Minecraft account or third-party Python packages are needed.
"""

import argparse
import base64
import contextlib
import io
import json
from pathlib import Path
import socket
import struct
import tempfile
import time
import uuid
import zlib

from minecraft import (Client, PROTOCOLS, client_settings, connection_options, login_start,
                       read_varint, status, string, varint)
from network_gyr import world
from network_wire import NetworkClient
from proxy import Backend, offline, proxy


# First protocol using a given open screen / slot / click / tab-list ID.
WINDOWS = {
    335: (19, 22, 8, 73), 338: (19, 22, 7, 74), 393: (20, 23, 8, 78),
    477: (46, 22, 9, 83), 573: (47, 23, 9, 84), 735: (46, 22, 9, 83),
    751: (45, 21, 9, 83), 755: (46, 22, 8, 94), 757: (46, 22, 8, 95),
    759: (43, 19, 10, 96), 760: (45, 19, 11, 99), 761: (44, 18, 10, 97),
    762: (48, 20, 11, 101), 764: (49, 21, 13, 104), 765: (49, 21, 13, 106),
    766: (51, 21, 14, 109), 768: (53, 21, 16, 116), 770: (52, 20, 16, 115),
    771: (52, 20, 17, 115), 773: (57, 20, 17, 120), 775: (59, 20, 18, 122),
    777: (60, 20, 18, 125), 778: (61, 21, 18, 126),
}


def packet_ids(version):
    if version < 335:
        return -1, -1, -1, (72 if 107 <= version <= 109 else 71)
    return WINDOWS[max(k for k in WINDOWS if k <= version)]


def read_string(stream):
    return stream.read(read_varint(stream)).decode()


def mutf(stream):
    n, = struct.unpack(">H", stream.read(2))
    raw = stream.read(n).replace(b"\xc0\x80", b"\0")
    text = raw.decode("utf-8", "surrogatepass")
    return text.encode("utf-16", "surrogatepass").decode("utf-16")


def nbt(stream, kind=None):
    if kind is None:
        kind = stream.read(1)[0]
    if kind == 10:
        fields = {}
        while tag := stream.read(1)[0]:
            key = mutf(stream)
            fields[key] = nbt(stream, tag)
        return fields
    if kind == 9:
        item, count = struct.unpack(">BI", stream.read(5))
        return [nbt(stream, item) for _ in range(count)]
    if kind == 8:
        return mutf(stream)
    fmt = ">" + {1: "b", 2: "h", 3: "i", 4: "q", 5: "f", 6: "d"}[kind]
    return struct.unpack(fmt, stream.read(struct.calcsize(fmt)))[0]


def component(stream, version):
    return nbt(stream) if version >= 765 else json.loads(read_string(stream))


def plain(value):
    if isinstance(value, str):
        return value
    return value.get("text", "") + "".join(map(plain, value.get("extra", [])))


def icon():
    def chunk(tag, data):
        crc = zlib.crc32(tag + data)
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    data = b"\x89PNG\r\n\x1a\n"
    data += chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0))
    data += chunk(b"IDAT", zlib.compress(bytes(64 * 193)))
    data += chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(data).decode()


class Lobby(Backend):
    """Report packets that should have terminated at the proxy."""

    def session(self, sock):
        peer = Client.__new__(Client)
        peer.socket, peer.reader, peer.threshold = sock, sock.makefile("rb"), None
        peer.compressed_packets = peer.sent_compressed_packets = 0
        peer.deadline = time.monotonic() + 45
        with peer.reader:
            handshake = io.BytesIO(peer.receive()[1])
            v = read_varint(handshake)
            read_string(handshake)
            handshake.read(2)
            assert read_varint(handshake) == 2, "server list query reached the backend"
            name = read_string(io.BytesIO(peer.receive()[1]))
            self.players.append(name)
            if self.threshold >= 0:
                peer.send(3, varint(self.threshold))
                peer.threshold = self.threshold
            ident = offline(name)
            login = string(str(ident)) if v < 735 else ident.bytes
            login += string(name) + (b"\0" if v >= 759 else b"")
            if v >= 776:
                login += uuid.UUID(int=42).bytes
            login += connection_options(v, peer.threshold)
            if v in (766, 767):
                login += b"\0"
            peer.send(2, login)
            if v >= 764:
                assert peer.receive() == (3, b"")
                finish = 3 if v >= 766 else 2
                peer.send(finish)
                while peer.receive() != (finish, b""):
                    pass
            peer.send(PROTOCOLS[v]["join"], world(v, 42)[0])
            while True:
                packet, data = peer.receive()
                if packet == 0x7f:  # ordering barrier for assertions
                    peer.send(0x7f, data)
                elif packet == 0x7e and v == 771:  # a backend-owned screen
                    peer.send(52, b"\x03\0\x08\0\x03Own")
                elif packet == 0x7d and v == 771:  # a backend-owned header
                    peer.send(115, b"\x08\0\x03Own\x08\0\0")
                elif packet == packet_ids(v)[2] and data.startswith(b"\0"):
                    self.settings.append(data)
                elif (packet == packet_ids(v)[2] or packet in (65, 68)
                      or 335 <= v < 755 and packet == packet_ids(v)[2] - 2):
                    self.forwarded.append((v, packet, data))


class Viewer(Client):
    command = NetworkClient.command

    def __init__(self, port, v, name="Alice", host="localhost", language="de_de"):
        super().__init__(port, 2, v, host)
        self.protocol, self.packets, self.name = v, PROTOCOLS[v], name
        self.read_timeout = 4
        self.open_id, self.slot_id, self.click_id, self.tab_id = packet_ids(v)
        self.send(0, login_start(name, offline(name), v))
        packet, data = self.receive()
        if packet == 3:
            self.threshold = read_varint(io.BytesIO(data))
            packet, data = self.receive()
        assert packet == 2, (v, packet, data)
        settings = client_settings(v).replace(string("en_us"), string(language), 1)
        if v >= 764:
            self.send(3)
            self.send(0, settings)
            finish = 3 if v >= 766 else 2
            assert self.receive() == (finish, b"")
            self.send(finish)
        self.expect(self.packets["join"])
        if v < 764:
            self.send(self.packets["settings"], settings)

    def __exit__(self, *exc):
        # Wait for the session to drain before checking the next roster or
        # logging the same identity back in on a new connection.
        try:
            if exc[0] is None:
                self.socket.shutdown(socket.SHUT_WR)
                self.reader.read()
        finally:
            super().__exit__(*exc)

    def expect(self, kind):
        packet, data = self.receive()
        assert packet == kind, (self.protocol, kind, packet, data[:256])
        return data

    def header(self, expected, footer):
        stream = io.BytesIO(self.expect(self.tab_id))
        assert plain(component(stream, self.protocol)) == expected, expected
        assert plain(component(stream, self.protocol)) == footer, footer
        assert not stream.read()

    def message(self):
        data = self.expect(self.packets["system_chat"])
        return component(io.BytesIO(data), self.protocol)

    def barrier(self):
        self.send(0x7f, b"done")
        assert self.expect(0x7f) == b"done"

    def overlays(self):
        v = self.protocol
        self.command("overlay")
        packet = io.BytesIO(self.expect(self.packets["system_chat"]))
        assert plain(component(packet, v)) == "Golden"
        trailer = (b"\2" if v < 760 else b"\1") + bytes(16 if 735 <= v < 759 else 0)
        assert packet.read() == trailer
        first = {
            47: 69, 335: 71, 338: 72, 393: 75, 477: 79, 573: 80, 735: 79,
            755: 89, 757: 90, 760: 93, 761: 91, 762: 95, 764: 97, 765: 99,
            766: 101, 768: 108, 770: 107, 773: 112, 775: 114, 777: 116, 778: 117,
        }
        heading = first[max(k for k in first if k <= v)]
        timing = self.expect(heading if v < 755 else heading + 1)
        action = (b"\2" if v < 315 else b"\3") if v < 755 else b""
        assert timing == action + struct.pack(">iii", 10, 20, 5)
        for sub, expected in ((True, "Below"), (False, "Above")):
            stream = io.BytesIO(self.expect(heading - 2 if sub and v >= 755 else heading))
            if v < 755:
                assert read_varint(stream) == int(sub)
            assert plain(component(stream, v)) == expected
            assert not stream.read()
        self.command("boss")
        if v < 107:
            assert plain(self.message()) == "Unsupported"
            return
        boss = (13 if 573 <= v <= 578 or 755 <= v <= 758 else 12 if v < 759 else
                10 if v <= 761 or 764 <= v < 770 or v >= 778 else 11 if v < 764 else 9)
        bar = io.BytesIO(self.expect(boss))
        ident = bar.read(16)
        assert read_varint(bar) == 0
        assert plain(component(bar, v)) == "Round"
        assert bar.read() == struct.pack(">fBBB", 0.5, 1, 2, 4)
        self.command("delta")
        assert self.expect(boss) == ident + b"\2" + struct.pack(">f", 0.75)
        self.command("removebar")
        assert self.expect(boss) == ident + b"\1"

    def menu(self):
        v = self.protocol
        self.command("pick")
        data = io.BytesIO(self.expect(self.open_id))
        window = read_varint(data)
        assert 101 <= window <= 127
        if v < 477:
            assert read_string(data) == "minecraft:hopper"
        else:
            assert read_varint(data) == (15 if v < 765 else 16 if v < 778 else 17)
        assert plain(component(data, v)) == "Choose"
        assert data.read() == (b"\5" if v < 477 else b"")
        version = None
        for slot in range(5):
            packet = self.expect(self.slot_id)
            assert b"secret" not in packet
            body = io.BytesIO(packet)
            assert read_varint(body) == window
            if v >= 756:
                state = read_varint(body)
                if version is not None:
                    assert version == state
                version = state
            assert struct.unpack(">h", body.read(2))[0] == slot
            if slot != 2:
                assert body.read() == (b"\xff\xff" if v < 404 else b"\0")
                continue
            if v < 766:
                if v < 404:
                    assert body.read(2) == b"\0\1"
                else:
                    assert body.read(2) == b"\1\1"
                assert body.read(1) == b"\3"
                if v < 393:
                    assert body.read(2) == b"\0\0"
                assert body.read(1) == b"\x0a"
                if v < 764:
                    assert mutf(body) == ""
                display = nbt(body, 10)["display"]
                name, lore = display["Name"], display["Lore"][0]
                assert "Run" in (plain(json.loads(name)) if v >= 393 else name)
                assert "Click" in (plain(json.loads(lore)) if v >= 477 else lore)
            else:
                assert read_varint(body) == 3
                assert read_varint(body) == 1
                assert read_varint(body) == (5 if v < 770 else 4)
                assert read_varint(body) == 0
                assert read_varint(body) == (5 if v < 774 else 6)
                assert plain(nbt(body)) == "Run"
                assert read_varint(body) == (7 if v < 768 else 8 if v < 774 else 11)
                assert read_varint(body) == 1
                assert plain(nbt(body)) == "Click"
                assert read_varint(body) == (18 if v < 768 or 770 <= v < 774 else 19 if v == 768 or v == 769 else 21)
                assert body.read(1) == b"\1"
                if v < 770:
                    assert read_varint(body) == (14 if v < 768 else 15)  # hide additional tooltip
                    assert read_varint(body) == (12 if v < 768 else 13)  # empty attributes
                    assert body.read(2) == b"\0\0"
                else:
                    assert read_varint(body) == (15 if v < 774 else 18)  # tooltip_display
                    if v >= 778:
                        assert body.read(1) == b"\0"  # split lines
                    assert body.read(2) == b"\0\2"  # show tooltip, hide two components
                    assert read_varint(body) == (13 if v < 774 else 16)
                    assert read_varint(body) == {774: 42, 775: 44, 776: 44, 777: 47, 778: 48, 779: 48}.get(v, 35)
            assert not body.read()
        if v < 768:
            body = io.BytesIO(self.expect(self.slot_id))
            assert body.read(1) == b"\xff"
            if v >= 756:
                assert read_varint(body) == version
            assert body.read() == (b"\xff\xff\xff\xff" if v < 404 else b"\xff\xff\0")
        else:
            cursor = 90 if v < 770 else 89 if v < 773 else 94 if v < 775 else 96 if v < 777 else 98 if v < 778 else 99
            assert self.expect(cursor) == b"\0"
        return window, version

    def click(self, window, version):
        v = self.protocol
        packet = varint(window) + (varint(version) if v >= 756 else b"")
        packet += b"\0\2\0"  # slot 2, left button
        if v < 755:
            packet += b"\x91\x37\0" + (b"\xff\xff" if v < 404 else b"\0")
        else:
            packet += b"\0\0\0"  # pickup, no changed slots, empty cursor
        self.send(self.click_id, packet)

    def check_dialog(self):
        v = self.protocol
        self.command("survey")
        if v < 771:
            assert plain(self.message()) == "Unsupported"
            return
        show, click = (133 if v < 773 else 138 if v < 775 else 140 if v < 777 else 143 if v < 778 else 144,
                       65 if v < 775 else 68)
        raw = self.expect(show)
        assert b"secret" not in raw and raw[0] == 0
        stream = io.BytesIO(raw[1:])
        dialog = nbt(stream)
        assert not stream.read()
        assert dialog["type"] == "minecraft:notice"
        assert plain(dialog["title"]) == "Survey"
        assert [x["key"] for x in dialog["inputs"]] == ["ready", "name", "speed", "mode"]
        route = string(dialog["action"]["action"]["id"])
        assert b"rift:dialog/" in route
        self.send(click, route + b"\4\12\1\0")  # truncated tag
        values = (b"\12\1\0\5ready\1\10\0\4name\0\4John"
                  b"\5\0\5speed" + struct.pack(">f", 2.5) +
                  b"\10\0\4mode\0\1X\1\0\6secret\1\0")
        packet = route + varint(len(values)) + values
        self.send(click, packet)
        assert plain(self.message()) == "reply:John:X:true:2.5:secret"
        self.send(click, packet)  # stale replay after closing
        self.barrier()


def source(lobby, second):
    return r'''
rift.on("status", function(p)
    if p.hostname == "event.test" then
        assert(p.listener == "public" and p.backend == "lobby" and not p.maintenance)
        return {motd={mini="<aqua>Live"},version=rift.legacy("&eJoin"),protocol=-1,
                online=p.online + 2, sample={"Live", {mini="<gold>Event"}}}
    end
    if p.hostname == "bad.test" then return {motd={mini="<unknown>"}} end
    if p.hostname == "clear.test" then return {sample={},max_players=99} end
end)
rift.command("overlay", function(p)
    local t=rift.text
    local v=t.mini("<gold>Golden")
    assert(t.plain(v)=="Golden" and t.to_legacy(v)=="§6Golden")
    assert(t.render(v).extra[1].color=="gold")
    assert(t.plain(t.message("greeting",{who="Name"}),"de-DE")=="Hallo, Name!")
    assert(rift.players.action_bar(p.uuid, v))
    assert(rift.players.title(p.name, {title="Above", subtitle="Below", stay_ms=1000, fade_out_ms=250}))
    return true
end)
local function boss(p, progress)
    return rift.players.boss_bar(p.uuid, "round", {
        text="Round", progress=progress, color="blue", style="notched_10", create_fog=true
    })
end
rift.command("boss", function(p)
    if not boss(p,0.5) then return "Unsupported" end
    return true
end)
rift.command("delta", function(p) assert(boss(p,0.75)) return true end)
rift.command("removebar", function(p) assert(rift.boss_bar(p.name,"round")) return true end)
rift.command("patch", function(p)
    assert(not rift.update_menu(p.uuid, "other", {title="Wrong"}))
    assert(not rift.update_menu(p.uuid, "selector", {slots={{slot=33,item="stone"}}}))
    assert(rift.players.update_menu(p.name, "selector", {
        keys={["*"]={id="patched",item="paper",name="Next",close=true,payload={marker="secret"}}},
        slots={{slot=1,item="stone"},{slot=3,item="stone"}}
    }))
    return true
end)
rift.command("heading", function(p)
    assert(rift.players.tab_list(p.uuid, {mini="<aqua>Custom {player}"}, "Here {server}"))
    return true
end)
rift.command("resetheading", function(p)
    assert(rift.tab_list(p.name))
    return true
end)
rift.command("badmenu", function(p)
    assert(not rift.menu(p.name, {id="bad", slots={{slot=-1,item="stone"}}}))
    assert(not rift.close_menu(p.name,"bad"))
    return "kept"
end)
rift.command("rename", function(p)
    assert(rift.menu(p.name, {id="rename", type="anvil", typing=true, text="Before"}))
    return true
end)
rift.command("rich", function(p)
    return {message={text="Read", color="#ffaa00", click_event={action="run_command",command="/hello"},
            hoverEvent={action="show_text",contents={text="More"}}}}
end)
rift.command("greet", function(p)
    return {message = {message="greeting", args={who=p.name}}}
end)
rift.command("pick", function(p)
    assert(rift.players.menu(p.uuid, {
        id="selector", type="hopper", title={mini="<red>Choose"}, state={marker="secret"},
        layout={"  *  "}, keys={["*"]={
            id="run", item="stone", name=rift.mini("<green>Run"), lore={"Click"}, count=3,
            glint=true, close=true, payload={marker="secret"}
        }}
    }))
    return true
end)
rift.command("redraw", function(p)
    local button = {slot=2, item="paper", name="A", id="buy", payload={amount=5}}
    if p.args=="touch" or p.args=="price" then
        button.name="B"
        if p.args=="price" then button.payload.amount=6 end
        assert(rift.update_menu(p.uuid,"shop",{slots={button}}))
    else
        assert(rift.menu(p.uuid,{id="shop",type="hopper",slots={button}}))
    end
    return true
end)
rift.command("many", function(p)
    local slots={}
    for i=1,54 do
        slots[i]={slot=i-1,item="straw_bed",id="claim",close=true,payload=string.rep("private",550)..i}
    end
    assert(rift.menu(p.uuid,{id="cards",rows=6,slots=slots,state={key=string.rep("state",3000)}}))
    return true
end)
rift.command("nested",function(p)
    local list={}
    for i=1,2 do
        local inputs={}
        for j=1,32 do inputs[j]={type="boolean",key="ready"..j,label="Ready?"} end
        list[i]={type="notice",title="Form",inputs=inputs,
          action={label="Submit",action={type="dynamic/custom",id="form"..i}}}
    end
    assert(rift.dialog(p.uuid,{type="dialog_list",title="Choose",dialogs=list}))
    return true
end)
rift.command("styled",function(p)
    local t=rift.text
    local args={team={style="<#55ffff><bold>"},name={text="Steve",color="gold"},tag="<red>raw"}
    assert(t.plain({mini="<team>[<tag>]</team> <name>",args=args})=="[<red>raw] Steve")
    local raw=t.render(t.mini("<shadow:black><lang:menu.quit><sprite:item/diamond></shadow>"))
    assert(raw.extra[1].shadow_color==1073741824 and raw.extra[1].extra[1].translate=="menu.quit")
    assert(raw.extra[2].extra[1].sprite=="item/diamond")
    return {message=t.mini("<team>[<tag>]</team> <name>",args)}
end)
rift.on("menu", function(p)
    if p.menu=="shop" then
        if p.kind=="click" then assert(rift.players.message(p.uuid,p.action..p.payload.amount)) end
        if p.kind=="close" then assert(rift.players.message(p.uuid,"shop:"..p.reason)) end
        return
    end
    if p.menu=="cards" then
        if p.kind=="click" then
            assert(p.payload==string.rep("private",550).."3" and #p.state.key==15000)
            assert(rift.players.message(p.uuid,"large click"))
        end
        return
    end
    if p.menu=="rename" then
        if p.kind=="text" then assert(rift.players.message(p.uuid,"typing:"..p.text)) end
        if p.kind=="click" then assert(rift.players.message(p.uuid,p.action..":"..p.text)) end
        return
    end
    assert(p.menu=="selector" and p.state.marker=="secret")
    if p.kind=="click" then
        assert(p.slot==2 and p.click=="left" and p.payload.marker=="secret")
        assert(rift.players.message(p.name,p.action=="run" and "clicked" or p.action))
    elseif p.kind=="close" then
        assert(rift.players.message(p.name,"closed:" .. p.reason))
    end
end)
rift.command("survey", function(p)
    local ok=rift.dialog(p.uuid, {
        type="notice", title="Survey", body={{mini="<green>Tell us more"}},
        inputs={
            {type="boolean",key="ready",label="Ready?"},
            {type="text",key="name",label="Name"},
            {type="number_range",key="speed",label="Speed",start=1,["end"]=5,step=0.5},
            {type="single_option",key="mode",label="Mode",options={"X","Y"}}
        },
        action={label="Submit",action={type="dynamic/custom",id="submit",additions={token="secret"}}}
    })
    if not ok then return "Unsupported" end
    return true
end)
rift.on("dialog",function(p)
    if p.action=="form2" then
        assert(p.values.ready32 and p.values.other==nil)
        assert(rift.players.message(p.uuid,"nested reply"))
        return
    end
    assert(p.action=="submit" and p.values.secret==nil)
    local v=p.values
    assert(rift.players.message(p.uuid, "reply:"..v.name..":"..v.mode..":"..tostring(v.ready)..":"..v.speed..":"..p.payload.token))
end)
return {
    authentication={allow_offline_hooks=true}, translation={detect=false}, rate_limit=false,
    listeners={public="127.0.0.1:0"},
    backends={lobby="127.0.0.1:%d", arena="127.0.0.1:%d"},
    routes={public={["*"]="lobby",["arena.test"]="arena"}},
    permissions={
        groups={vip={display_name="Support",weight=345}},
        users={Hidden={meta={["rift.visible-to"]="staff.see"}},Bob={prefix="[VIP] ",inherits={"vip"}}}
    },
    server_list={
        motd={mini="<gold>Lobby"}, version=rift.legacy("&bRift"), favicon="%s",
        max_players=42, sample={{mini="<green>Ready"}, "Two"},
        hosts={["*.test"]={motd="Wildcard"},["arena.test"]={motd="Arena",protocol=-1}}
    },
    tab_list={header={mini="<aqua>{player} on {server}"},footer="{server_online} / {online}",
              players="network",format="&a{prefix}{name} &7[{server}] {group}"},
    text={messages={greeting="Hello, <who>!"},languages={de={greeting="<gold>Hallo, <who>!"}}}
}
''' % (lobby.port, second.port, icon())


def tab_entry(viewer, who, display, weight=0):
    v = viewer.protocol
    ids = {765: 60, 766: 62, 768: 64, 770: 63, 773: 68, 775: 70, 777: 71, 778: 72}
    data = io.BytesIO(viewer.expect(ids[max(i for i in ids if i <= v)]))
    ordered = v >= 768 and weight != 0
    assert data.read(2) == (b"\x69\1" if ordered else b"\x29\1")
    assert data.read(16) == offline(who).bytes
    assert read_string(data) == who
    assert data.read(3) == b"\0\1\1"  # empty properties, listed, display name
    actual = plain(nbt(data))
    assert actual == display, (actual, display)
    if ordered:
        assert read_varint(data) == weight
    assert not data.read()


def tab_order(port, v):
    with Viewer(port, v, "Carol") as carol:
        carol.header("Carol on lobby", "1 / 1")
        with Viewer(port, v, "Bob", "arena.test") as bob:
            carol.header("Carol on lobby", "1 / 2")
            tab_entry(carol, "Bob", "[VIP] Bob [arena] Support", 345)
            bob.header("Bob on arena", "1 / 2")
            tab_entry(bob, "Carol", "Carol [lobby] default")


def network_tab(port):
    with Viewer(port, 771) as alice:
        alice.header("Alice on lobby", "1 / 1")
        alice.send(0x7d)
        alice.barrier()  # a backend header must be suppressed
        alice.command("heading")
        alice.header("Custom Alice", "Here lobby")
        alice.command("resetheading")
        alice.header("Alice on lobby", "1 / 1")
        with Viewer(port, 771, "Bob", "arena.test") as bob:
            alice.header("Alice on lobby", "1 / 2")
            tab_entry(alice, "Bob", "[VIP] Bob [arena] Support", 345)
            bob.header("Bob on arena", "1 / 2")
            tab_entry(bob, "Alice", "Alice [lobby] default")
            assert status(port, 771)["players"]["online"] == 2
        alice.header("Alice on lobby", "1 / 1")
        assert alice.expect(62) == b"\1" + offline("Bob").bytes
        with Viewer(port, 771, "Hidden", "arena.test") as hidden:
            hidden.header("Hidden on arena", "1 / 2")
            tab_entry(hidden, "Alice", "Alice [lobby] default")
            assert status(port, 771)["players"]["online"] == 1
            assert status(port, 771, "event.test")["players"]["online"] == 3
            alice.barrier()
        alice.barrier()


def dynamic_screens(port):
    with Viewer(port, 771, "Forms") as client:
        client.header("Forms on lobby", "1 / 1")
        client.command("styled")
        styled = client.message()
        assert plain(styled) == "[<red>raw] Steve", styled
        assert styled["extra"][0]["bold"] and styled["extra"][0]["color"] == "aqua"
        assert styled["extra"][-1] == {"color": "gold", "text": "Steve"}

        def slots(indexes, cursor=False):
            for index in indexes:
                data = io.BytesIO(client.expect(client.slot_id))
                assert read_varint(data) == window
                version = read_varint(data)
                assert data.read(2) == struct.pack(">h", index)
                item = data.read()
                assert b"private" not in item and b"state" not in item
            if cursor:
                assert client.expect(89) == b"\0"
            return version

        client.command("redraw")
        window = read_varint(io.BytesIO(client.expect(client.open_id)))
        original = slots(range(5), True)
        client.command("redraw touch")
        cosmetic = slots([2])
        assert cosmetic != original
        client.barrier()
        for state in (original, cosmetic):
            client.click(window, state)
            slots(range(5), True)
            assert plain(client.message()) == "buy5"
        client.command("redraw")
        cosmetic = slots([2])  # same owner, type and ID, no close/open
        client.barrier()
        client.command("redraw price")
        price = slots([2])
        client.click(window, cosmetic)
        slots(range(5), True)
        client.barrier()  # a payload change invalidates the old click
        client.click(window, price)
        slots(range(5), True)
        assert plain(client.message()) == "buy6"
        client.send(client.click_id + 1, varint(window))
        assert plain(client.message()) == "shop:player"

        client.command("many")
        window = read_varint(io.BytesIO(client.expect(client.open_id)))
        version = slots(range(54), True)
        client.click(window, version)
        assert client.expect(17) == varint(window)
        assert plain(client.message()) == "large click"

        client.command("nested")
        definitions = nbt(io.BytesIO(client.expect(133)[1:]))["dialogs"]
        assert [len(d["inputs"]) for d in definitions] == [32, 32]
        route = string(definitions[1]["action"]["action"]["id"])
        values = b"\12\1\0\7ready32\1\1\0\5other\1\0"
        client.send(65, route + varint(len(values)) + values)
        assert plain(client.message()) == "nested reply"
        client.barrier()


def interactions(port, lobby):
    with Viewer(port, 771, "Carol") as client:
        client.header("Carol on lobby", "1 / 1")
        window, state = client.menu()
        client.command("badmenu")
        assert plain(client.message()) == "kept"
        client.click(window, state + 1)
        for _ in range(5):
            client.expect(client.slot_id)
        assert client.expect(89) == b"\0"
        client.barrier()
        client.send(0x7e)  # backend opens its own window
        assert client.expect(52) == b"\x03\0\x08\0\x03Own"
        assert plain(client.message()) == "closed:backend"
        client.click(window, state)
        client.barrier()
        window, state = client.menu()
        client.send(client.click_id, varint(window) + varint(state) + b"\0\6\0\0\0\0")
        for _ in range(5):
            client.expect(client.slot_id)
        client.expect(89)
        client.send(client.click_id + 1, varint(window))
        assert plain(client.message()) == "closed:player"
        client.barrier()
        assert lobby.settings == [b"\0\xff\xff\xff\xff\x0f\xff\xff\0\0\0\0"], lobby.settings
        window, state = client.menu()
        client.command("patch")
        for index in (1, 2, 3):
            data = io.BytesIO(client.expect(client.slot_id))
            assert read_varint(data) == window
            version = read_varint(data)
            assert version != state and data.read(2) == struct.pack(">h", index)
            contents = data.read()
            if index == 2:
                assert b"Next" in contents
            assert contents != b"\0"
        client.barrier()
        client.click(window, state)  # previous action is no longer safe
        for _ in range(5):
            client.expect(client.slot_id)
        client.expect(89)
        client.barrier()
        client.click(window, version)
        assert client.expect(17) == varint(window)
        assert plain(client.message()) == "patched"
        assert plain(client.message()) == "closed:button"
        client.command("rename")
        data = io.BytesIO(client.expect(52))
        window = read_varint(data)
        assert read_varint(data) == 8
        for n in range(3):
            data = io.BytesIO(client.expect(client.slot_id))
            assert read_varint(data) == window
            state = read_varint(data)
            assert struct.unpack(">H", data.read(2))[0] == n
        assert client.expect(19) == varint(window) + bytes(4)
        assert client.expect(89) == b"\0"
        client.send(47, string("Changed"))
        assert plain(client.message()) == "typing:Changed"
        client.click(window, state)
        client.expect(client.slot_id)
        client.expect(client.slot_id)
        client.expect(19)
        client.expect(89)
        assert plain(client.message()) == "submit:Changed"
        client.send(client.click_id + 1, varint(window))
        raw = string("test:backend") + b"\1\0"
        client.send(65, raw)
        client.barrier()
        assert lobby.forwarded == [(771, 65, raw)], lobby.forwarded


def settings_capacity(binary):
    from script_gyr import check

    script = """
        local function labels(prefix,n)
            local entries={}
            for i=1,n do entries["key"..i]=prefix..i end
            return entries
        end
        local hosts={}
        for i=1,256 do hosts["host"..i..".test"]={motd="host"..i} end
        return {listeners={public="127.0.0.1:0"},backends={lobby="127.0.0.1:25566"},
            routes={public="lobby"},server_list={hosts=hosts},
            text={messages=labels("main",1024),languages={de=labels("de",1024),fr=labels("fr",1024)}}}
    """
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "rift.lua"
        check(binary, path, script)
        check(binary, path, script.replace("1,256", "1,257"), "too many server_list.hosts")
        check(binary, path, script.replace('labels("fr",1024)', 'labels("fr",1025)'), "too many messages")


def exercise(binary, versions):
    settings_capacity(binary)
    with contextlib.ExitStack() as stack:
        first = Lobby("lobby", 32)
        second = Lobby("arena", -1)
        stack.callback(first.close)
        stack.callback(second.close)
        port, output = stack.enter_context(proxy(binary, source(first, second)))
        try:
            listing = status(port, 771)
            assert listing["version"] == {"name": "§bRift", "protocol": 771}
            assert listing["favicon"] == icon() and plain(listing["description"]) == "Lobby"
            assert [x["name"] for x in listing["players"]["sample"]] == ["§aReady", "Two"]
            assert listing["players"]["online"] == 0 and listing["players"]["max"] == 42
            assert plain(status(port, 771, "a.test")["description"]) == "Wildcard"
            override = status(port, 764, "ARENA.TEST.")
            assert plain(override["description"]) == "Arena" and override["version"]["protocol"] == -1
            event = status(port, 771, "event.test")
            assert plain(event["description"]) == "Live" and event["favicon"] == icon(), event
            assert event["version"] == {"name": "§eJoin", "protocol": -1}
            assert [row["name"] for row in event["players"]["sample"]] == ["Live", "§6Event"]
            assert event["players"]["online"] == 2 and event["players"]["max"] == 42
            empty = status(port, 771, "clear.test")
            assert empty["players"]["sample"] == [] and empty["players"]["max"] == 99
            assert plain(status(port, 771, "bad.test")["description"]) == "Wildcard"
            assert status(port, 771) == listing
            for v in versions:
                with Viewer(port, v, f"User{v}") as client:
                    client.header(f"User{v} on lobby", "1 / 1")
                    client.command("greet")
                    greeting = client.message()
                    assert plain(greeting) == f"Hallo, User{v}!", (v, greeting)
                    assert greeting["extra"][0]["color"] == "gold"
                    client.command("rich")
                    rich = client.message()
                    assert rich["color"] == ("gold" if v < 735 else "#ffaa00"), (v, rich)
                    if v < 770:
                        assert rich["clickEvent"]["value"] == "/hello"
                        assert rich["hoverEvent"]["value" if v < 735 else "contents"]["text"] == "More"
                    else:
                        assert rich["click_event"]["command"] == "/hello"
                        assert rich["hover_event"]["value"]["text"] == "More"
                    client.overlays()
                    if v < 335:
                        continue
                    window, version = client.menu()
                    client.click(window, version)
                    if v < 755:
                        transaction = 17 if v < 393 or v >= 751 else 19 if 573 <= v < 735 else 18
                        assert client.expect(transaction) == varint(window) + b"\x91\x37\0"
                    close, result = client.receive()
                    assert result == varint(window), (v, close, result)
                    if v < 755:
                        # The button closed the screen before the reply arrived.
                        client.send(client.click_id - 2, varint(window) + b"\x91\x37\1")
                    assert plain(client.message()) == "clicked"
                    assert plain(client.message()) == "closed:button"
                    client.click(window, version)  # already closed
                    client.barrier()
                    client.check_dialog()
                assert not first.errors and not first.forwarded, (first.errors, first.forwarded)
            for v in versions:
                if v >= 765:
                    tab_order(port, v)
            network_tab(port)
            dynamic_screens(port)
            interactions(port, first)
            assert not first.errors and not second.errors, (first.errors, second.errors)
            print(f"ok: server list, network tabs, localized chat, overlays and supported screens on {len(versions)} protocols")
        except Exception:
            print(output())
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    parser.add_argument("--protocol", type=int, action="append")
    args = parser.parse_args()
    exercise(args.binary.resolve(), args.protocol or list(PROTOCOLS))
