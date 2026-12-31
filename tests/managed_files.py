#!/usr/bin/env python3
"""Exercise binary file API, containment, manifests, scopes and owner routing."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, ExitStack
from hashlib import sha256
import http.client
import json
import os
from pathlib import Path
import tempfile
from urllib.parse import quote

from managed_gyr import Proxy, await_condition, command, free_range, template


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


def saturated_uploads(proxy, directory):
    auth = "Bearer " + proxy.env["RIFT_ADMIN_TOKEN"]

    def full():
        with closing(http.client.HTTPConnection("127.0.0.1", proxy.admin, timeout=5)) as probe:
            probe.request("GET", "/api/files/servers/lobby", headers={"Authorization": auth})
            response = probe.getresponse()
            response.read()
            assert response.status in (200, 503)
            return response.status == 503

    with ExitStack() as stack:
        held = []
        for i in range(2):
            conn = stack.enter_context(closing(http.client.HTTPConnection("127.0.0.1", proxy.admin, timeout=10)))
            conn.putrequest("PUT", f"/api/files/servers/lobby/held-{i}")
            conn.putheader("Authorization", auth)
            conn.putheader("Content-Length", "2")
            conn.endheaders(b"a")
            held.append(conn)
        await_condition(full)
        request(proxy, "servers/lobby/rejected", "PUT", b"x" * (1024 * 1024), status=503)
        assert not (directory / "rejected").exists()
        for i, conn in enumerate(held):
            conn.send(b"b")
            response = conn.getresponse()
            assert response.status == 200 and json.loads(response.read())["ok"]
            assert (directory / f"held-{i}").read_bytes() == b"ab"
    for i in range(2):
        request(proxy, f"servers/lobby/held-{i}", "DELETE")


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
        saturated_uploads(proxy, root / "game")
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
    print("ok local files, manifests, containment, binary uploads, busy response, limits and grants")


def remote(nodes, first, lobby):
    from managed_groups import configs, operation, wait_for_slots
    from managed_peers import high_slots, online, state, until
    controller, bravo, charlie = nodes
    sources = configs(nodes, first, lobby, shared=True)
    for node in nodes:
        backup = f"backups={{directory='backups-{node.name}',interval_ms=0}},"
        source = high_slots(sources[node]).replace("controllers={'alpha'}", "controllers={'zulu'}")
        node.start(source.replace("return {", "return {" + backup, 1))
    for node in nodes:
        until(lambda: node.command("status"), lambda status: status["admission"] != "startup")
    assert [node.command("cluster")["slot"] for node in nodes] == [255, 253, 254]
    wait_for_slots(controller, "inactive")
    controller.command("create arena bravo")
    operation(controller, "arena", "create")
    controller.command("start arena")
    online(controller, "running", "arena")
    exercise(controller, "servers/arena", bravo.root / "bravo/arena")
    request(charlie, "servers/arena/marker", status=403)
    assert request(controller, "servers/arena/marker") == b"trusted game template"

    # On each owner the controller grant uses the final remote bit.
    # On the controller, charlie has the highest one-based route (254).
    controller.command("create arena charlie")
    operation(controller, "arena-2", "create")
    controller.command("start arena-2")
    online(controller, "running", "arena-2")
    paths = ["servers/arena/part-1", "servers/arena-2/part-2", "servers/arena/part-3"]
    chunks = [os.urandom(524288 + 203 + i) for i in range(len(paths))]
    # The HTTP listener admits two transfers. Upload on both routes,
    # then overlap two reads that queue on the same route.
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(request, controller, path, "PUT", data) for path, data in zip(paths, chunks)]
        for job in jobs:
            job.result()
        order = (0, 2, 1)
        jobs = [pool.submit(request, controller, paths[i]) for i in order]
        assert [job.result() for job in jobs] == [chunks[i] for i in order]
    for path in paths:
        request(controller, path, "DELETE")

    def idle():
        return until(lambda: controller.command("backups arena")["servers"][0], lambda row: row["job"] == "idle")

    controller.command("backup arena")
    status = idle()
    assert not status["last_error"] and status["snapshots"][0]["flushed"], status
    mirror = controller.root / f"backups-{controller.name}/arena"
    owner = bravo.root / "backups-bravo/arena"
    manifest = status["snapshots"][0]["id"] + ".rfb"
    local = controller.command("backups arena --from-here")["servers"][0]
    assert not local["last_error"] and local["snapshots"] == status["snapshots"], local
    assert (mirror / manifest).read_bytes() == (owner / manifest).read_bytes()
    digest = sha256(b"trusted game template").hexdigest()
    blob = Path("objects") / digest[:2] / digest
    assert (mirror / blob).read_bytes() == b"trusted game template"
    assert not (charlie.root / "backups-charlie/arena" / manifest).exists()
    original = (mirror / blob).stat()
    controller.command("backup arena")
    second = idle()
    assert len(second["snapshots"]) == 2, second
    reused = (mirror / blob).stat()
    assert (original.st_ino, original.st_mtime_ns) == (reused.st_ino, reused.st_mtime_ns)
    controller.command("backups forget arena " + status["snapshots"][0]["id"])
    assert idle()["snapshots"] == second["snapshots"][:1]
    for folder in (mirror, owner):
        assert not (folder / manifest).exists() and (folder / blob).is_file()
    manifest = second["snapshots"][0]["id"] + ".rfb"
    request(controller, "servers/arena/marker", "PUT", b"new data")
    controller.command("restore arena")
    assert not idle()["last_error"]
    state(bravo, "running", "arena")
    online(controller, "running", "arena")
    assert request(controller, "servers/arena/marker") == b"trusted game template"
    controller.command("backups forget arena all")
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
    online(controller, "unreachable", "arena")
    assert idle()["snapshots"][0]["id"] + ".rfb" == manifest
    controller.stop()
    controller.start(controller.config.read_text().replace("bootstrap=true,", ""))
    until(lambda: controller.command("status"), lambda status: status["admission"] != "startup")
    assert idle()["snapshots"][0]["id"] + ".rfb" == manifest
    assert (mirror / blob).read_bytes() == b"trusted game template"
    print("ok concurrent remote files, slot 255 authorization, save, restore, forget and offline controller copies")


def s3_recovery(nodes, first, lobby):
    """The owner and controller retain only S3 copies in independent prefixes."""
    from managed_fleet import disconnected, launch, moved, ready
    from managed_groups import configs, wait_for_slots
    from managed_peers import online, state, until
    from s3_gyr import ACCESS, BUCKET, Bucket, PREFIX, REGION, SECRET, TOKEN
    import threading

    controller, owner, destination = nodes
    sources = configs(nodes, first, lobby, shared=True)
    with Bucket() as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            for node in nodes:
                node.env.update(RIFT_BACKUP_ACCESS_KEY=ACCESS, RIFT_BACKUP_SECRET_KEY=SECRET, TEST_SESSION=TOKEN)
                pooled = "true" if node is owner else "false"
                backup = f"""backups={{directory='backups-{node.name}',interval_ms=0,repository='s3',
                    deduplicate={pooled},s3={{bucket='{BUCKET}',region='{REGION}',prefix='{PREFIX}{node.name}/',
                    session_token_env='TEST_SESSION',endpoint='http://127.0.0.1:{server.server_port}'}}}},"""
                node.start(sources[node].replace("return {", "return {" + backup, 1))
            ready(nodes)
            wait_for_slots(controller, "inactive")
            launch(controller, "bravo", "arena")
            content = os.urandom(524288 + 341)
            world = owner.root / "bravo/arena/level.dat"
            owner.command("stop arena")
            state(owner, "stopped", "arena")
            world.write_bytes(content)
            if os.name == "posix":
                world.chmod(0o750)
            stamp = 1680012345123456000
            os.utime(world, ns=(stamp, stamp))
            expected_mtime = world.stat().st_mtime_ns
            controller.command("backup arena")
            status = until(lambda: controller.command("backups arena --from-here")["servers"][0],
                           lambda row: row["job"] == "idle" and (row["snapshots"] or row["last_error"]), timeout=30)
            assert not status["last_error"] and status["snapshots"], status
            assert status["repository"] == "s3" and not status["deduplicate"]
            digest = sha256(content).hexdigest()
            for peer, prefix in ((owner, "bravo/objects/"), (controller, "alpha/objects/arena/")):
                assert server.objects[PREFIX + prefix + digest[:2] + "/" + digest] == content
                directory = peer.root / f"backups-{peer.name}"
                assert not list(directory.rglob("*.rfb")) and not list(directory.rglob(digest))
            owner.stop()
            disconnected(controller, "bravo")
            online(controller, "unreachable", "arena")
            for key in list(server.objects):
                if key.startswith(PREFIX + "bravo/"):
                    del server.objects[key]
            controller.command("restore arena latest --from-here --node charlie")
            moved(controller, "arena", "charlie")
            assert online(controller, "sleeping", "arena")["owner"] == "charlie"
            restored = destination.root / "charlie/arena/level.dat"
            assert restored.read_bytes() == content
            if os.name == "posix":
                assert restored.stat().st_mode & 0o777 == 0o750
                assert restored.stat().st_mtime_ns == expected_mtime
        finally:
            server.shutdown()
            worker.join()
            if server.errors:
                raise server.errors[0]
    print("ok S3-only independent controller copy, multi-part peer reads and recovery without the owner")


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
        run(binary, remote, names=("zulu", "bravo", "charlie"))
        run(binary, s3_recovery)


if __name__ == "__main__":
    main()
