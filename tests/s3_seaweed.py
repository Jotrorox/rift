#!/usr/bin/env python3
"""Exercise the S3 client against a disposable, loopback-only SeaweedFS server."""

import argparse
from contextlib import contextmanager, suppress
import http.client
import json
from pathlib import Path
import secrets
import subprocess
import tempfile

from managed_gyr import Proxy, await_condition, command, free_range, wait_job


@contextmanager
def local_storage(weed, root, port, access, secret):
    data = root / "data"
    data.mkdir()
    config = root / "s3.json"
    config.write_text(json.dumps({"identities": [{
        "name": "test", "credentials": [{"accessKey": access, "secretKey": secret}],
        "actions": ["Admin", "Read", "Write", "List", "Tagging"],
    }]}))
    cmd = [weed, "mini", f"-dir={data}", "-ip=127.0.0.1", "-ip.bind=127.0.0.1",
           "-master.telemetry=false", "-admin.ui=false", "-mq.broker=false", "-vector=false",
           "-volume.max=8", "-master.volumeSizeLimitMB=64", "-bucket=rift-tests", f"-s3.config={config}"]
    for i, service in enumerate(("s3", "master", "volume", "filer")):
        cmd.extend([f"-{service}.port={port + i}", f"-{service}.port.grpc={port + i + 4}"])
    log = root / "weed.log"
    with log.open("wb") as stream:
        process = subprocess.Popen(cmd, cwd=root, env={"HOME": str(root), "PATH": "/usr/bin:/bin"},
                                   stdout=stream, stderr=subprocess.STDOUT)
        try:
            def protected():
                assert process.poll() is None, log.read_text(errors="replace")[-2000:]
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                try:
                    connection.request("GET", "/rift-tests/?list-type=2")
                    reply = connection.getresponse()
                    reply.read()
                    return reply.status == 403
                except (OSError, http.client.HTTPException):
                    return False
                finally:
                    connection.close()

            await_condition(protected, timeout=30)
            yield
        finally:
            if process.poll() is None:
                process.terminate()
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=6)
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)


def verify(binary, weed, root):
    base = free_range(11)
    access, secret = secrets.token_hex(10), secrets.token_hex(20)
    game = root / "game"
    game.mkdir()
    level = game / "level.dat"
    level.write_bytes(b"first")
    settings = f"""managed_servers={{lobby={{directory='game', {command()}}}}},
        backups={{directory='snapshots', interval_ms=0, keep=2, max_bytes=33554432, max_files=40,
                  s3={{bucket='rift-tests', prefix='offsite north/雪 + backup/', timeout_ms=10000,
                      endpoint='http://127.0.0.1:{base + 3}'}}}}"""
    p = Proxy(binary, root, base, f"lobby='127.0.0.1:{base + 2}'", "lobby", settings)
    p.env.update(RIFT_BACKUP_ACCESS_KEY=access, RIFT_BACKUP_SECRET_KEY=secret)

    def perform(line, failure=False):
        p.request(line)
        return wait_job(p, "lobby", failed=failure)

    with local_storage(weed, root, base + 3, access, secret):
        with p.running():
            p.request("start lobby")
            p.wait("lobby", "running")
            p.request("stop lobby")
            p.wait("lobby", "stopped")
            old = perform("backup lobby")["snapshots"][0]["id"]
            level.write_bytes(b"second")
            small = perform("backup lobby")["snapshots"][0]["id"]
            body = bytes(range(256)) * 66048
            level.write_bytes(body)
            big = perform("backup lobby")["snapshots"][0]["id"]
        store = root / "snapshots/lobby"
        for archive in [*store.glob("*.rfb"), *store.glob("objects/*/*")]:
            archive.unlink()
        level.write_bytes(b"unset")
        with p.running():
            listing = perform("backup lobby refresh")
            assert not listing["snapshots"]
            assert [x["id"] for x in listing["s3"]["snapshots"]] == [big, small], listing
            assert "404" in perform("restore lobby s3 " + old, True)["last_error"]
            assert level.read_bytes() == b"unset"
            perform("restore lobby s3 latest")
            assert level.read_bytes() == body
            perform("restore lobby s3 " + small)
            assert level.read_bytes() == b"second"
    print("ok: SeaweedFS signed PUT, multipart, list, retention, 404 and restore without local files")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    parser.add_argument("--weed", type=Path, required=True, help="SeaweedFS weed executable (4.59)")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        verify(args.binary.resolve(strict=True), args.weed.resolve(strict=True), Path(folder))
