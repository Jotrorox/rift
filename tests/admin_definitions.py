#!/usr/bin/env python3
"""Edit scoped parts of an evaluated Lua program through the live admin API."""
import argparse
import json
from pathlib import Path
import tempfile

from admin_gyr import OBSERVER, WEB, configuration, digest, run
from managed_gyr import command, free_range


def check(binary, root):
    root.mkdir()
    (root / "assets").mkdir()
    first = free_range(2)
    program = """-- user comments and Lua must survive each deployment
local part = 'Exam'
rift.config.templates.base = {directory='assets'}
rift.on('login',function(player) return player.name ~= 'Blocked' end)
"""
    source = program + configuration().replace("return {", f"""return {{
  service_groups={{arena={{port_range={{{first},{first+1}}},template='base',instances=1,
    autostart=false,{command()}}}}},
  server_list={{motd=part..'ple',sample={{'One','Two'}},hosts={{['play.test']={{motd='Play'}}}}}},""")
    with run(binary, root, source) as p:
        def get():
            return p.http("/api/definitions")

        initial = get()
        assert initial["revision"] == digest(source) and initial["server_list"]["motd"] == "Example", initial
        assert initial["templates"]["base"] == {"directory": "assets"}
        assert initial["service_groups"]["arena"]["port_range"] == [first, first + 1]
        assert initial["tab_list"] is None
        p.http("/api/definitions", OBSERVER, expected=403)
        p.http("/api/definitions", None, expected=401)

        def edit(key, data, status=200, *, token=WEB, method="PUT", revision=None, header=False):
            path = "/api/definitions/" + key
            rev = revision if revision is not None else get()["revision"]
            fields = {"definition": data}
            if not header:
                fields["revision"] = rev
            reply = p.http(path, token, method=method, body=json.dumps(fields),
                           headers={"If-Match": f'"{rev}"'} if header else {}, expected=status)
            if status == 200:
                assert reply["applied"] == (method == "PUT")
                if method == "PUT":
                    assert get()["revision"] == reply["revision"] == digest(p.path.read_text())
            return reply

        edit("tab_list", {}, token=OBSERVER, status=403)
        edit("templates/hidden", {"directory": "x"*9000}, token=OBSERVER, status=403)
        edit("tab_list", {"unknown": "invalid"}, 400)
        edit("templates/a/b", {}, 400)
        edit("templates", {}, 400)
        edit("templates/-bad", {}, 400)
        edit("web", {}, 400)
        edit("server_list", "a", 400)
        edit("server_list", {"sample": [None]}, 400)
        edit("service_groups/bad", {"port_range": [1]}, 400)
        edit("templates/demo", {"directory": "assets"}, method="POST")
        assert p.path.read_text() == source and get() == initial
        value = {"header": '中文\n29 " \\ ; return false --', "footer": {"mini": "<red>Welcome"}}
        edit("tab_list", value, header=True)
        assert get()["tab_list"] == value
        edit("templates/demo", {}, 412, revision=initial["revision"])
        edit("templates/demo", {"directory": "assets", "accept_eula": False})
        assert set(get()["templates"]) == {"base", "demo"}
        group = initial["service_groups"]["arena"] | {"stop_timeout_ms": 600}
        edit("service_groups/arena", group)
        assert get()["service_groups"]["arena"] == group
        for i in range(3):
            display = initial["server_list"] | {"motd": f"Live {i}", "max_players": 120}
            edit("server_list", display)
            assert get()["server_list"] == display
            assert get()["tab_list"] == value
        edit("templates/demo", None)
        assert get()["templates"] == initial["templates"]
        edited = p.path.read_text()
        assert edited.count(source) == 1 and edited.count("Rift structured definitions") == 1
        assert edited.count("__rift_operator_config.server_list =") == 1
        assert "Live 0" not in edited and "Live 1" not in edited
        assert edited.count("rift.on(") == 1
        # A manual edit must neither be silently lost nor cause a new wrapper.
        p.path.write_text(edited + "-- manual draft\n")
        p.http("/api/definitions", expected=409)
        edit("tab_list", None, 412, revision=digest(edited))
        p.path.write_text(edited)
        changed = edited.replace("Live 2", "User edit")
        p.save(changed, digest(edited))
        edit("server_list", None, 409)
        assert p.path.read_text() == changed
        p.http("/api/config/rollback", method="POST", body=digest(source),
               headers={"If-Match": f'"{digest(changed)}"'})
        assert p.path.read_text() == source and get() == initial
        assert "User edit" not in json.dumps(p.http("/api/audit"))
    print("ok: typed definitions, previews, revision conflicts, retained Lua, literal escaping and rollback")


def no_return(binary, root):
    root.mkdir()
    source = configuration().replace("return {", "local config = {")
    source += "for k, v in pairs(config) do rift.config[k] = v end\n"
    with run(binary, root, source) as p:
        for i in range(2):
            revision = p.http("/api/definitions")["revision"]
            data = {"motd": f"Game {i}"}
            body = json.dumps({"definition": data, "revision": revision})
            p.http("/api/definitions/server_list", method="PUT", body=body)
            assert p.http("/api/definitions")["server_list"] == data
        assert p.path.read_text().count(source) == 1
    print("ok: edits to rift.config without a returned table")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as work:
        check(args.binary.resolve(), Path(work) / "returned")
        no_return(args.binary.resolve(), Path(work) / "globals")
