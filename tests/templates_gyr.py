#!/usr/bin/env python3
"""Exercise the native installer against private repositories and HTTP catalogs."""

import argparse
import asyncio
from collections import Counter
from contextlib import contextmanager, suppress
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import ssl
import subprocess
import tempfile
import threading
import time
import zipfile

from bus_gyr import failure, identities, network, request, service
from managed_gyr import Proxy, await_condition, command, free_range


JAR = b"PK\x03\x04" + bytes(range(256)) * 2200
PIN = hashlib.sha256(JAR).hexdigest()


class ArtifactServer(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_GET(self):
        srv = self.server
        srv.calls[self.path] += 1
        srv.headers_by_path[self.path] = self.headers
        item = srv.catalog.get(self.path)
        if item is None:
            self.send_error(404)
            return
        if isinstance(item, str):
            self.send_response(307)
            self.send_header("Location", item)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = item if isinstance(item, bytes) else json.dumps(item).encode()
        self.send_response(200)
        if self.path == "/chunked":
            self.send_header("Transfer-Encoding", "chunked")
        else:
            amount = {"/oversized": 1 << 30, "/short": len(body) + 1}.get(self.path, len(body))
            self.send_header("Content-Length", str(amount))
        if self.path == "/encoded":
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.path == "/waiting":
            srv.release.wait(15)
        with suppress(BrokenPipeError, ConnectionResetError):
            if self.path == "/chunked":
                for pos in range(0, len(body), 5021):
                    block = body[pos:pos + 5021]
                    self.wfile.write(f"{len(block):x}\r\n".encode() + block + b"\r\n")
                self.wfile.write(b"0\r\n\r\n")
            else:
                self.wfile.write(body)


@contextmanager
def mirror(root=None):
    with ThreadingHTTPServer(("127.0.0.1", 0), ArtifactServer) as server:
        server.release = threading.Event()
        server.calls = Counter()
        server.headers_by_path = {}
        server.catalog = {}
        if root:
            identities(root, ["tls"])
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(root / "tls.pem", root / "tls.key")
            server.socket = context.wrap_socket(server.socket, server_side=True)
        server.url = f"{'https' if root else 'http'}://127.0.0.1:{server.server_port}"
        thread = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.release.set()
            server.shutdown()
            thread.join(2)


def make_proxy(binary, root, extra, names=(), *, launch=None):
    base = free_range(2 + max(1, len(names)))
    servers = ",".join(f"{n}='127.0.0.1:{base+i+2}'" for i, n in enumerate(names or ("lobby",)))
    if names:
        opts = launch or command()
        entries = [f"{n}={{directory='game-{n}',template='{t}',restart_retries=0,{opts}}}"
                   for n, t in names.items()]
        extra += ", managed_servers={" + ",".join(entries) + "}"
    return Proxy(binary, root, base, servers, next(iter(names), "lobby"), extra)


def status(proxy, name, table="software"):
    value = proxy.request(endpoint="/api/templates")
    return next(row for row in value[table] if row["name"] == name)


def complete(proxy, name, table="software", error="", *, timeout=15):
    def finished():
        row = status(proxy, name, table)
        return row if row["job"] == "idle" else None
    row = await_condition(finished, timeout=timeout)
    if error:
        assert error in row["last_error"], row
    else:
        assert not row["last_error"], row
    return row


def start(proxy, name):
    proxy.request("start " + name)
    proxy.wait(name, "running", timeout=15)
    return proxy.root / ("game-" + name)


def pinned(url, digest=PIN):
    return f"software={{type='url',url='{url}',sha256='{digest}'}}"


def check_config(binary, root):
    with mirror() as m:
        good = f"""
            template_sources={{world={{git='file:///missing/repo',ref='releases/game'}}}},
            templates={{seed={{source='world',directory='base',{pinned(m.url + '/file')}}}}}
        """
        p = make_proxy(binary, root, good, {"game": "seed"})
        p.check()
        for old, bad in [
            ("file:///missing/repo", "http://example.org/repo"),
            ("file:///missing/repo", "https://user:password@example.org/repo"),
            ("releases/game", "--upload-pack=x"),
            ("releases/game", "wrong:ref"),
            ("releases/game", "one/../two"),
            ("releases/game", "trailing/"),
            ("ref='releases/game'", "rev='abc123'"),
            ("ref='releases/game'", "rev='" + "a" * 40 + "',ref='main'"),
            ("source='world'", "source='missing'"),
            ("directory='base'", "directory='../other'"),
            ("directory='base'", "directory='/tmp'"),
            ("directory='base'", "plugins='.rift-source'"),
            ("source='world',directory='base'", "directory='local/templates'"),
            ("source='world',directory='base'", "directory='local/versioncache/other'"),
            (m.url, "http://downloads.example.org"),
            (m.url, "file:///tmp"),
            (PIN, "0" * 63),
            (f",sha256='{PIN}'", ""),
            ("software=", "server_jar='manual.jar',software="),
            ("type='url'", "type='bad'"),
            ("type='url'", "type='url',version='latest'"),
            (pinned(m.url + "/file"), f"software={{type='paper',sha256='{PIN}'}}"),
            ("templates=", "software_cache='game-game/cache',templates="),
            ("templates=", "template_storage='local/versioncache',templates="),
        ]:
            candidate = p.source.replace(old, bad)
            assert candidate != p.source
            p.path.write_text(candidate)
            p.check(False)
        for action in ("sync('world')", "download('seed')"):
            p.path.write_text("rift.servers." + action + "\n" + p.source)
            p.check(False)
        p.path.write_text(p.source)
        with p.running():
            assert not status(p, "world", "sources")["synced"]
            assert not status(p, "seed")["cached"]
            for line in ("sync missing", "sync world extra", "download absent", "download seed other"):
                p.request(line, success=False)
            p.request("reload")
            for old, new in (("releases/game", "another"), (PIN, "f" * 64)):
                p.path.write_text(p.source.replace(old, new))
                p.request("reload")
                assert not status(p, "world", "sources")["synced"]
                assert not status(p, "seed")["cached"]
        p.path.write_text(p.source.replace("admin={listen=", "admin={permissions={'read','shutdown'},listen="))
        with p.running():
            assert status(p, "seed")["job"] == "idle"
            for line in ("sync world", "download seed", "download seed refresh"):
                p.request(line, success=False)
        assert not m.calls and not (root / "local/templates").exists()
        assert not (root / "local/versioncache").exists()


def git(repo, *args):
    return subprocess.check_output(["git", "-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
                                    "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                                   cwd=repo, text=True).strip()


def commit(repo, version):
    (repo / "base/motd.txt").write_text(version)
    git(repo, "add", ".")
    git(repo, "commit", "--quiet", "-m", version)
    return git(repo, "rev-parse", "HEAD")


def repository(root):
    repo = root / "source"
    repo.mkdir()
    git(repo, "init", "--quiet", "-b", "main")
    for folder in ("base", "map", "overlay", "libs"):
        (repo / folder).mkdir()
    (repo / "map/level.dat").write_bytes(b"map")
    (repo / "overlay/extra").write_text("layer")
    (repo / "libs/test.jar").write_bytes(b"plugin")
    (repo / "base/link").symlink_to("../overlay/extra")
    return repo, commit(repo, "initial")


def check_git(binary, root):
    repo, first = repository(root)
    settings = f"""
      template_storage='checkouts',
      template_sources={{
        world={{git='{repo.as_uri()}',ref='main'}},
        fixed={{git='{repo.as_uri()}',rev='{first}'}},
        localfiles={{git='{repo.as_uri()}'}}
      }},
      templates={{
        layer={{source='world',directory='base',configs={{'overlay'}},plugins='libs/test.jar',map='map'}},
        whole={{source='fixed'}},
        path={{directory='checkouts/world/base'}}
      }}
    """
    p = make_proxy(binary, root, settings, {"one": "layer", "two": "layer", "three": "path",
                                           "four": "whole", "five": "layer"})
    p.check()
    moved = p.source.replace("directory='game-one'", "directory='moved-game-one'")
    assert moved != p.source
    p.path.write_text(moved)
    p.check()
    p.path.write_text(p.source)
    exports = root / "checkouts"
    tree = exports / "world"
    assert not exports.exists()
    with p.running():
        a = start(p, "one")
        assert complete(p, "world", "sources")["commit"] == first
        # A valid layout cannot move a live server or rewrite its files.
        p.path.write_text(moved)
        p.request("reload", success=False)
        p.path.write_text(p.source)
        p.wait("one", "running")
        assert not (root / "moved-game-one").exists()
        assert (a / "motd.txt").read_text() == "initial"
        assert (a / "extra").read_text() == "layer"
        assert (a / "plugins/test.jar").read_bytes() == b"plugin"
        assert (a / "world/level.dat").read_bytes() == b"map"
        assert not (a / "link").is_symlink() and (a / "link").read_text() == "../overlay/extra"
        assert not (tree / ".git").exists()
        second = commit(repo, "next")
        assert (start(p, "two") / "motd.txt").read_text() == "initial"
        p.request("sync world")
        assert complete(p, "world", "sources")["commit"] == second
        assert (start(p, "three") / "motd.txt").read_text() == "next"
        assert (a / "motd.txt").read_text() == "initial"
        b = start(p, "four")
        assert (b / "base/motd.txt").read_text() == "initial"
        assert not (b / ".rift-source").exists() and not (b / ".git").exists()
        result = subprocess.check_output([binary, "admin", "--address", f"127.0.0.1:{p.admin}", "templates"],
                                         env=p.env, cwd=root, timeout=5)
        assert first in result.decode() and repo.as_uri().encode() not in result
        (repo / ".rift-source").write_text("foreign")
        commit(repo, "reserved")
        p.request("sync world")
        assert complete(p, "world", "sources", "reserved")["commit"] == second
        assert (tree / "base/motd.txt").read_text() == "next"
        unexpected = exports / "localfiles"
        unexpected.mkdir()
        (unexpected / "data").write_text("do not remove")
        p.request("sync localfiles")
        complete(p, "localfiles", "sources", "unowned")
        assert (unexpected / "data").read_text() == "do not remove"

    # Simulate interruption between the two renames, and a disconnected origin.
    tree.rename(exports / ".rift-previous-world")
    repo.rename(root / "offline")
    with p.running():
        assert (start(p, "five") / "motd.txt").read_text() == "next"
        p.request("sync world")
        assert complete(p, "world", "sources", "Git fetch failed")["commit"] == second
        assert (tree / "base/motd.txt").read_text() == "next"
        assert not list(exports.glob(".rift-fetch-*"))


def check_cache(binary, root):
    with mirror() as m:
        path = "/r/start?private=query-value"
        m.catalog.update({path: "next", "/r/next": "/chunked", "/chunked": JAR})
        release = pinned(m.url + path, PIN.upper())
        settings = f"""
            software_cache='releases',
            templates={{a={{{release}}},b={{{release},accept_eula=true}}}}
        """
        p = make_proxy(binary, root, settings, {"first": "a", "second": "b", "third": "a"})
        p.check()
        assert not m.calls and not (root / "releases").exists()
        with p.running():
            assert not m.calls
            for name in ("first", "second"):
                p.request("start " + name)
            for name in ("first", "second"):
                p.wait(name, "running", timeout=15)
                game = root / ("game-" + name)
                assert (game / "server.jar").read_bytes() == JAR
                assert (game / "eula.txt").exists() == (name == "second")
                props = (game / "server.properties").read_text()
                assert "white-list=false" in props and "enforce-secure-profile=false" in props
            assert m.calls["/chunked"] == 1
            assert "query-value" not in json.dumps(p.request("templates"))
            for name in ("a", "b"):
                row = complete(p, name)
                assert row["cached"] and row["size"] == len(JAR)
                assert row["sha256"] == PIN and row["downloaded_at"] > 0
            cache, = (root / "releases").glob("url-*")
            assert (cache / "server.jar").read_bytes() == JAR
            assert "query-value" not in (cache / "rift-software.json").read_text()
            m.catalog["/chunked"] = b"corrupted"
            p.request("download a refresh")
            assert complete(p, "b", error="SHA-256 mismatch")["cached"]
            assert (cache / "server.jar").read_bytes() == JAR
            assert not list(cache.parent.glob(".part-*"))
            assert "query-value" not in p.log.read_text()

        # Restore the previous generation after an interrupted swap.
        cache.rename(cache.parent / (".old-" + cache.name))
        with p.running():
            calls = m.calls.copy()
            assert (start(p, "third") / "server.jar").read_bytes() == JAR
            assert calls == m.calls
            # A matching file size and plausible metadata never skip the digest check.
            (cache / "server.jar").write_bytes(b"x" * len(JAR))
            m.catalog["/chunked"] = JAR
            p.request("download b")
            assert complete(p, "a")["sha256"] == PIN
            assert (cache / "server.jar").read_bytes() == JAR
            assert m.calls["/chunked"] == calls["/chunked"] + 1
            (cache / "rift-software.json").unlink()
            p.request("download b")
            assert complete(p, "a")["cached"]
            assert m.calls["/chunked"] == calls["/chunked"] + 2
            unexpected = cache / "manual.txt"
            unexpected.write_text("keep me")
            p.request("download a refresh")
            complete(p, "a", error="unexpected files")
            assert unexpected.read_text() == "keep me"
            assert (cache / "server.jar").read_bytes() == JAR
            unexpected.unlink()
            (cache / ".rift-software").unlink()
            p.request("download a refresh")
            assert not complete(p, "a", error="unowned")["cached"]
            assert (cache / "server.jar").read_bytes() == JAR


def catalog(m):
    version = "1.21.10"
    releases = ["1.21.9", version, "1.21.11-rc1", "25w51a"]
    m.catalog["/artifact"] = JAR
    for name, kind in (("paper", "server:default"), ("folia", "server:mojang")):
        project = f"/v3/projects/{name}"
        m.catalog[project] = {"versions": {"1.21": releases, "1.20": ["1.20.21"]}}
        m.catalog[f"{project}/versions/{version}/builds/latest"] = {
            "id": 7, "downloads": {kind: {"url": m.url + "/artifact", "size": len(JAR),
                                         "checksums": {"sha256": PIN}}}}
    m.catalog["/v2/purpur"] = {"versions": releases}
    m.catalog[f"/v2/purpur/{version}/latest"] = {"build": "2497"}
    m.catalog[f"/v2/purpur/{version}/2497/download"] = JAR
    for component, number in (("game", version), ("loader", "0.19.1"), ("installer", "2.0.1")):
        m.catalog["/v2/versions/" + component] = [
            {"stable": False, "version": "unstable"}, {"stable": True, "version": number}]
    m.catalog[f"/v2/versions/loader/{version}/0.19.1/2.0.1/server/jar"] = JAR
    details = {"downloads": {"server": {"url": m.url + "/artifact", "size": len(JAR),
                                        "sha1": hashlib.sha1(JAR).hexdigest()}}}
    m.catalog["/release"] = json.dumps(details).encode()
    m.catalog["/mc/game/version_manifest_v2.json"] = {
        "latest": {"release": version},
        "versions": [{"id": "future", "type": "snapshot"},
                     {"id": version, "type": "release", "url": m.url + "/release",
                      "sha1": hashlib.sha1(m.catalog["/release"]).hexdigest()}]}


def check_version_limits(binary, root):
    with mirror() as m:
        settings = f"templates={{test={{software={{type='purpur',origin='{m.url}'}}}}}}"
        p = make_proxy(binary, root, settings)
        endpoint = "/api/software/purpur/versions?template=test"
        with p.running():
            for bad_data in (b"bad json", {"versions": ["snapshot", "1.20-rc1", "3.", 900]}):
                m.catalog["/v2/purpur"] = bad_data
                p.request(endpoint=endpoint, success=False)
            releases = [f"1.{i}" for i in range(1, 251)]
            m.catalog["/v2/purpur"] = {"versions": releases + releases[::-1]}
            assert p.request(endpoint=endpoint)["versions"] == releases[::-1][:200]
            assert m.calls == {"/v2/purpur": 3}


def check_catalogs(binary, root):
    with mirror() as m:
        catalog(m)
        builds = {"paper": "7", "folia": "7", "purpur": "2497", "vanilla": "", "fabric": "0.19.1+2.0.1"}
        rows = [f"{kind}={{software={{type='{kind}',origin='{m.url}'}}}}" for kind in builds]
        rows.append(f"locked={{software={{type='paper',origin='{m.url}',version='1.21.10',sha256='{'a' * 64}'}}}}")
        rows.append(f"custom={{directory='custom',software={{type='paper',origin='{m.url}'}}}}")
        custom = root / "custom/config"
        custom.mkdir(parents=True)
        (custom / "paper-global.yml").write_text("controlled: true\n")
        (custom.parent / "server.properties").write_text("white-list=true\n")
        settings = "forwarding={mode='velocity'}, templates={" + ",".join(rows) + "}"
        p = make_proxy(binary, root, settings, {"world": "paper", "override": "custom"})
        p.env["RIFT_FORWARDING_SECRET"] = 'a forwarding key with "quotes" and \\'
        p.check()
        with p.running():
            for kind in builds:
                path = f"/api/software/{kind}/versions?template={kind}"
                versions = p.request(endpoint=path)
                expected = ["1.21.10"]
                if kind in {"paper", "folia", "purpur"}:
                    expected.append("1.21.9")
                if kind in {"paper", "folia"}:
                    expected.append("1.20.21")
                assert versions == {"type": kind, "versions": expected}, versions
                calls = m.calls.copy()
                assert p.request(endpoint=path) == versions and m.calls == calls
            assert m.calls["/artifact"] == 0
            assert p.request(endpoint="/api/software/url/versions") == {"type": "url", "versions": []}
            p.request(endpoint="/api/software/paper/versions?template=vanilla", success=False)
            p.request(endpoint="/api/software/paper/versions?origin=http://127.0.0.1", success=False)
            p.request(endpoint="/api/software/unknown/versions", success=False)
            for kind in builds:
                p.request("download " + kind)
            for kind, build in builds.items():
                row = complete(p, kind)
                assert row["sha256"] == PIN and row["size"] == len(JAR), row
                assert row["resolved_version"] == "1.21.10" and row["build"] == build, row
            version = (Path(__file__).resolve().parents[1] / "VERSION").read_text().strip()
            for path in ("/v3/projects/paper", "/artifact"):
                headers = m.headers_by_path[path]
                assert headers["User-Agent"].startswith(f"Rift/{version} "), headers
                assert headers.get("Accept") == (None if path == "/artifact" else "application/json")
            calls = m.calls.copy()
            generated = start(p, "world") / "config/paper-global.yml"
            assert generated.stat().st_mode & 0o777 == 0o600
            assert json.dumps(p.env["RIFT_FORWARDING_SECRET"]) in generated.read_text()
            game = start(p, "override")
            assert (game / "config/paper-global.yml").read_text() == "controlled: true\n"
            assert "white-list=false" not in (game / "server.properties").read_text()
            assert calls == m.calls
            p.request("download locked")
            assert not complete(p, "locked", error="pin differs")["cached"]
            assert m.calls["/artifact"] == calls["/artifact"]
            m.catalog["/artifact"] = b"wrong bytes"
            for name, expected in (("vanilla", "SHA-1 mismatch"), ("paper", "SHA-256 mismatch")):
                p.request(f"download {name} refresh")
                assert complete(p, name, error=expected)["sha256"] == PIN
            m.catalog["/release"] = b"{}"
            p.request("download vanilla refresh")
            complete(p, "vanilla", error="metadata digest mismatch")
            m.catalog["/v3/projects/folia"] = b"broken json"
            p.request("download folia refresh")
            complete(p, "folia", error="catalog JSON")


def check_failures(binary, root):
    with mirror() as m, mirror(root) as untrusted:
        m.catalog.update({"/damaged": b"wrong", "/oversized": b"x", "/short": b"x",
                          "/loop": "/loop", "/invalid": "http://example.org/rejected",
                          "/empty": b"", "/encoded": JAR, "/waiting": JAR})
        untrusted.catalog["/file"] = JAR
        errors = {"damaged": "SHA-256 mismatch", "oversized": "size limit", "short": "incomplete",
                  "loop": "too many", "invalid": "invalid software redirect", "empty": "empty",
                  "absent": "HTTP 404", "encoded": "content encoding", "tls": "TLS"}
        entries = [f"{name}={{{pinned(m.url + '/' + name)}}}" for name in [*errors, "waiting"] if name != "tls"]
        entries.append(f"tls={{{pinned(untrusted.url + '/file')}}}")
        p = make_proxy(binary, root, "templates={" + ",".join(entries) + "}", {"one": "damaged"})
        with p.running():
            p.request("start one")
            p.wait("one", "failed", timeout=15)
            assert not (root / "game-one").exists()
            for name in errors:
                if name != "damaged":
                    p.request("download " + name)
            for name, reason in errors.items():
                assert not complete(p, name, error=reason)["cached"]
            assert not untrusted.calls
            p.request("download waiting")
            await_condition(lambda: m.calls["/waiting"])
            p.request("download waiting refresh", success=False)
            assert status(p, "waiting")["job"] == "download"
            assert p.request("status")
            deadline = time.monotonic() + 5
        assert time.monotonic() < deadline
        assert not list((root / "local/versioncache").glob("*/server.jar"))
        assert not list((root / "local/versioncache").glob(".part-*"))


def check_lua(binary, root):
    repo, first = repository(root)
    with mirror() as m:
        m.catalog["/jar"] = JAR
        p = make_proxy(binary, root, f"templates={{seed={{{pinned(m.url + '/jar')}}}}}")
        p.path.write_text(f"""
            local servers = require("rift.servers")
            assert(servers == rift.servers)
            rift.config.template_sources.world = {{ git="{repo.as_uri()}" }}
            rift.after(200, function()
                assert(not servers.sync("missing"))
                assert(not servers.download("missing"))
                assert(servers.download("seed", true))
                assert(servers.sync("world"))
            end)
        """ + p.source)
        p.check()
        assert not m.calls
        with p.running():
            await_condition(lambda: status(p, "world", "sources")["commit"] == first)
            assert complete(p, "seed")["sha256"] == PIN
            assert m.calls["/jar"] == 1


async def check_services(binary):
    with network(binary, ["solo"]) as (node,), mirror() as m:
        repo, first = repository(node.root)
        m.catalog["/jar"] = JAR
        node.start(node.source(callback=f"""
            template_sources={{world={{git='{repo.as_uri()}'}}}},
            templates={{seed={{{pinned(m.url + '/jar')}}}}},
        """))
        async with node.client("RIFT_TEST_VIEW") as viewer:
            failure(await request(viewer, "rift.control.sync", b'{"source":"world"}'), 1)
            failure(await request(viewer, "rift.control.download", b'{"template":"seed"}'), 1)
        async with node.client("RIFT_TEST_SERVICE") as operator:
            async def call(op, **body):
                return await service(operator, "rift.control." + op, body)
            assert not (await call("templates"))["software"][0]["cached"]
            assert not await call("download", template="unknown")
            await service(operator, "rift.control.download", {"template": "seed", "refresh": "y"}, ok=False)
            await service(operator, "rift.control.sync", {"source": "world", "refresh": True}, ok=False)
            assert await call("sync", source="world")
            assert await call("download", template="seed", refresh=True)
            for _ in range(160):
                state = await call("templates")
                if all(row["job"] == "idle" for row in state["sources"] + state["software"]):
                    break
                await asyncio.sleep(.05)
            assert state["sources"][0]["commit"] == first, state
            assert state["software"][0]["sha256"] == PIN, state
            assert m.calls["/jar"] == 1


def check_live(binary, root, version):
    """Fetch a release from each public provider without starting any jars."""
    providers = ("paper", "folia", "vanilla", "purpur", "fabric")
    entries = [f"{kind}={{software={{type='{kind}',version={json.dumps(version)}}}}}"
               for kind in providers]
    proxy = make_proxy(binary, root, "templates={" + ",".join(entries) + "}")
    proxy.check()
    with proxy.running():
        for kind in providers:
            proxy.request("download " + kind)
            row = complete(proxy, kind, timeout=620)
            assert row["cached"] and row["resolved_version"], row
            assert version == "latest" or row["resolved_version"] == version, row
            jar, = (root / "local/versioncache").glob(f"{kind}-*/server.jar")
            assert jar.stat().st_size == row["size"], row
            with jar.open("rb") as stream:
                assert hashlib.file_digest(stream, "sha256").hexdigest() == row["sha256"], row
            with zipfile.ZipFile(jar) as archive:
                assert "META-INF/MANIFEST.MF" in archive.namelist() and archive.testzip() is None, row
            print("ok:", kind, row["resolved_version"], row["build"], row["size"], "bytes", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--live-version", help="only download and verify public jars for this release or latest")
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    if args.live_version:
        with tempfile.TemporaryDirectory() as folder:
            check_live(binary, Path(folder), args.live_version)
        return
    for check, scenario in [
        (check_config, "offline validation and path isolation"),
        (check_git, "Git staging, layers, pinned revisions, interrupted swaps and failed refresh"),
        (check_cache, "coalesced downloads, chunked redirects, verified reuse and cache repair"),
        (check_version_limits, "catalog retries, duplicate releases and bounded numeric release ordering"),
        (check_catalogs, "Paper, Folia, Purpur, vanilla and Fabric resolution and forwarding defaults"),
        (check_failures, "HTTP limits, invalid digests, TLS validation and download cancellation"),
        (check_lua, "Lua runtime sync and download"),
    ]:
        with tempfile.TemporaryDirectory() as folder:
            check(binary, Path(folder))
        print("ok:", scenario)
    asyncio.run(check_services(binary))
    print("ok: authorized QUIC template services")


if __name__ == "__main__":
    main()
