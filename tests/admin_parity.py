"""Public status, operator grants and authenticated web extensions."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from unittest.mock import patch
from xml.etree import ElementTree

from admin_gyr import (
    ADMIN, EXECUTOR, HTTP, OBSERVER, ROTATED, SUPERVISOR, VARIABLES, WEB,
    configuration, digest, run,
)

USER = "00000000-0000-0000-0000-000000000001"
LONG_TYPE = "application/".ljust(256, "a")
SITE = '''exposure="public", backends = {lobby = "Survival <1>", games=false},
    cors={"https://example.com", "http://localhost:3001", "HTTPS://[::1]:8900"},
    ui={title="Example & Co", notice="Maintenance <Sunday>", accent="#ff6a00",
        refresh_ms=10000, panels={summary=true, backends=true, listeners=true, metrics=true},
        links={{label="Discord", href="https://discord.gg/example"}, {label="Rules", href="/rules"}}}'''
HOOK = r'''
  on_http = function(req)
    if req.path == "/ext/echo" then
      assert(req.headers.authorization == nil and req.headers.cookie == nil and req.headers["proxy-authorization"] == nil)
      assert(req.headers["x-echo"] == "ok" and type(req.context.version) == "string")
      assert(type(req.context.metrics.active) == "number" and type(req.context.listeners[1].address) == "string")
      assert(#req.context.backends == 2 and type(req.context.backends[1].players) == "number")
      assert(req.context.backends[1].address ~= nil)
      local lobby = req.context.backends[1].name == "lobby" and req.context.backends[1] or req.context.backends[2]
      assert(lobby.version == "1.21.11" and lobby.display == "Survival <1>")
      assert(req.context.operator.permissions == nil and req.context.operator.groups == nil)
      req.context.operator.name = "changed"
      return {status=201, content_type="text/plain", body=req.method.."|"..req.query.."|"..req.body}
    elseif req.path == "/ext/who" then
      local a = req.context.operator
      return {body=a.name .. "|" .. (a.permissions and table.concat(a.permissions, ",") or "all")}
    elseif req.path == "/ext/html" then
      return {body="<p>Hi</p>", content_type="text/html; charset=utf-8"}
    elseif req.path == "/ext/type" then return {body="ok", content_type=req.body}
    elseif req.path == "/ext/method" then return {body=req.method}
    elseif req.path == "/ext/large" then return {body=req.body}
    elseif req.path == "/ext/empty" then return {status=204,body=""}
    elseif req.path == "/ext/empty-bad" then return {status=304,body="no"}
    elseif req.path == "/ext/invalid" then return {status=202}
    elseif req.path == "/ext/badheader" then return {content_type="text/html\r\nSet-Cookie: x=1",body="no"}
    elseif req.path == "/ext/huge" then return {body=string.rep("x",262145)}
    elseif req.path == "/ext/throw" then error("private handler detail")
    elseif req.path == "/ext/loop" then while true do end
    end
  end,
'''


def source():
    conf = configuration().replace('metrics = true', SITE)
    conf = conf.replace('lobby = "127.0.0.1:25566"', 'lobby = {address="127.0.0.1:25566", version="1.21.11"}')
    conf = conf.replace('  status = {', HOOK + '  status = {')
    return conf.replace('operators = { viewer', '''operators = {
        perms = { token_env = "RIFT_VIEWER_NEXT", permissions={"perms"} },
        editor = { token_env = "RIFT_EXECUTOR", permissions={"config"} },
        deployer = { token_env = "RIFT_SUPERVISOR", permissions={"deploy"} },
        extension = { token_env = "RIFT_HTTP", permissions={"read","extensions"} },
        viewer''')


def fetch(proxy, method, path, *, service="status", fields=None, body=None, expected=200):
    with closing(http.client.HTTPConnection("127.0.0.1", proxy.ports[service], timeout=6)) as c:
        c.request(method, path, headers=fields or {}, body=body)
        response = c.getresponse()
        data = response.read()
        assert response.status == expected, (method, path, response.status, data[:256])
        return response.headers, data


def site(proxy):
    def status(route):
        return proxy.http(route, None, service="status")

    data = status("/status")
    assert data["backends_total"] == data["backends_available"] == 1
    assert data["players_online"] == data["players"] == 0
    assert data["exposure"] == "public" and data["services"]["status"]["metrics"] is False
    assert not ({"listeners", "revision", "version", "metrics", "http_hook"} & data.keys())
    assert len(data["backends"]) == 1
    row = data["backends"][0]
    assert row["name"] == "lobby" and row["display"] == "Survival <1>" and row["players"] == 0
    assert row["version"] == "1.21.11"
    assert "127.0.0.1" not in json.dumps(data) and "games" not in json.dumps(data)
    assert data["page"]["panels"] == {"summary": True, "backends": True, "listeners": False, "metrics": False}
    assert data["page"]["links"][1] == {"label": "Rules", "href": "/rules"}
    assert data["page"]["refresh_ms"] == 10000 and data["page"]["accent"] == "#ff6a00"
    page = status("/")
    assert "<title>Network status · Example &amp; Co</title>" in page and "{{" not in page
    assert ">Maintenance &lt;Sunday&gt;</div>" in page
    badge = ElementTree.fromstring(status("/badge.svg"))
    assert "Example & Co: 0 online" in badge.attrib["aria-label"]
    proxy.http("/metrics", None, service="status", expected=404)
    assert len(proxy.http("/api/status")["backends"]) == 2
    for origin in ("https://example.com", "http://localhost:3001", "https://[::1]:8900", "https://example.com.evil"):
        for method in ("GET", "HEAD", "OPTIONS"):
            headers, data = fetch(proxy, method, "/status", fields={"Origin": origin},
                                  expected=204 if method == "OPTIONS" else 200)
            assert headers["Vary"] == "Origin" and "Access-Control-Allow-Credentials" not in headers
            assert headers["Access-Control-Allow-Origin"] == (None if origin.endswith(".evil") else origin)
            if method == "OPTIONS":
                assert not data and "Content-Length" not in headers
                if not origin.endswith(".evil"):
                    assert headers["Access-Control-Allow-Methods"] == "GET, HEAD"
    with closing(http.client.HTTPConnection("127.0.0.1", proxy.ports["status"], timeout=4)) as c:
        c.putrequest("GET", "/status")
        c.putheader("Origin", "https://example.com")
        c.putheader("Origin", "http://localhost:3001")
        c.endheaders()
        response = c.getresponse()
        assert response.status == 200 and not response.getheader("Access-Control-Allow-Origin")
        response.read()
    for path in ("/", "/badge.svg", "/ready"):
        headers, _ = fetch(proxy, "GET", path, fields={"Origin": "https://example.com"})
        assert "Access-Control-Allow-Origin" not in headers
    headers, _ = fetch(proxy, "GET", "/api/status", service="web",
                       fields={"Origin": "https://example.com", "Authorization": "Bearer " + WEB}, expected=403)
    assert "Access-Control-Allow-Origin" not in headers


def roles(proxy):
    proxy.http("/api/perms", OBSERVER, expected=403)
    proxy.http("/api/perms/registered", OBSERVER, expected=403)
    assert "default" in proxy.http("/api/perms", ROTATED)["groups"]
    assert proxy.command("perms listgroups", ROTATED)["ok"]
    proxy.command("perms group denied create", ROTATED, 403)
    proxy.command("perms sync", ROTATED, 403)
    proxy.command("perms export example.json", ROTATED, 403)
    bulk = "perms bulk users kind permission source store key build.% set-context server=studio permanent"
    assert json.loads(proxy.command(bulk + " --dry-run", ROTATED)["message"])["dry_run"]
    proxy.command(bulk, ROTATED, 403)
    proxy.http("/api/perms/sync", ROTATED, method="POST", expected=403)
    proxy.http("/api/perms/import", ROTATED, method="POST", body="x" * 8193, expected=403)
    payload = json.dumps({"change": {"op": "create_group", "name": "staff"}})
    proxy.http("/api/perms/apply", ROTATED, method="POST", body=payload, expected=403)
    assert proxy.http("/api/perms/apply", EXECUTOR, method="POST", body=payload)["ops"] == 1
    assert proxy.command("perms group second create", EXECUTOR)["ok"]
    for token in (ROTATED, EXECUTOR):
        assert "staff" in proxy.http("/api/perms", token)["groups"]
        trace = json.dumps({"user": USER, "node": "group.staff"})
        assert "winner" in proxy.http("/api/perms/trace", token, method="POST", body=trace)
    assert "state" in proxy.http("/api/cluster", OBSERVER)
    assert "state" in proxy.command("cluster status", OBSERVER)
    proxy.http("/api/cluster/players", OBSERVER, expected=403)
    proxy.command("cluster members", OBSERVER, 403)
    proxy.command("cluster drain alpha", OBSERVER, 403)
    rev = digest(proxy.path.read_text())
    proxy.http("/api/config", SUPERVISOR, expected=403)
    proxy.http("/api/history", OBSERVER, expected=403)
    assert proxy.save(proxy.source + "-- history\n", rev)["applied"]
    rows = proxy.http("/api/history", SUPERVISOR)["revisions"]
    assert rows and "source" not in rows[0]
    proxy.http("/api/history/" + rev, SUPERVISOR, expected=403)
    for token in (SUPERVISOR, EXECUTOR):
        proxy.http("/api/config/rollback", token, method="POST", body=rev, expected=403)


def extension(proxy):
    proxy.http("/ext/echo", None, expected=401)
    proxy.http("/ext/echo", OBSERVER, expected=403)
    proxy.http("/ext/echo", ADMIN, service="admin", expected=404)
    proxy.http("/ext/echo", None, service="status", expected=404)
    proxy.http("/ext/echo", WEB, headers={"Origin": "https://other.invalid"}, expected=403)
    proxy.http("/ext/echo", OBSERVER, method="POST", body="x" * 32769, expected=403)
    proxy.http("/ext/echo", WEB, method="POST", body=b"\xff", expected=400)
    proxy.http("/ext/echo", WEB, method="POST", body="x" * 262145, expected=413)
    headers = {"X-Echo": "ok", "Cookie": "private=value", "Proxy-Authorization": "secret"}
    data = proxy.http("/ext/echo?a=1%26b", WEB, method="POST", body="héllo", headers=headers, expected=201)
    assert data == "POST|a=1%26b|héllo"
    for method in ("GET", "PUT", "DELETE", "OPTIONS", "PATCH", "REPORT"):
        assert proxy.http("/ext/method", WEB, method=method) == method
    assert proxy.http("/ext/method", WEB, method="HEAD") == 4
    assert proxy.http("/ext/who", HTTP) == "extension|extensions,read"
    assert proxy.http("/ext/who", WEB) == "web|all"
    headers, data = fetch(proxy, "GET", "/ext/html", service="web", fields={"Authorization": "Bearer " + WEB})
    assert data == b"<p>Hi</p>" and headers["Content-Type"] == "text/html; charset=utf-8"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    headers, data = fetch(proxy, "POST", "/ext/type", service="web", body=LONG_TYPE,
                          fields={"Authorization": "Bearer " + WEB})
    assert headers["Content-Type"] == LONG_TYPE and data == b"ok"
    proxy.http("/ext/type", method="POST", body=LONG_TYPE + "a", expected=500)
    proxy.http("/ext/missing", WEB, expected=404)
    proxy.http("/ext/empty", WEB, expected=204)
    for path in ("invalid", "empty-bad", "badheader", "huge", "throw", "loop"):
        reply = proxy.http("/ext/" + path, WEB, expected=500)
        assert "private handler detail" not in reply
    assert proxy.http("/api/access")["name"] == "web"
    def echo(char):
        body = char * 262144
        assert proxy.http("/ext/large", method="PUT", body=body) == body
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(echo, "abc"))
    audit = json.dumps(proxy.http("/api/audit"))
    assert "private=value" not in audit and WEB not in audit and "a=1%26b" not in audit


def reload(proxy):
    previous = proxy.path.read_text()
    invalid = previous.replace('href="/rules"', 'href="//host.invalid"')
    proxy.path.write_text(invalid)
    proxy.command("reload", expected=400)
    site(proxy)
    revised = previous.replace('exposure="public"', 'exposure="operator"').replace("Example & Co", "New title")
    revised = revised.replace('cors={"https://example.com", "http://localhost:3001", "HTTPS://[::1]:8900"}', 'cors="*"')
    proxy.path.write_text(revised)
    assert proxy.command("reload")["ok"]
    status = proxy.http("/status", None, service="status")
    assert status["http_hook"] and status["services"]["web"]["api"]
    assert status["services"]["status"]["exposure"] == "operator"
    assert status["listeners"][0]["address"].startswith("127.0.0.1:")
    assert status["backends"][0]["address"].startswith("127.0.0.1:")
    assert status["metrics"]["active"] >= 0 and status["page"]["title"] == "New title"
    headers, _ = fetch(proxy, "GET", "/status", fields={"Origin": "https://example.org"})
    assert headers["Access-Control-Allow-Origin"] == "*"
    proxy.path.write_text(revised.replace("  web = {", "  web = { api=false,"))
    assert proxy.command("reload")["ok"]
    assert proxy.http("/ext/who", HTTP) == "extension|extensions,read"
    for path in ("/api/access", "/api/status", "/api/perms/registered", "/api/files/any"):
        proxy.http(path, None, expected=404)
    proxy.http("/api/config", None, method="PUT", body="x" * 8193, expected=404)
    assert proxy.http("/api/status", ADMIN, service="admin")["generation"] >= 3


def has_luajit(binary):
    return binary.with_name("rift-luajit" + binary.suffix).is_file() or bool(os.getenv("RIFT_LUAJIT"))


def http_plugins(root, with_jit):
    root.mkdir()
    shutil.copy(Path(__file__).resolve().parents[1] / "components/tests/guard.wasm", root)
    entries = ['guard = {path="guard.wasm", config_json="{}", http=true}']
    if with_jit:
        for name in ("first", "second"):
            directory = root / "plugins" / name
            directory.mkdir(parents=True)
            (directory / "init.lua").write_text(r'''
rift.on("http", function(req)
    if req.path == "/ext" and req.actor == "deployer" then
        assert(not req.headers or not next(req.headers))
        assert(not req.context or not req.context.operator)
        return req.actor .. "|" .. req.plugin
    end
    local c = req.context
    assert(c.actor == req.actor and c.plugin == req.plugin and c.operator.name == req.actor)
    assert(c.players == 0 and c.metrics.active == 0 and #c.backends == 2 and c.services.web.enabled)
    if req.path == "/ext/order" then return req.plugin end
    if req.path == "/ext/stop" then
        if req.plugin == "first" then return {status=404, body="handled"} end
        return "unexpected fallback"
    end
    if req.path == "/ext" and req.plugin == "second" then
        assert(req.actor == "extension" and table.concat(c.operator.permissions, ",") == "extensions,read")
        assert(req.headers["x-echo"] == "ok" and not req.headers.authorization and not req.headers.cookie)
        assert(not req.headers["set-cookie"] and not req.headers["proxy-authorization"])
        return req.method .. "|" .. req.query .. "|" .. req.body
    end
    if req.path == "/ext/large" then
        return {status=202, content_type="text/html; charset=utf-8", body=req.body}
    end
    if req.path == "/ext/type" then return {status=302, content_type=req.body, body="moved"} end
    if req.path == "/ext/invalid-utf8" then return string.char(255) end
    if req.path == "/ext/oversize" then return string.rep("x", 262145) end
    if req.path == "/ext/fault" then
        if req.plugin == "first" then error("private guest detail") end
        return "unexpected fallback"
    end
    c.operator.name = "changed"
    req.headers["x-echo"] = "changed"
    return nil
end)
''')
            entries.append(f'{name} = {{path="plugins/{name}/init.lua", trusted=true, http=true}}')
    conf = source().replace('permissions={"deploy"}', 'permissions={"http"}')
    return conf.replace(HOOK, "  components = {" + ", ".join(entries) + "},\n")


def web_payloads(proxy, with_jit):
    payload = ("☃" * 87381 + "!").encode()
    assert len(payload) == 262144
    auth = {"Authorization": "Bearer " + HTTP}
    echoes = [("/ext/wasm/echo", "text/html")]
    if with_jit:
        echoes.append(("/ext/large", "text/html; charset=utf-8"))
    for route, mime in echoes:
        fields, data = fetch(proxy, "PATCH", route, service="web", body=payload, fields=auth, expected=202)
        assert data == payload and fields["Content-Type"] == mime
        assert "frame-ancestors 'none'" in fields["Content-Security-Policy"]
        proxy.http(route, HTTP, method="PUT", body=payload + b"x", expected=413)
        proxy.http(route, HTTP, method="PUT", body=b"\xff", expected=400)

    def echo(index):
        route, _ = echoes[index % len(echoes)]
        data = str(index) * 65536
        assert proxy.http(route, HTTP, method="POST", body=data, expected=202) == data

    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(echo, range(6)))
    if with_jit:
        fields, data = fetch(proxy, "POST", "/ext/type", service="web", body=LONG_TYPE, fields=auth, expected=302)
        assert fields["Content-Type"] == LONG_TYPE and data == b"moved"
        for invalid in (LONG_TYPE + "a", "text/plain\r\nSet-Cookie: x=1"):
            fields, _ = fetch(proxy, "POST", "/ext/type", service="web", body=invalid, fields=auth, expected=500)
            assert "Set-Cookie" not in fields
        proxy.http("/ext/invalid-utf8", HTTP, expected=500)


def persistent_extensions(binary, root):
    with_jit = has_luajit(binary)
    conf = http_plugins(root, with_jit)
    primary = '''
  on_http = function(req)
    if req.path == "/ext/wasm/method" then
      if req.query == "fail" then error("private config detail") end
      return {body="config"}
    end
    req.context.operator.name = "changed"
    req.headers["x-echo"] = "changed"
    return nil
  end,
'''
    initial = conf.replace('  status = {', primary + '  status = {')
    headers = {"X-Echo": "ok", "Cookie": "private=value", "Set-Cookie": "sid=private",
               "Proxy-Authorization": "private proxy"}
    with run(binary, root, initial) as proxy:
        def apply(config):
            proxy.path.write_text(config)
            assert proxy.command("reload")["ok"]

        assert proxy.http("/ext/wasm/method", HTTP) == "config"
        assert "private config detail" not in str(proxy.http("/ext/wasm/method?fail", HTTP, expected=500))
        # A declining handler cannot edit the inputs seen by a later plugin.
        context = proxy.http("/ext/wasm/context", HTTP, method="POST", headers=headers, body="héllo")
        assert context["actor"] == "extension" and context["plugin"] == "guard"
        assert context["operator"] == {"name": "extension", "permissions": ["extensions", "read"]}
        assert context["players"] == context["metrics"]["active"] == 0
        assert {b["name"] for b in context["backends"]} == {"lobby", "games"}
        assert context["services"]["web"]["api"] and context["listeners"][0]["address"]
        assert HTTP not in json.dumps(context)
        lines = proxy.http("/ext/wasm/headers", HTTP, headers=headers).splitlines()
        assert "x-echo:ok" in lines
        fields = {line.partition(":")[0].lower() for line in lines}
        assert fields.isdisjoint({"authorization", "cookie", "proxy-authorization", "set-cookie"})
        assert HTTP not in str(lines) and "private" not in str(lines)
        if with_jit:
            assert proxy.http("/ext?msg=a%20b", HTTP, method="PATCH", headers=headers,
                              body="héllo") == "PATCH|msg=a%20b|héllo"
            assert proxy.http("/ext/order", HTTP) == "first"
            assert proxy.http("/ext/stop", HTTP, expected=404) == "handled"

        apply(conf)
        assert proxy.http("/api/access", HTTP)["on_http"]
        assert "on_http" not in proxy.http("/api/access", SUPERVISOR)
        proxy.http("/ext/wasm/context", None, expected=401)
        proxy.http("/ext/wasm/context", OBSERVER, expected=403)
        proxy.http("/ext/wasm/context", SUPERVISOR, expected=403)
        proxy.http("/ext/wasm/context", ADMIN, service="admin", expected=404)
        proxy.http("/ext/wasm/context", None, service="status", expected=404)
        proxy.http("/ext/wasm/decline", HTTP, expected=404)
        assert proxy.http("/ext/wasm/context")["operator"] == {"name": "web"}
        for method in ("GET", "DELETE", "OPTIONS", "REPORT"):
            assert proxy.http("/ext/wasm/method", HTTP, method=method) == method
        assert proxy.http("/ext/wasm/method", HTTP, method="HEAD") == 4
        assert proxy.http("/ext/wasm/path?p=q", HTTP) == "/ext/wasm/path"
        assert proxy.http("/ext/wasm/query?raw=a%2Fb+%26", HTTP) == "raw=a%2Fb+%26"
        web_payloads(proxy, with_jit)

        # The same HTTP hook still has narrower inputs and outputs on the named API.
        named = "/api/plugins/guard"
        proxy.http(named + "/ctx", HTTP, expected=403)
        assert proxy.http(named + "/ctx", SUPERVISOR, headers=headers) == {"actor": "deployer", "plugin": "guard"}
        proxy.http(named + "/ctx", SUPERVISOR, method="PUT", expected=405)
        assert proxy.http(named, SUPERVISOR, method="POST", body="x" * 32768, expected=201) == "x" * 32768
        proxy.http(named, SUPERVISOR, method="POST", body="x" * 32769, expected=413)
        proxy.http(named + "/go", SUPERVISOR, expected=502)
        proxy.http(named + "/unsafe-type", SUPERVISOR, expected=502)
        if with_jit:
            assert proxy.http("/api/plugins/second/ext", SUPERVISOR, headers=headers) == "deployer|second"
            proxy.http("/ext/oversize", HTTP, expected=500)
            assert "private guest detail" not in str(proxy.http("/ext/fault", HTTP, expected=500))
        proxy.http("/ext/wasm/oversize", HTTP, expected=500)
        proxy.http("/ext/wasm/bad-response", HTTP, expected=500)
        audit = json.dumps(proxy.http("/api/audit"))
        assert all(value not in audit for value in (HTTP, "private", "raw=a%2Fb+%26", "héllo"))

        apply(conf.replace("http=true", "http=false"))
        assert "on_http" not in proxy.http("/api/access", HTTP)
        proxy.http("/ext/wasm/method", HTTP, expected=404)
        proxy.http(named + "/ctx", SUPERVISOR, expected=404)
        apply(conf.replace("  web = {", "  web = { api=false,"))
        proxy.http(named + "/ctx", SUPERVISOR, expected=404)
        assert proxy.http("/ext/wasm/method", HTTP) == "GET"


def callback_grants(binary, root):
    root.mkdir()
    conf = '''local p = require("rift.permissions")
local function grant(name)
    local ok = pcall(p.apply, {"group",name,"create"})
    return ok and "applied" or "denied"
end
rift.http("test", function() return grant("viaapi") end)
rift.command("test", {console=true, run=function() return grant("viacmd") end})
''' + configuration()
    conf = conf.replace('  status = {', '''  on_http = function(req)
    if req.path == "/ext/grant" then return {body=grant("viasite")} end
  end,
  status = {''')
    conf = conf.replace('operators = { viewer', '''operators = {
        inspector = {token_env="RIFT_HTTP", permissions={"extensions","http","execute","perms"}},
        editor = {token_env="RIFT_EXECUTOR", permissions={"config","extensions","http","execute"}},
        viewer''')
    with_jit = has_luajit(binary)
    if with_jit:
        plugin = root / "plugins" / "grant"
        plugin.mkdir(parents=True)
        (plugin / "init.lua").write_text("""
local function grant(node)
    local ok = pcall(rift.permissions.set, "%s", node, true)
    return ok and "applied" or "denied"
end
rift.on("http", function(req)
    return grant(req.path == "/ext/persistent" and "probe.site" or "probe.http")
end)
rift.command("grantnode", {console=true, run=function() return grant("probe.command") end})
""" % USER.replace("-", ""))
        conf = conf.replace("  status = {", '''  components = {
            grant = {path="plugins/grant/init.lua", trusted=true, http=true, allow={"permissions.set"}},
        }, status = {''')
    with run(binary, root, conf) as proxy:
        for actor, outcome in ((HTTP, "denied"), (EXECUTOR, "applied")):
            assert proxy.http("/ext/grant", actor, method="POST") == outcome
            assert proxy.http("/api/plugins/test/", actor, method="POST") == outcome
            assert proxy.command("plugins run test", actor)["message"] == outcome
            names = set(proxy.http("/api/perms", actor)["groups"])
            expected = {"viaapi", "viacmd", "viasite"}
            assert (names & expected) == (expected if actor == EXECUTOR else set())
            if with_jit:
                assert proxy.http("/ext/persistent", actor, method="POST") == outcome
                assert proxy.http("/api/plugins/grant/", actor, method="POST") == outcome
                assert proxy.command("plugins run grantnode", actor)["message"] == outcome
                users = proxy.http("/api/perms", actor)["users"]
                assigned = {n["key"] for n in users.get(USER.replace("-", ""), {"nodes": []})["nodes"]}
                assert assigned == ({"probe.command", "probe.http", "probe.site"} if actor == EXECUTOR else set())


def group_labels(binary, root):
    from managed_gyr import command, free_range

    root.mkdir()
    base = free_range(2)
    conf = configuration().replace('  status = {', f'''  service_groups={{arena={{
    instances=2,port_range={{{base},{base+1}}},{command()}
  }}}}, status = {{backends={{arena="Workshops", games=false}}, exposure="public",''')
    with run(binary, root, conf) as proxy:
        rows = proxy.http("/status", None, service="status")["backends"]
        assert [row["display"] for row in rows if row["name"].startswith("arena")] == ["Workshops 1", "Workshops 2"]
        proxy.path.write_text(conf.replace('arena="Workshops"', 'arena=false'))
        assert proxy.command("reload")["ok"]
        rows = proxy.http("/status", None, service="status")["backends"]
        assert [row["name"] for row in rows] == ["lobby"]
        assert len(proxy.http("/api/status")["backends"]) == 4


def temporary(binary, root):
    root.mkdir()
    text = re.sub(r'  web = \{.*?\n  \},', '  web = {listen="127.0.0.1:0"},', configuration(), flags=re.S)
    path = root / "rift.lua"
    path.write_text(text)
    with patch.dict(VARIABLES), patch.dict(os.environ):
        VARIABLES.pop("RIFT_WEB_TOKEN", None)
        os.environ.pop("RIFT_WEB_TOKEN", None)
        check = subprocess.run([binary, "check", path], capture_output=True, env=os.environ | VARIABLES, timeout=10)
        assert check.returncode == 0 and b"web token for this run:" not in check.stderr
        previous = None
        for _ in range(2):
            with run(binary, root, text) as proxy:
                token = re.search(r"web token for this run: ([0-9a-f]{64})", proxy.log.read_text())[1]
                assert token != previous
                previous = token
                for _ in range(8):
                    proxy.http("/api/access", None, expected=401)
                audit = proxy.http("/api/audit", token)
                assert audit["unrecorded_denials"] == 7
                recent = audit["events"][-1]
                assert recent["actor"] == "anonymous" and recent["status"] == 401
                proxy.http("/api/status", token, headers={"Host": "invalid.example"}, expected=403)
                assert proxy.http("/api/access", token)["name"] == "local"
                assert proxy.command("reload", token)["ok"]
                assert proxy.http("/api/access", token)["name"] == "local"
                assert proxy.log.read_text().count(token) == 1
                assert token not in json.dumps(proxy.http("/api/audit", token))


def validate(binary, root):
    path = root / "invalid.lua"
    for key, value in (
        ('exposure="public"', 'exposure="private"'),
        ('games=false', 'missing=false'),
        ('"Survival <1>"', '""'),
        ('"#ff6a00"', '"red"'),
        ('refresh_ms=10000', 'refresh_ms=999'),
        ('summary=true', 'summary="yes"'),
        ('href="/rules"', 'href="javascript:alert(1)"'),
        ('href="/rules"', 'href="/\\\\evil"'),
        ('"https://example.com"', '"https://example.com/"'),
        ('"https://example.com"', '"http://[0:0]:80"'),
        ('"https://example.com"', '"https://host:0"'),
        ('"https://example.com"', '"https://host..example"'),
        ('"https://example.com"', '"https://-bad.example"'),
        ('"https://example.com"', '"*"'),
        ('  web = {', '  web = { api="yes",'),
        ('permissions={"read","extensions"}', 'permissions={"read","extensions"}, groups={}'),
        ('permissions={"read","extensions"}', 'permissions={"read","http"}, groups={}'),
        (HOOK, '  on_http = true,\n'),
    ):
        candidate = source().replace(key, value)
        assert source() != candidate
        path.write_text(candidate)
        check = subprocess.run([binary, "check", path], capture_output=True, env=os.environ | VARIABLES, timeout=10)
        assert check.returncode == 1, (key, value, check.stderr)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    binary = parser.parse_args().binary.resolve()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        validate(binary, root)
        temporary(binary, root / "temporary")
        persistent_extensions(binary, root / "extensions")
        callback_grants(binary, root / "operator")
        group_labels(binary, root / "groups")
        with run(binary, root, source()) as proxy:
            site(proxy)
            roles(proxy)
            extension(proxy)
            reload(proxy)
    print("Web operator grants, temporary credentials, status branding and HTTP extensions passed.")


if __name__ == "__main__":
    main()
