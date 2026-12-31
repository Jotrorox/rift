#!/usr/bin/env python3
"""Exercise permission edits, request grants and durable changes on a real proxy."""

import argparse
import asyncio
from contextlib import closing
import gzip
import io
import json
from pathlib import Path
import secrets
import struct
import subprocess
import time
from urllib.parse import quote

from bus_gyr import (
    OK, failure, frame, network, publish, read_frame, request, send_one,
    service, store, string, subscribe, unpack_message,
)
from proxy import Backend, Player, offline
from minecraft import read_varint, string as game_string, varint
from network_gyr import settings_id
from network_wire import read_string


ID = offline("Builder").hex
OTHER = offline("Visitor").hex
TARGET = {"user": ID}
CHANGES = "rift.perms.changes"
UPDATE = "rift.perms.update"


def node_change(key, value=True, subject=TARGET, **options):
    return {"op": "set_node", "subject": subject,
            "node": {"kind": "permission", "key": key, "value": value, **options}}


def configuration(node, lobby):
    for key in ["RIFT_BACKEND", "RIFT_WRITER", "RIFT_OTHER", "RIFT_VIEWER"]:
        node.env[key] = secrets.token_hex(24)
    principals = r'''
      {name="server.lobby", token_env="RIFT_BACKEND",
       publish={"rift.perms.>", "rift.perms.hello", "rift.perms.register", "rift.perms.apply", "rift.perms.command"},
       subscribe={"rift.perms.update", "rift.perms.update.>", "rift.events.permissions", "rift.perms.changes"}},
      {name="server.other", token_env="RIFT_OTHER", publish={"rift.perms.apply"}},
      {name="automation", token_env="RIFT_WRITER", control=true,
       publish={"rift.perms.apply","rift.perms.sync"}},
'''
    hooks = r'''
local p = require("rift.permissions")
p.contexts.provide("region", function(player)
    assert(player.name == "Builder" and player.uuid and player.server == "lobby")
    return {"hill", "park"}
end)
p.on_change(function(change)
    if change.key == "event.source" then
        assert(change.revision == p.revision() and change.actor == "backend:automation")
        assert(change.reason == "event reward" and change.before == nil and change.after.value)
        assert(change.subject == "user:__ID__" and change.kind == "permission")
        p.apply({"user","__ID__","permission","set","event.callback",true})
        print("callback complete")
    elseif change.key == "event.callback" then
        error("permission callback recursed")
    end
end)
'''.replace("__ID__", ID)
    rules = r'''
    permissions = {file="permissions.json",
       groups={default={permissions={["immutable.node"]=true}}},
       users={["__ID__"]={permissions={
           ["rift.perms.user.permission.set"]=true, ["client.allowed"]=true,
           ["location.access"]={value=true,contexts={region="hill"}},
           ["scoped.client"]={value=true,contexts={server="lobby",region="hill"}}
       }}}},
    on_join = function(player)
        assert(player.has_permission("location.access"))
        print("provider ready")
    end,
'''.replace("__ID__", ID)
    source = node.source(callback=rules, backend=lobby.port, extra='changes_path = "events.bin",')
    source = source.replace("principals = {", "principals = {" + principals)
    source = source.replace(
        'admin = { listen =',
        'web = { token_env="RIFT_ADMIN_TOKEN", operators={viewer={token_env="RIFT_VIEWER",permissions={"read"}}}, listen =',
    )
    return hooks + source


def api(node, path, body=None, *, method=None, status=200, token="RIFT_ADMIN_TOKEN", timeout=5):
    client = node.admin_client(timeout=timeout)
    try:
        if method is None:
            method = "GET" if body is None else "POST"
        if body is not None and not isinstance(body, bytes):
            body = json.dumps(body).encode()
        client.request(method, "/api/perms/" + path, body, {
            "Authorization": "Bearer " + node.env[token],
            "Content-Type": "application/json",
        })
        result = client.getresponse()
        data = result.read()
        assert result.status == status, (method, path, result.status, data[:512], node.log.read_text())
        if result.getheader("Content-Type") == "application/gzip":
            data = gzip.decompress(data)
        return json.loads(data)
    finally:
        client.close()


async def message(reader, expected):
    address, inbox, payload = unpack_message(await asyncio.wait_for(read_frame(reader), 5))
    assert address == expected.encode() and not inbox, (address, inbox)
    return json.loads(payload)


def cursor(code, *extra):
    return frame(code, string(CHANGES), string("worker"), *extra)


async def pull(client):
    reader, writer = await client.create_stream()
    writer.write(cursor(13, struct.pack(">I", 32)))
    writer.write_eof()
    result = []
    while True:
        reply = await read_frame(reader)
        if reply == OK:
            return result
        assert reply[0] == 14, reply[:100]
        seq, stamp, count = struct.unpack_from(">QQI", reply, 1)
        subject, inbox, payload = unpack_message(b"\x07" + reply[21:])
        assert subject == CHANGES.encode() and not inbox and stamp and count
        result.append((seq, json.loads(payload)))


async def eventually(node, needle):
    deadline = time.monotonic() + 8
    while needle not in (output := node.log.read_text()):
        assert time.monotonic() < deadline, (needle, output)
        await asyncio.sleep(.02)


def complete(player, text):
    player.client.send(settings_id(player.protocol) + 1, varint(39) + game_string(text))
    packet_id, payload = player.client.receive()
    assert packet_id == 15
    data = io.BytesIO(payload)
    assert read_varint(data) == 39
    assert read_varint(data) == text.rfind(" ") + 1
    assert read_varint(data) == len(text.split(" ")[-1])
    values = []
    for _ in range(read_varint(data)):
        values.append(read_string(data))
        assert data.read(1) == b"\0"
    assert not data.read()
    return values


async def typed_edits(node, player):
    async with node.client("RIFT_BACKEND") as backend, node.client("RIFT_WRITER") as writer, \
            node.client("RIFT_OTHER") as other, node.client("RIFT_TEST_SERVICE") as broad:
        before = await service(backend, "rift.perms.revision")
        hello = {"server": "lobby", "revision": before, "client_version": "test/1"}
        await service(backend, "rift.perms.hello", {**hello, "server": "other"}, ok=False)
        reply = await service(backend, "rift.perms.hello", hello)
        assert reply["protocol"] == 1 and reply["revision"] == before and reply["limits"]["batch"] == 16
        assert "test/1" in node.command("perms backends")
        registrations = [{"node": f"game.build.{n}", "default": "op", "plugin": "sample",
                          "description": "Build a structure"} for n in range(400)]
        registered = await service(backend, "rift.perms.register", {"permissions": registrations})
        assert registered["registered"] == len(registrations)
        assert "game.build.399" in node.command("perms registered")
        # A player with only user.permission.set cannot request a trace or read groups.
        assert complete(player, "/perms ") == ["user"]
        assert complete(player, "/perms user B") == ["Builder"]
        assert complete(player, "/perms user Builder ") == ["permission"]
        assert complete(player, "/perms user Builder permission ") == ["set"]
        assert complete(player, "/perms user Builder permission set game.build.399") == ["game.build.399"]
        assert len(complete(player, "/perms user Builder permission set game.build.")) == 100
        assert not complete(player, "/perms trace Builder game.")
        assert not complete(player, "/perms group ")
        more = [{"node": "game.new", "default": True}, {**registrations[0], "default": False}]
        assert (await service(backend, "rift.perms.register", {"append": True, "permissions": more}))["registered"] == 2
        assert complete(player, "/perms user Builder permission set game.ne") == ["game.new"]
        assert "game.build.0 [server.lobby sample] default=false" in node.command("perms registered")
        await service(backend, "rift.perms.register", {"permissions": [{"node": "bad node"}]}, ok=False)
        assert "game.build.399" in node.command("perms registered")
        await publish(backend, "rift.perms.register", b'[{"node":"sample.use","default":"op:2"}]')
        assert "sample.use" in node.command("perms registered") and "game.build" not in node.command("perms registered")
        assert (await service(backend, "rift.perms.revision")) == before

        assert await send_one(backend, cursor(12, string(CHANGES), struct.pack(">QII", 0, 100, 32))) == OK
        assert await pull(backend) == []
        failure(await send_one(backend, store(CHANGES, b"forged", CHANGES)), 2)
        # Exact grant, backend ownership and verb checks must all hold.
        change = {"actor": ID, "change": node_change("client.allowed", subject={"user": OTHER})}
        command = {"actor_uuid": ID, "args": ["user", "Builder", "permission", "set", "client.forbidden"]}
        denied = await service(backend, "rift.perms.command", command)
        assert not denied["accepted"] and denied["component"] == {"text": denied["text"], "color": "red"}
        assert denied["revision"] == before
        await service(backend, "rift.perms.command", {**command, "actor_uuid": OTHER}, ok=False)
        await service(backend, "rift.perms.command", {**command, "actor": ID}, ok=False)
        await service(backend, "rift.perms.command", {**command, "line": "sync"}, ok=False)
        await service(backend, "rift.perms.command", {"args": ["sync"]}, ok=False)
        failure(await request(broad, "rift.perms.apply", json.dumps(change).encode()), 1)
        failure(await request(backend, "rift.perms.update", b"{}"), 1)
        await service(other, "rift.perms.apply", change, ok=False)
        await service(backend, "rift.perms.apply", {"change": change["change"]}, ok=False)
        await service(backend, "rift.perms.apply", {**change, "change": node_change("client.forbidden")}, ok=False)
        temporary = node_change("client.allowed", subject={"user": OTHER}, expires_at=int(time.time()) + 600)
        await service(backend, "rift.perms.apply", {"actor_uuid": ID, "change": temporary}, ok=False)
        # Missing fields inherit the actor's current contexts. A requested
        # destination always takes precedence over that player's server.
        scoped = {"actor": ID, "dry_run": True,
                  "change": node_change("scoped.client", subject={"user": OTHER}, contexts={"server": "lobby"})}
        assert (await service(backend, "rift.perms.apply", scoped))["count"] == 1
        scoped["change"]["node"]["contexts"]["server"] = "elsewhere"
        await service(backend, "rift.perms.apply", scoped, ok=False)
        await service(backend, "rift.perms.apply", {**change, "change": {"op": "create_group", "name": "admin"}}, ok=False)
        assert (await service(backend, "rift.perms.revision")) == before
        events, events_tx = await subscribe(backend, UPDATE)
        mirror, mirror_tx = await subscribe(backend, "rift.events.permissions")
        subjects, subjects_tx = await subscribe(backend, UPDATE + "." + OTHER)
        resync, resync_tx = await subscribe(backend, UPDATE + ".resync")
        applied = await service(backend, "rift.perms.apply", change)
        assert applied["ops"] == 1 and applied["changed_users"] == [OTHER] and applied["revision"] == before + 1
        first = await message(events, UPDATE)
        assert first["actor"] == "uuid:" + ID and first["changed"] == [OTHER]
        assert first["ops"][0]["before"] is None and first["ops"][0]["after"]["key"] == "client.allowed"
        assert await message(mirror, "rift.events.permissions") == first
        subject = await message(subjects, UPDATE + "." + OTHER)
        assert subject["uuid"] == OTHER and subject["revision"] == first["revision"]
        assert await pull(backend) == [(1, first)]
        assert await send_one(backend, cursor(15, struct.pack(">Q", 1))) == OK

        batch = {"op": "batch", "changes": [
            {"op": "create_group", "name": "trial", "weight": 7, "display_name": "Trial"},
            node_change("test.group", subject={"group": "trial"}),
            {"op": "set_track", "name": "rank", "groups": ["default", "trial"]},
            {"op": "promote", "user": ID, "track": "rank"},
            {"op": "set_primary_group", "group": "trial", "user": ID},
        ]}
        bad = {**batch, "changes": batch["changes"] + [{"op": "delete_group", "name": "default"}]}
        await service(writer, "rift.perms.apply", {"change": bad}, ok=False)
        assert await service(backend, "rift.perms.revision") == before + 1
        result = await service(writer, "rift.perms.apply", {"change": batch, "reason": "promotion"})
        assert result["revision"] == before + 2 and result["ops"] == 5 and "trial" in result["changed_groups"]
        second = await message(events, UPDATE)
        assert second["reason"] == "promotion" and second["actor"] == "backend:automation"
        assert {e["op"] for e in second["ops"]} == {"group", "node", "primary_group", "track"}
        assert node.command(f"perms check {ID} test.group").endswith(" = true")
        typed = await service(backend, "rift.perms.groups.get", {"names": ["trial"], "permissions": True})
        assert typed["groups"][0]["nodes"][0]["key"] == "test.group"
        batch_reply = await service(backend, "rift.perms.subject.batch", {"uuids": [ID, OTHER]})
        assert [s["uuid"] for s in batch_reply["subjects"]] == [ID, OTHER]

        sync = await service(writer, "rift.perms.sync")
        assert sync["resync"] > 0 and await message(resync, UPDATE + ".resync") == sync
        watch = await service(backend, "rift.perms.revision", {"watch": True})
        assert watch["resync"] == sync["resync"] and watch["revision"] == before + 2
        node.command("perms sync")
        assert (await message(resync, UPDATE + ".resync"))["resync"] > sync["resync"]
        for tx in [events_tx, mirror_tx, subjects_tx, resync_tx]:
            tx.write_eof()

        result = await service(writer, "rift.perms.apply", {"change": node_change("event.source"), "reason": "event reward"})
        await eventually(node, "callback complete")
        assert node.command(f"perms check {ID} event.callback").endswith(" = true")
        assert node.command("perms")["revision"] == result["revision"] + 1
        return second


def web_edits(node):
    api(node, "registered", token="RIFT_VIEWER", status=403)
    api(node, "apply", {"change": node_change("denied")}, token="RIFT_VIEWER", status=403)
    api(node, "apply", {"actor": ID, "change": node_change("spoofed")}, status=400)
    inventory = api(node, "backends")
    lobby = next(b for b in inventory["backends"] if b["principal"] == "server.lobby")
    assert lobby["client_version"] == "test/1" and lobby["stale"] and lobby["requests"] > 1
    registry = api(node, "registered")["registered"]
    assert registry[0]["default"] == "op:2" and registry[0]["owner"] == "server.lobby"

    before = api(node, "revision")["revision"]
    keys = ["test.key_1", "test.key_2", "test.keyx1"]
    batch = {"op": "batch", "changes": [node_change(key, contexts={"server": "lobby"}) for key in keys]}
    preview = api(node, "apply", {"change": batch, "dry_run": True})
    assert preview["dry_run"] and preview["revision"] == before and preview["count"] == 3
    assert api(node, "revision")["revision"] == before
    reply = api(node, "apply", {"change": batch, "reason": "bulk setup"})
    assert reply["revision"] == before + 1 and reply["ops"] == 3
    assert api(node, "apply", {"change": batch})["ops"] == 0
    assert api(node, "apply", {"change": {"op": "batch", "changes": [
        node_change("same.slot", False), {"op": "unset_node", "subject": TARGET, "kind": "permission", "key": "same.slot"}
    ]}})["ops"] == 0
    api(node, "apply", {"change": {"op": "batch", "changes": [batch]}}, status=400)

    selection = {"kind": "permission", "key_like": r"TEST.KEY\_%", "value": "true", "subjects": "users",
                 "contexts": {"server": "lobby"}, "source": "store", "subject": TARGET}
    patch = {"value": False, "source": "plugin:operator", "expires_at": int(time.time()) + 5000}
    body = {"filter": selection, "patch": patch}
    preview = api(node, "bulk", {**body, "dry_run": True})
    assert preview["count"] == 2 and all(step["before"]["value"] and not step["after"]["value"] for step in preview["ops"])
    assert api(node, "revision")["revision"] == before + 1
    api(node, "bulk", {"filter": {"key_typo": "ignored"}, "patch": {"delete": True}}, status=400)
    api(node, "bulk", {"filter": {}, "patch": {}}, status=400)
    api(node, "bulk", {"filter": {}, "patch": {"delete": True}}, status=409)
    api(node, "bulk", {"filter": {}, "patch": {"delete": True}, "dry_run": "true"}, status=400)
    assert api(node, "revision")["revision"] == before + 1
    api(node, "bulk", {**body, "if_revision": before}, status=409)
    api(node, "bulk", {**body, "if_revision": "invalid"}, status=400)
    done = api(node, "bulk", {**body, "reason": "limited update", "if_revision": preview["revision"]})
    assert done["ops"] == 2 and not done["dry_run"] and done["revision"] == before + 2
    assert node.command("perms check Builder test.key_1").endswith(" = false")
    assert node.command("perms check Builder test.keyx1").endswith(" = true")
    assert api(node, "bulk", body)["ops"] == 0

    cli = r"perms bulk users subject user:Builder source plugin:operator key test.key\_% kind permission value false context server=lobby"
    dry = node.command(cli + " set-context global set-value true permanent --dry-run")
    assert dry["dry_run"] and dry["count"] == 4  # two removals and two inserts
    node.command(cli + " set-context global set-value true permanent")
    holders = api(node, "search?like=test.key%5C_%25&subjects=users&source=plugin%3Aoperator")["holders"]
    assert len(holders) == 2 and all("expires_at" not in hit["node"] and hit["node"]["value"] for hit in holders)
    assert api(node, "search?like=test.key%25&limit=1")["truncated"]
    node.command("perms bulk key test.key_2 context global set-expiry 1h set-source import")
    node.command("perms bulk key test.key_2 source import delete")
    assert node.command("perms check Builder test.key_2").endswith(" = undefined")
    assert "test.key_1" in node.command("perms search test.key%")
    assert "bulk" in node.command("perms log --subject user:" + ID)
    assert "bulk" in node.command("perms log --subject Builder")
    assert "set_node" in node.command("perms log --actor Builder")
    assert "batch" in node.command("perms log --subject track:rank")
    audit = api(node, f"audit?since={before}&subject=user%3A{ID}&limit=2")["events"]
    assert [row["reason"] for row in audit] == ["bulk setup", "limited update"]
    assert len(api(node, "audit?actor=backend%3Aautomation")["events"]) == 2

    users = api(node, "users?q=build&group=trial")["users"]
    assert users[0]["uuid"] == ID and users[0]["online"]
    user = api(node, "users/Builder")
    assert user["primary_group"] == "trial" and "trial" in users[0]["groups"]
    assert user["contexts"]["region"] == ["hill", "park"]
    compiled = api(node, f"users/{ID}/compiled?server=lobby&region=park&region=hill")
    assert compiled["contexts"]["region"] == ["hill", "park"] and "trial" in compiled["groups"]
    assert compiled["subject"]["uuid"] == ID and compiled["meta"]["primary_group"] == "trial"
    trace = api(node, "trace", {"user": ID, "node": "location.access"})
    assert trace["result"] and trace["winner"]["subject"] == TARGET and trace["ranks"]["0"] == "user:" + ID
    trace = api(node, "trace", {"user": ID, "node": "location.access", "contexts": {"region": "park"}})
    assert trace["result"] is None and trace["losers"][0]["reason"] == "inactive contexts"

    assert api(node, "groups", {"name": "VIP", "weight": 4}, status=201)["name"] == "vip"
    api(node, "groups/vip", {"weight": 8, "display_name": "VIP team"}, method="PATCH")
    assert api(node, "groups/vip")["display_name"] == "VIP team"
    assert any(g["name"] == "vip" and g["weight"] == 8 for g in api(node, "groups")["groups"])
    api(node, "tracks/promotions", {"groups": ["default", "vip"]}, method="PUT")
    assert api(node, "tracks/promotions")["groups"] == ["default", "vip"]
    assert len(api(node, "tracks")["tracks"]) == 2
    api(node, "tracks/promotions/promote", {"user": OTHER})
    api(node, f"users/{OTHER}", {"primary_group": "vip"}, method="PATCH")
    assert api(node, f"users/{OTHER}")["primary_group"] == "vip"
    api(node, f"users/{OTHER}", {"primary_group": None}, method="PATCH")
    api(node, "tracks/promotions/demote", {"user": OTHER})
    api(node, "tracks/promotions", method="DELETE")

    text = {"kind": "prefix", "priority": -8, "text": "Guest", "contexts": {"server": "lobby", "tag": "red"}}
    created = api(node, "groups/vip/nodes", text, method="PUT")
    assert created["id"] == "prefix:-8@server=lobby;tag=red"
    path = "groups/vip/nodes/" + quote(created["id"], safe="")
    assert api(node, path)["node"]["text"] == "Guest"
    api(node, path, {"kind": "prefix"}, method="PUT", status=400)
    assert api(node, path)["node"]["text"] == "Guest"
    moved = api(node, path, {**text, "contexts": {}}, method="PUT")
    assert moved["ops"] == 2 and moved["id"] == "prefix:-8"
    api(node, path, status=404)
    assert len(api(node, "groups/vip/nodes")["nodes"]) == 1
    api(node, "groups/vip/nodes/prefix%3A-8", method="DELETE")
    assert api(node, "groups/vip/nodes/prefix%3A-8", method="DELETE")["ops"] == 0
    api(node, "groups/vip", method="DELETE")

    # A moved slot beats an existing destination regardless of insertion order.
    pair = [node_change("merge.example", False, contexts={"server": "lobby"}), node_change("merge.example")]
    api(node, "apply", {"change": {"op": "batch", "changes": pair}})
    node.command("perms bulk key merge.example context server=lobby set-context global")
    assert node.command("perms check Builder merge.example").endswith(" = false")
    assert len(api(node, "search?node=merge.example")["holders"]) == 1
    api(node, "sync", {})
    assert api(node, "revision")["resync"] >= 3

    incoming = {"users": {OTHER: {"nodes": [{"type": "permission", "key": "import.grant", "value": True}]}}}
    # A bad import cannot erase previously committed data, even with replace.
    api(node, "import?replace=true", gzip.compress(json.dumps(incoming).encode()))
    api(node, "import?replace=true", b"broken", status=400)
    assert node.command(f"perms check {OTHER} import.grant").endswith(" = true")
    plain = api(node, "export")
    assert plain["users"] and plain["groups"] and api(node, "export?gzip=true") == plain
    # Multi-valued AND contexts cannot be expressed as a LuckPerms OR.
    api(node, "apply", {"change": node_change("multi.region", contexts={"region": ["hill", "park"]})})
    api(node, "export?strict=true", status=409)
    api(node, "export?strict=bad", status=400)
    extended = api(node, "export?gzip=true")
    assert "broaden access" in extended["riftWarning"]
    matches = [n for user in extended["users"].values() for n in user["nodes"] if n["key"] == "multi.region"]
    assert len(matches) == 1 and matches[0]["riftContextMode"] == "all"
    assert matches[0]["context"] == {"region": ["hill", "park"]}


async def reload_contexts(node, source):
    baseline = api(node, "revision")["revision"]
    changed = source.replace('["immutable.node"]=true', '["immutable.node"]=false')
    changed = changed.replace('return {"hill", "park"}', 'print("provider refreshed")\n    return "park"')
    node.config.write_text(changed)
    node.command("reload")
    await eventually(node, "provider refreshed")
    assert node.command("perms check Builder location.access").endswith(" = undefined")
    events = api(node, f"audit?since={baseline}&subject=group%3Adefault")["events"]
    assert len(events) == 1 and events[0]["actor"] == "system"
    assert events[0]["ops"][0]["before"]["value"] and not events[0]["ops"][0]["after"]["value"]
    node.command("reload")
    assert api(node, f"audit?since={baseline}")["events"] == events


async def lua_objects(node, lobby):
    script = r'''
local p = require("rift.permissions")
assert(not pcall(p.user, "Builder"))
rift.after(10, function()
    local g = p.group("temporary")
    assert(not g:exists())
    assert(g:create({weight=9, display_name="Test"}).changed)
    assert(g:exists() and g:set_weight(10).changed and g:set_display_name("Helpers").changed)
    assert(g:set("guild.build", true, {reason="guild opening"}).changed)
    assert(not g:set("guild.build", true).changed and #g:nodes() == 1)
    local u = p.user("__ID__")
    assert(u:add_parent("temporary", {expires_in=600}).changed)
    assert(p.has("__ID__", "guild.build"))
    assert(u:set_primary_group("temporary").changed)
    assert(p.meta("__ID__").primary_group == "temporary")
    assert(u:set_primary_group(nil).changed)
    assert(u:remove_parent("temporary").changed)
    local ctx = {region={"hill","park"}}
    assert(u:set("guild.enter", true, {contexts=ctx, expires_in=600}).changed)
    assert(u:set_meta("points", 12, {contexts=ctx}).changed)
    assert(u:set_prefix(3, "Member").changed and u:set_suffix(1, "!").changed)
    local m = p.meta("__ID__", ctx)
    assert(m.meta.points == "12" and m.prefix == "Member" and m.suffix == "!")
    assert(#u:nodes() == 4 and p.check("__ID__", "guild.enter", ctx))
    assert(u:unset_meta("points", {contexts=ctx}).changed)
    assert(u:unset_prefix(3).changed and u:unset_suffix(1).changed)
    assert(u:unset("guild.enter", ctx).changed)
    assert(not pcall(function() u:set("bad", true, {expires_in=1,expires_at=42}) end))
    assert(not pcall(function() g:clear({server=false}) end))
    local t = p.track("guild", true)
    assert(t:set({"default","temporary"}).changed)
    assert(t:groups()[2] == "temporary" and p.track("guild")[1] == "default")
    assert(t:promote("__ID__", {server="lobby"}).changed)
    assert(p.check("__ID__", "guild.build", {server="lobby"}))
    assert(t:demote("__ID__", {server="lobby"}).changed)
    assert(t:set({}).changed and #t:groups() == 0)
    assert(g:clear().changed and g:delete().changed and not g:exists())
    local typed = {change={op="batch", changes={
        {op="create_group",name="first"},
        {op="set_weight",group="first",weight=42},
        {op="set_node",subject={group="first"},node={kind="permission",key="kit.read",value=true}}
    }}, reason="script batch"}
    local applied = p.apply(typed)
    assert(applied.changed and applied.ops == 2 and not applied.queued)
    assert(p.group("first"):exists())
    typed.actor = "__ID__"
    assert(not pcall(p.apply, typed))
    print("Lua methods verified")
end)
'''.replace("__ID__", ID)
    hooks = r'''
    permissions = {},
    extensions = {
        on_permission_change = function(e)
            if e.key == "guild.build" and e.after then
                assert(e.reason == "guild opening" and e.actor == "lua:timer")
                print("extension change received")
            end
        end,
        context_providers = {region=function(player) return "hill" end}
    },
'''
    node.start(script + node.source(callback=hooks, backend=lobby.port, extra="changes_path = false,"))
    await eventually(node, "Lua methods verified")
    await eventually(node, "extension change received")
    assert node.command("perms")["groups"]["first"]["weight"] == 42


async def limits_and_sweep(node, lobby):
    settings = r'''
    permissions = {
        limits = {groups=2, user_nodes=2, group_nodes=2, parents=1, tracks=1,
                  contexts=1, compiled_entries=6, batch=1},
        sweep_interval_ms=1000, contexts={external={"region"}}
    },
    extensions = {
        groups={default={permissions={["static.read"]=true}}},
        on_permission_change = function(e)
            if e.actor == "system" and e.key == "timed" then
                assert(e.reason == "expired" and e.before.value and e.after == nil)
                print("expired grant observed")
            end
        end
    },
'''
    source = '''rift.command("ungranted", {permission="custom.missing",run=function() end})
rift.command("covered", {permission="static.read",run=function() end})
''' + node.source(callback=settings, backend=lobby.port, extra="changes_path = false,")
    source = source.replace("principals = {", '''principals = {
      {name="server.lobby", token_env="RIFT_BACKEND", control=true,
       publish={"rift.perms.>","rift.perms.hello","rift.perms.command"}},''')
    source = source.replace('admin = { listen =', 'web = { token_env="RIFT_ADMIN_TOKEN", listen =')
    node.check(source.replace("groups=2", "groups=65536"), True)
    node.check(source.replace("groups=2", "groups=65537"), False)
    node.check(source.replace("batch=1", "batch=0"), False)
    node.check(source.replace("sweep_interval_ms=1000", "sweep_interval_ms=999"), False)
    node.check(source.replace("contexts={external", "report_contexts={}, contexts={external"), False)
    node.config.write_text(source)
    warning = b"/ungranted has no active grant"
    for level in ("warn", "error"):
        check = subprocess.run([node.binary, "check", node.config], cwd=node.root, check=True, timeout=10,
                               capture_output=True, env={**node.env, "RIFT_LOG_LEVEL": level})
        assert (warning in check.stderr) == (level == "warn"), check.stderr
        assert b"/covered has no active grant" not in check.stderr
        assert b"custom.missing" not in check.stderr and node.env["RIFT_BACKEND"].encode() not in check.stderr
    node.env["RIFT_LOG_LEVEL"] = "info"
    node.start(source)
    assert warning in node.log.read_bytes()
    async with node.client("RIFT_BACKEND") as backend:
        hello = await service(backend, "rift.perms.hello", {"server": "lobby", "client_version": "test/1", "revision": 0})
        assert hello["limits"]["batch"] == 1 and hello["limits"]["groups"] == 2
        assert hello["limits"]["compiled_entries"] == 6 and hello["external_contexts"] == ["region"]
        await service(backend, "rift.perms.subject.batch", {"uuids": [ID, OTHER]}, ok=False)
        assert (await service(backend, "rift.perms.subject.batch", {"uuids": [ID]}))["subjects"][0]["uuid"] == ID
        args = ["user", OTHER, "meta", "setprefix", "3", '"Guild', 'Member"']
        await service(backend, "rift.perms.command", {"actor_uuid": OTHER, "args": args}, ok=False)
        reply = await service(backend, "rift.perms.command", {"args": args})
        assert reply["accepted"] and reply["component"] == {"color": "green", "text": reply["text"]}
        assert "Guild Member" in node.command(f"perms user {OTHER} info")
        args = ["user", OTHER, "meta", "setprefix", "3", "Second Role"]
        assert (await service(backend, "rift.perms.command", {"args": args}))["accepted"]
        assert "Second Role" in node.command(f"perms user {OTHER} info")
    assert node.command(f"perms check {ID} static.read").endswith(" = true")
    node.command("perms group first create 10")
    assert node.command("perms listgroups").splitlines()[0].startswith("first (weight 10)")
    findings = node.command("perms doctor")
    assert "nobody inherits group first" in findings
    assert "/ungranted needs custom.missing" in findings and "/covered" not in findings
    node.command("perms group second create", ok=False)
    node.command("perms track rank create")
    node.command("perms track other create", ok=False)
    node.command("perms track rank append first")
    node.command("perms group default permission set custom.* true")
    findings = node.command("perms doctor")
    assert "/ungranted" not in findings and "nobody inherits group first" not in findings
    node.command(f"perms user {ID} permission set keep true server=lobby region=hill", ok=False)
    node.command(f"perms user {ID} permission set keep true")
    node.command(f"perms user {ID} permission settemp timed true 3s")
    rev = api(node, "revision")["revision"]
    api(node, "apply", {"change": node_change("overflow"), "dry_run": True}, status=409)
    node.command(f"perms user {ID} permission set overflow true", ok=False)
    node.config.write_text(source.replace("user_nodes=2", "user_nodes=1"))
    node.command("reload", ok=False)
    assert api(node, "revision")["revision"] == rev
    assert node.command(f"perms check {ID} timed").endswith(" = true")
    await eventually(node, "expired grant observed")
    assert node.command(f"perms check {ID} timed").endswith(" = undefined")
    events = api(node, f"audit?since={rev}&actor=system")["events"]
    assert len(events) == 1 and events[0]["reason"] == "expired"
    assert events[0]["revision"] == rev + 1 and events[0]["changed"] == [ID]
    op, = events[0]["ops"]
    assert op["subject"] == TARGET and op["before"]["key"] == "timed" and op["after"] is None
    assert api(node, "apply", {"change": node_change("overflow")})["ops"] == 1


async def run(binary, wire_only=False):
    with closing(Backend("lobby")) as lobby, network(binary, ["solo"]) as (node,):
        source = configuration(node, lobby)
        node.check(source.replace('provide("region"', 'provide("Server"'), False)
        node.start(source)
        async with node.client("RIFT_BACKEND") as backend:
            login, login_tx = await subscribe(backend, UPDATE + "." + ID)
            with closing(Player(node.game, "Builder", 774)) as player:
                assert player.where() == "lobby"
                assert (await message(login, UPDATE + "." + ID))["uuid"] == ID
                login_tx.write_eof()
                await eventually(node, "provider ready")
                assert node.command("perms check Builder location.access").endswith(" = true")
                info = node.command("perms user Builder info")
                assert "region=hill region=park server=lobby" in info and "Groups default" in info
                second = await typed_edits(node, player)
                if not wire_only:
                    web_edits(node)
                    await reload_contexts(node, source)
        assert "permission callback recursed" not in node.log.read_text()
        node.stop()
        node.start(source)
        async with node.client("RIFT_BACKEND") as backend:
            rows = await pull(backend)
            assert rows[0] == (2, second), rows[:1]
            assert len({seq for seq, _ in rows}) == len(rows)
            assert node.command(f"perms check {ID} event.callback").endswith(" = true")
        if not wire_only:
            node.stop()
            await lua_objects(node, lobby)
            node.stop()
            await limits_and_sweep(node, lobby)
    print("ok: typed permission transactions, registration, updates, Lua and stream recovery")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--wire-only", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(args.binary.resolve(strict=True), args.wire_only))
