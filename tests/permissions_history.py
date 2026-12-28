#!/usr/bin/env python3
"""Exercise durable permissions on real file, memory and SQLite authorities."""
import argparse
import base64
import json
import os
import random
import secrets
import sqlite3
import subprocess
import time
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory

from permissions_gyr import lua, proxy
from proxy import Backend, Player, offline


def config(path, kind, port=29666, rules=None):
    data = {
        "listeners": {"local": "127.0.0.1:0"},
        "backends": {"test": f"127.0.0.1:{port}"},
        "routes": {"local": "test"},
        "web": {"listen": "127.0.0.1:0", "token_env": "RIFT_WEB_TOKEN"},
        "permissions": dict(rules or {}),
    }
    if kind == "file":
        data["permissions"]["file"] = "policy.json"
    if kind == "sqlite":
        data["database"] = {"backend": "sqlite", "file": "state.sqlite3"}
    path.write_text("return " + lua(data))


def api(client, path, body=None, status=200):
    with closing(HTTPConnection("127.0.0.1", client.port, timeout=20)) as connection:
        data = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json", "Authorization": "Bearer " + client.token}
        connection.request("GET" if data is None else "POST", "/api/perms/" + path, data, headers)
        response = connection.getresponse()
        value = json.loads(response.read())
        assert response.status == status, (path, response.status, str(value)[:500])
        return value


def audit(client, query="since=0&limit=1000"):
    return api(client, "audit?" + query)


def batch(client, value):
    changes = [
        {"op": "set_node", "subject": {"user": f"Member{i}"},
         "node": {"kind": "permission", "key": f"batch.node.{i}", "value": value}}
        for i in range(200)
    ]
    reply = api(client, "apply", {
        "change": {"op": "batch", "changes": changes},
        "reason": "first page\twith newlines\n✓",
    })
    assert reply["ops"] == len(changes), reply


def sql_pages(binary, path, db):
    """Cross page boundaries, then simulate death before publishing the new cursor."""
    rng = random.Random(421)
    with proxy(binary, path) as client:
        start = audit(client)["revision"]
        for n in range(6):
            changes = [
                {"op": "set_node", "subject": {"group": "team"},
                 "node": {"kind": "meta", "key": f"flag.{i}",
                          "value": base64.b64encode(rng.randbytes(180)).decode()}}
                for i in range(200)
            ]
            result = api(client, "apply", {"change": {"op": "batch", "changes": changes}})
            assert result["revision"] == start + n + 1 and result["ops"] == 200
        before = audit(client)
    with closing(sqlite3.connect(db)) as sql:
        assert sql.execute("SELECT COUNT(*) FROM rift_state WHERE format=3").fetchone()[0] > 1
        prior, = sql.execute("SELECT payload FROM rift_state WHERE slot=2").fetchone()
    with proxy(binary, path) as client:
        assert audit(client) == before
        batch(client, True)
    with closing(sqlite3.connect(db)) as sql:
        sql.execute("UPDATE rift_state SET payload=? WHERE slot=2", (prior,))
        sql.commit()
    with proxy(binary, path) as client:
        assert audit(client) == before
        assert client.run("check Member0 batch.node.0").endswith(" = false")
        changes[-1]["node"]["value"] = "replacement"
        api(client, "apply", {"change": {"op": "batch", "changes": changes}})
        batch(client, True)
        after = audit(client)
        assert after["events"][:-2] == before["events"]
        assert after["events"][-2]["ops"][0]["after"]["value"] == "replacement"
    return after


def archive(binary, kind):
    with TemporaryDirectory() as root:
        path = Path(root) / "rift.lua"
        config(path, kind)
        with proxy(binary, path) as client:
            start = api(client, "revision")["revision"]
            client.run("group team create")
            for n in range(1, 132):
                client.run(f"group team setweight {n}")
            batch(client, True)
            batch(client, False)
            client.run("group team setweight 555")
            before = audit(client)
            events = before["events"]
            assert before["revision"] == start + 135, before["revision"]
            assert [e["revision"] for e in events] == list(range(start + 1, start + 136))
            for event in events[-3:-1]:
                assert len(event["ops"]) == 200 and not event.get("ops_truncated")
                assert len(event["changed"]) == 200 and not event.get("subjects_truncated")
                assert event["reason"].endswith("\n✓")
            assert all(op["before"] is None and op["after"]["value"] for op in events[-3]["ops"])
            assert all(op["before"]["value"] and not op["after"]["value"] for op in events[-2]["ops"])
            assert audit(client, "limit=5")["events"] == events[-5:]
            assert audit(client, f"since={start + 126}&limit=6")["events"] == events[126:132]
            assert audit(client, "subject=user%3AMember199&limit=5")["events"] == events[-3:-1]
            assert audit(client, "subject=group%3Ateam&since=0&limit=2")["events"] == events[:2]
            assert audit(client, "actor=operator%3Aweb&limit=2")["events"] == events[-2:]
            assert len(client.run("log --limit 1000").splitlines()) == 135
            assert client.run("log --since 0 --limit 1").startswith(f"#{start + 1} ")
            assert len(client.run("log --subject Member199").splitlines()) == 2
            client.request("reload")
            assert audit(client) == before
            if kind == "memory":
                for n in range(900):
                    client.run(f"group team setweight {n + 1000}")
                first = audit(client)["events"]
                assert len(first) == 1000 and first[:len(events)] == events
                rest = audit(client, f"since={first[-1]['revision']}")["events"]
                assert len(rest) == 35 and rest[-1]["revision"] == start + 1035
                assert audit(client, "limit=1000")["events"] == first[35:] + rest
        if kind == "memory":
            return
        with proxy(binary, path) as client:
            assert audit(client) == before
            client.run("group team setweight 556")
            assert audit(client)["events"][:-1] == events
        if kind == "sqlite":
            db = path.with_name("state.sqlite3")
            expected = sql_pages(binary, path, db)
            env = dict(os.environ, RIFT_WEB_TOKEN=secrets.token_urlsafe(32))
            copy = path.with_name("backup.sqlite3")
            subprocess.run([binary, "database", "copy", "--to", copy, path], env=env, check=True, timeout=30)
            # A damaged old frame must not overwrite a known-good backup,
            # even when the most recent page still decodes correctly.
            with closing(sqlite3.connect(db)) as sql:
                page, = sql.execute("SELECT payload FROM rift_state WHERE slot=4194308").fetchone()
                sql.execute("UPDATE rift_state SET payload=? WHERE slot=4194308", ("0\nAAAA" + page[6:],))
                sql.commit()
            prior = copy.read_bytes()
            failed = subprocess.run([binary, "database", "copy", "--to", copy, "--replace", path],
                                    env=env, capture_output=True, timeout=30, check=False)
            assert failed.returncode == 1 and b"permission store" in failed.stderr, failed.stderr
            assert copy.read_bytes() == prior
            path.write_text(path.read_text().replace(db.name, copy.name))
            with proxy(binary, path) as client:
                assert audit(client) == expected
        else:
            journal = path.with_name("policy.json.audit")
            if os.name == "posix":
                assert journal.stat().st_mode & 0o077 == 0
            # A crash can leave an uncommitted suffix. It must not be
            # visible and the next archive append must replace it.
            with journal.open("ab") as stream:
                stream.write(b"partial frame")
            with proxy(binary, path) as client:
                assert audit(client)["events"][:-1] == events
                batch(client, True)
                saved = audit(client)
            with proxy(binary, path) as client:
                assert audit(client) == saved


def reloads_and_users(binary, kind):
    with TemporaryDirectory() as root, closing(Backend("test")) as backend:
        path = Path(root) / "rift.lua"
        config(path, kind, backend.port)
        name = "Alicia"
        uid = offline(name).hex
        with proxy(binary, path) as client:
            before = audit(client)
            with closing(Player(client.listener, name, 774)) as player:
                assert player.where() == "test"
            deadline = time.monotonic() + 5
            while api(client, "users?q=Alicia")["users"][0]["online"]:
                assert time.monotonic() < deadline
                time.sleep(0.01)
            assert audit(client) == before
        with proxy(binary, path) as client:
            assert audit(client) == before
            user, = api(client, "users?q=ali")["users"]
            assert user == {"name": name, "uuid": uid, "online": False, "groups": []}
            assert name in client.run("user alicia info")
            client.run("user ALICIA permission set hero.fly")
            assert client.run(f"check {uid} hero.fly").endswith(" = true")
            body = {"change": {"op": "set_node", "subject": {"user": "Alicia"},
                               "node": {"kind": "permission", "key": "hero.run", "value": True}}}
            assert api(client, "apply", body)["changed_users"] == [uid]
            rules = {"groups": {"team": {"permissions": {"staff.say": True}}}}
            config(path, kind, backend.port, rules)
            client.request("reload")
            rules["groups"]["team"]["permissions"]["staff.say"] = False
            config(path, kind, backend.port, rules)
            client.request("reload")
            changed = audit(client)
            assert [row["actor"] for row in changed["events"][-2:]] == ["system", "system"]
            edit, = changed["events"][-1]["ops"]
            assert edit["before"]["value"] and not edit["after"]["value"]
            client.request("reload")
            assert audit(client) == changed
        with proxy(binary, path) as client:
            assert audit(client) == changed
            assert client.run(f"check {uid} hero.run").endswith(" = true")
            client.run("user Alicia parent add team")
            config(path, kind, backend.port)
            client.request("reload")
            assert client.run(f"check {uid} group.team").endswith(" = true")
            assert client.run("check Alicia staff.say").endswith(" = undefined")
            removed = audit(client)
        with proxy(binary, path) as client:
            assert audit(client) == removed
            assert client.run("check Alicia group.team").endswith(" = true")


def rollback(binary):
    with TemporaryDirectory() as root:
        path = Path(root) / "rift.lua"
        journal = Path(root) / "policy.json.audit"
        config(path, "file")
        with proxy(binary, path) as client:
            client.run("group team create")
            before = audit(client)
            journal.mkdir()
            grants = {f"node.{i}": True for i in range(200)}
            config(path, "file", rules={"groups": {"team": {"permissions": grants}}})
            client.request("reload", success=False)
            assert audit(client) == before
            assert client.run("group team permission check node.199").endswith(" = undefined")
            journal.rmdir()
            client.request("reload")
            after = audit(client)
            assert after["revision"] == before["revision"] + 1
            assert len(after["events"][-1]["ops"]) >= len(grants)
        with proxy(binary, path) as client:
            assert audit(client) == after
            missing = journal.with_name("missing")
            journal.rename(missing)
            client.run("user Bob permission set invisible", success=False)
            api(client, "audit?since=0", status=503)
            missing.rename(journal)
            assert audit(client) == after
            assert client.run("check Bob invisible").endswith(" = undefined")


def directory_migration(binary):
    with TemporaryDirectory() as root, closing(Backend("test")) as backend:
        path = Path(root) / "rift.lua"
        config(path, "sqlite", backend.port)
        with proxy(binary, path) as client:
            for name in ("Morgan", "Alicia"):
                with closing(Player(client.listener, name, 774)) as player:
                    assert player.where() == "test"
                deadline = time.monotonic() + 5
                while client.request("directory " + name)["player"]["online"]:
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
        # Older stores had directory rows but no permission identities.
        db = path.with_name("state.sqlite3")
        with closing(sqlite3.connect(db)) as sql:
            sql.execute("DELETE FROM rift_state WHERE slot=2")
            sql.commit()
        uid = offline("Alicia").hex
        with proxy(binary, path) as client:
            client.run("user morgan permission set legacy.name")
            assert client.run(f"check {offline('Morgan')} legacy.name").endswith(" = true")
            client.run(f"user {uid} permission set legacy.uuid")
            assert client.run("check Alicia legacy.uuid").endswith(" = true")
            assert api(client, "users?q=Alicia")["users"][0]["uuid"] == uid
            before = audit(client)
        # A previous UUID-only grant may also lack its known directory
        # name. The first successful edit must persist even a no-op repair.
        with closing(sqlite3.connect(db)) as sql:
            data, = sql.execute("SELECT payload FROM rift_state WHERE slot=2").fetchone()
            policy = json.loads(data)
            for user in policy["users"].values():
                user["name"] = ""
            sql.execute("UPDATE rift_state SET payload=? WHERE slot=2", (json.dumps(policy),))
            sql.commit()
        with proxy(binary, path) as client:
            assert client.run("user Morgan permission set legacy.name") == "No changes."
            change = {"op": "set_node", "subject": {"user": uid},
                      "node": {"kind": "permission", "key": "legacy.uuid", "value": True}}
            api(client, "apply", {"change": change, "dry_run": True})
            assert not api(client, "users?q=Alicia")["users"]
            result = api(client, "apply", {"change": change})
            assert result["ops"] == 0 and not result["changed"]
            assert audit(client) == before
        with proxy(binary, path) as client:
            assert audit(client) == before
            assert client.run("check Morgan legacy.name").endswith(" = true")
            assert client.run("check Alicia legacy.uuid").endswith(" = true")
            client.run("bulk users subject user:Alicia delete")
            assert client.run(f"check {uid} legacy.uuid").endswith(" = undefined")


def group_migration(binary):
    with TemporaryDirectory() as root:
        path = Path(root) / "rift.lua"
        config(path, "file", rules={"groups": {"team": {"permissions": {"team.chat": True}}}})
        with proxy(binary, path) as client:
            client.run("user Alicia parent add team")
        store = path.with_name("policy.json")
        policy = json.loads(store.read_text())
        del policy["groups"]["team"]
        store.write_text(json.dumps(policy))
        with proxy(binary, path) as client:
            assert client.run("check Alicia team.chat").endswith(" = true")
            config(path, "file")
            client.request("reload")
            assert client.run("check Alicia group.team").endswith(" = true")
            assert client.run("check Alicia team.chat").endswith(" = undefined")
        with proxy(binary, path) as client:
            assert client.run("check Alicia group.team").endswith(" = true")


def configured_aliases(binary, kind):
    with TemporaryDirectory() as root, closing(Backend("test")) as backend:
        path = Path(root) / "rift.lua"
        uid = offline("Alicia").hex
        rules = {"users": {"Alicia": {"permissions": {"by.name": True}},
                           uid: {"permissions": {"by.uuid": True}}}}
        config(path, kind, backend.port, rules)
        with proxy(binary, path) as client:
            with closing(Player(client.listener, "Alicia", 774)) as player:
                assert player.where() == "test"
                assert client.run("check Alicia by.uuid").endswith(" = true")
                assert client.run(f"check {uid} by.name").endswith(" = true")
            joined = audit(client)
            client.request("reload")
            assert audit(client) == joined
        with proxy(binary, path) as client:
            assert audit(client) == joined
            for left, right in (
                ({"permissions": {"node": True}}, {"permissions": {"NODE": False}}),
                ({"inherits": {"staff": True}}, {"inherits": {"staff": False}}),
                ({"primary_group": "staff"}, {"primary_group": "team"}),
            ):
                conflict = {"groups": {"staff": {}, "team": {}}, "users": {"Alicia": left, uid: right}}
                config(path, kind, backend.port, conflict)
                client.request("reload", success=False)
                assert audit(client) == joined
            config(path, kind, backend.port, rules)
            client.request("reload")
            assert client.run("check Alicia by.uuid").endswith(" = true")
            assert client.run(f"check {uid} by.name").endswith(" = true")
            assert audit(client) == joined


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    binary = parser.parse_args().binary.resolve()
    for kind in ("memory", "file", "sqlite"):
        archive(binary, kind)
        print(f"Passed {kind} history, pagination, filters and full before/after events.")
        if kind != "memory":
            reloads_and_users(binary, kind)
            configured_aliases(binary, kind)
            print(f"Passed {kind} offline UUID binding, alias conflicts, reload audit and restart.")
    rollback(binary)
    print("Passed failed archive publication and clean retry.")
    directory_migration(binary)
    group_migration(binary)
    print("Passed legacy directory and group membership migration.")


if __name__ == "__main__":
    main()
