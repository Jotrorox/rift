#!/usr/bin/env python3
"""Exercise binary file API, containment, manifests, scopes and owner routing."""
import argparse
from contextlib import closing
from hashlib import sha256
import http.client
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import quote

from managed_gyr import Proxy, command, free_range, template


def request(proxy, path, method="GET", body=None, *, status=200, token=None, port=None):
    headers = {"Authorization": "Bearer " + (token or proxy.env["RIFT_ADMIN_TOKEN"])}
    with closing(http.client.HTTPConnection("127.0.0.1", port or proxy.admin, timeout=30)) as conn:
        conn.request(method, "/api/files/" + path, body=body, headers=headers)
        response = conn.getresponse()
        data = response.read()
        assert response.status == status, (path, response.status, data[:256])
        if response.getheader("Content-Type") == "application/octet-stream":
            assert response.getheader("Content-Disposition") == "attachment"
            return data
        return json.loads(data)


def exercise(proxy, base, directory):
    path = base + "/nested/" + quote("你好 + file.bin")
    payload = bytes(range(256)) * 8400 + b"\x00last"
    request(proxy, path, "PUT", payload)
    assert (directory / "nested/你好 + file.bin").read_bytes() == payload
    assert request(proxy, path) == payload
    listing = request(proxy, base + "/nested")
    assert len(listing["files"]) == 1 and not listing["truncated"]
    item = listing["files"][0]
    assert item["name"] == "你好 + file.bin" and not item["directory"] and item["bytes"] == len(payload)
    request(proxy, base + "/empty?directory=1", "PUT", b"")
    request(proxy, base + "/blank", "PUT", b"")
    assert request(proxy, base + "/blank") == b""
    if base.startswith("templates"):
        tree = request(proxy, base + "?manifest")
        assert "nested" in tree["directories"] and "empty" in tree["directories"]
        assert {"path": "nested/你好 + file.bin", "size": len(payload),
                "sha256": sha256(payload).hexdigest()} in tree["files"]
    request(proxy, path, "PUT", b"replacement")
    assert request(proxy, path) == b"replacement"
    request(proxy, base + "/nested", "DELETE")
    request(proxy, path, status=404)
    request(proxy, base + "/empty", "DELETE")
    request(proxy, base + "/blank", "DELETE")
    assert not list(directory.glob("**/.rift-upload-*"))


def local(binary, root):
    base = free_range(5)
    (root / "game").mkdir()
    options = f"""{template(root)}, managed_servers={{lobby={{directory='game', {command()}}}}},
        service_groups={{park={{template='game',port_range={{{base + 4},{base + 4}}},{command()}}}}},
        web={{listen='127.0.0.1:{base + 3}',operators={{
          viewer={{token_env='VIEW',permissions={{'read'}}}},
          builder={{token_env='BUILD',permissions={{'files'}},groups={{'park'}}}}
        }}}}"""
    proxy = Proxy(binary, root, base, f"lobby='127.0.0.1:{base + 2}'", "lobby", options)
    proxy.env.update(VIEW="view-" + "a" * 36, BUILD="build-" + "b" * 36, RIFT_WEB_TOKEN="web-" + "c" * 36)
    with proxy.running():
        assert not request(proxy, "templates")["files"]
        exercise(proxy, "templates/arena", root / "local/templates/arena")
        exercise(proxy, "servers/lobby", root / "game")
        request(proxy, "templates", token="bad" * 12, status=401)
        for token in (proxy.env["VIEW"], proxy.env["BUILD"]):
            for path in ("templates", "servers/lobby"):
                request(proxy, path, token=token, port=base + 3, status=403)
                request(proxy, path + "/file", "PUT", b"blocked", token=token, port=base + 3, status=403)
        proxy.request("start park")
        proxy.wait("park", "running")
        builder = {"token": proxy.env["BUILD"], "port": base + 3}
        request(proxy, "servers/park/data", "PUT", b"allowed", **builder)
        assert request(proxy, "servers/park/data", **builder) == b"allowed"
        request(proxy, "servers/park/data", "DELETE", **builder)
        request(proxy, "servers/park/data", status=404, **builder)
        binding = root / "game/.rift-instance"
        binding.write_bytes(b"keep")
        for path in ("%2E%2E/rift.lua", "%2e/file", "test%5cname", "a%00b", "foo:bar", ".RIFT-instance",
                     ".rift-instance", "sub/.rift-edit-data", "%2Fetc/passwd"):
            request(proxy, "servers/lobby/" + path, "PUT", b"blocked", status=400)
        request(proxy, "servers/lobby/.rift-instance", "DELETE", status=400)
        request(proxy, "servers/lobby", "DELETE", status=400)
        assert binding.read_bytes() == b"keep"
        if os.name == "posix":
            (root / "game/link").symlink_to(root)
            for verb in ("GET", "PUT", "DELETE"):
                request(proxy, "servers/lobby/link/rift.lua", verb, b"blocked" if verb == "PUT" else None, status=400)
            assert proxy.path.read_text() == proxy.source
        with (root / "game/large").open("wb") as stream:
            stream.truncate(64 * 1024 * 1024 + 1)
        request(proxy, "servers/lobby/large", status=413)
        assert not list((root / "local/templates").glob(".rift-edit-*"))
    print("ok local files, manifests, containment, binary uploads, limits and grants")


def remote(nodes, first, lobby):
    from managed_groups import configs, operation, wait_for_slots
    from managed_peers import online, state, until
    alpha, bravo, charlie = nodes
    sources = configs(nodes, first, lobby)
    for node in nodes:
        backup = f"backups={{directory='backups-{node.name}',interval_ms=0}},"
        node.start(sources[node].replace("return {", "return {" + backup, 1))
    wait_for_slots(alpha, "inactive")
    alpha.command("create arena bravo")
    operation(alpha, "arena", "create")
    alpha.command("start arena")
    online(alpha, "running", "arena")
    exercise(alpha, "servers/arena", bravo.root / "bravo/arena")
    request(charlie, "servers/arena/marker", status=403)
    assert request(alpha, "servers/arena/marker") == b"trusted game template"

    def idle():
        return until(lambda: alpha.command("backups arena")["servers"][0], lambda row: row["job"] == "idle")

    alpha.command("backup arena")
    status = idle()
    assert not status["last_error"] and status["snapshots"][0]["flushed"], status
    mirror = alpha.root / "backups-alpha/arena"
    owner = bravo.root / "backups-bravo/arena"
    manifest = status["snapshots"][0]["id"] + ".rfb"
    local = alpha.command("backups arena --from-here")["servers"][0]
    assert not local["last_error"] and local["snapshots"] == status["snapshots"], local
    assert (mirror / manifest).read_bytes() == (owner / manifest).read_bytes()
    digest = sha256(b"trusted game template").hexdigest()
    blob = Path("objects") / digest[:2] / digest
    assert (mirror / blob).read_bytes() == b"trusted game template"
    assert not (charlie.root / "backups-charlie/arena" / manifest).exists()
    original = (mirror / blob).stat()
    alpha.command("backup arena")
    second = idle()
    assert len(second["snapshots"]) == 2, second
    reused = (mirror / blob).stat()
    assert (original.st_ino, original.st_mtime_ns) == (reused.st_ino, reused.st_mtime_ns)
    alpha.command("backups forget arena " + status["snapshots"][0]["id"])
    assert idle()["snapshots"] == second["snapshots"][:1]
    for folder in (mirror, owner):
        assert not (folder / manifest).exists() and (folder / blob).is_file()
    manifest = second["snapshots"][0]["id"] + ".rfb"
    request(alpha, "servers/arena/marker", "PUT", b"new data")
    alpha.command("restore arena")
    assert not idle()["last_error"]
    state(bravo, "running", "arena")
    online(alpha, "running", "arena")
    assert request(alpha, "servers/arena/marker") == b"trusted game template"
    alpha.command("backups forget arena all")
    assert not idle()["snapshots"]
    for folder in (mirror, owner):
        assert not (folder / manifest).exists() and not (folder / blob).exists()

    # A backup initiated on the owner must reach the controller too,
    # without a manual backup request from that controller.
    bravo.command("backup arena")
    status = idle()
    manifest = status["snapshots"][0]["id"] + ".rfb"
    until(lambda: (mirror / manifest).is_file(), bool, timeout=20)
    bravo.stop()
    online(alpha, "unreachable", "arena")
    assert idle()["snapshots"][0]["id"] + ".rfb" == manifest
    alpha.stop()
    alpha.start(alpha.config.read_text())
    assert idle()["snapshots"][0]["id"] + ".rfb" == manifest
    assert (mirror / blob).read_bytes() == b"trusted game template"
    print("ok remote files, owner authorization, save, restore, forget and offline controller copies")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, default=Path("./rift"))
    parser.add_argument("--quic", action="store_true")
    args = parser.parse_args()
    binary = args.binary.resolve()
    with tempfile.TemporaryDirectory() as root:
        local(binary, Path(root))
    if args.quic:
        from managed_groups import run
        run(binary, remote)


if __name__ == "__main__":
    main()
