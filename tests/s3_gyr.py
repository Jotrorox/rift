#!/usr/bin/env python3
"""Exercise signed S3 backup operations against an independent loopback server."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import ssl
from tempfile import TemporaryDirectory
import threading
import time
from urllib.parse import parse_qsl, quote, unquote, urlsplit
from xml.etree import ElementTree

from managed_gyr import Proxy, backup_status, command, free_range, wait_job

BUCKET = "rift-recovery"
PREFIX = "demo world/北 & west/"
REGION = "test-region-1"
UPLOAD = "id/with+special==&end"
CONTINUATION = "another/page+2==&cursor"
ACCESS = secrets.token_hex(14)
SECRET = secrets.token_hex(32)
TOKEN = secrets.token_urlsafe(80)


def signing_key(day):
    key = ("AWS4" + SECRET).encode()
    for part in (day, REGION, "s3", "aws4_request"):
        key = hmac.digest(key, part.encode(), "sha256")
    return key


class Bucket(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.host = "127.0.0.1"
        self.names = []
        self.objects = {}
        self.parts = {}
        self.errors = []
        self.visits = []
        self.fault = ""
        self.aborts = 0
        self.blocked = threading.Event()
        self.release = threading.Event()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, body=b"", status=200, **headers):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def verify(self, body):
        stamp = self.headers["X-Amz-Date"]
        instant = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        assert abs(time.time() - instant.timestamp()) < 90
        target = urlsplit(self.path)
        query = parse_qsl(target.query, keep_blank_values=True, strict_parsing=True)
        encoded = "&".join(quote(k, safe="") + "=" + quote(v, safe="") for k, v in sorted(query))
        assert encoded == target.query and target.path == quote(unquote(target.path))
        names = ["host", "x-amz-content-sha256", "x-amz-date", "x-amz-security-token"]
        signed = ";".join(names)
        assert self.headers["x-amz-security-token"] == TOKEN
        assert self.headers["host"] == f"{self.server.host}:{self.server.server_port}"
        payload = sha256(body).hexdigest()
        assert self.headers["x-amz-content-sha256"] == payload
        fields = "".join(f"{key}:{self.headers[key].strip()}\n" for key in names)
        canonical = "\n".join((self.command, target.path, encoded, fields, signed, payload))
        scope = f"{stamp[:8]}/{REGION}/s3/aws4_request"
        text = "\n".join(("AWS4-HMAC-SHA256", stamp, scope, sha256(canonical.encode()).hexdigest()))
        signature = hmac.new(signing_key(stamp[:8]), text.encode(), "sha256").hexdigest()
        expected = f"AWS4-HMAC-SHA256 Credential={ACCESS}/{scope}, SignedHeaders={signed}, Signature={signature}"
        assert hmac.compare_digest(self.headers["Authorization"], expected), "signature mismatch"
        assert target.path.startswith("/" + BUCKET + "/")
        return unquote(target.path[len(BUCKET) + 2:]), dict(query)

    def handle_object(self):
        value = self.rfile.read(int(self.headers["Content-Length"]))
        key, query = self.verify(value)
        store = self.server
        store.visits.append((self.command, key, query))
        fault = store.fault
        if fault == "403":
            return self.reply(f"<Error>private: {SECRET}</Error>", 403)
        if fault == "stall":
            store.blocked.set()
            store.release.wait(15)
            return
        if fault == "delay":
            time.sleep(2)
            return
        if self.command == "GET" and not key:
            assert query["encoding-type"] == "url" and query["list-type"] == "2"
            prefix = query["prefix"]
            assert prefix.startswith(PREFIX + "snapshots/lobby/")
            # Force pagination. Include nearby files that must not be pruned.
            values = [name for name in sorted(store.objects) if name.startswith(prefix)]
            if "continuation-token" not in query:
                return self.reply("<ListBucketResult><IsTruncated>true</IsTruncated>"
                                  "<NextContinuationToken>another/page+2==&amp;cursor</NextContinuationToken>"
                                  "</ListBucketResult>")
            assert query["continuation-token"] == CONTINUATION
            if fault == "broken-list":
                return self.reply("<ListBucketResult><IsTruncated>true</IsTruncated></ListBucketResult>")
            contents = "".join(f"<Contents><Key>{quote(name)}</Key><Size>{len(store.objects[name])}</Size></Contents>"
                               for name in values)
            return self.reply(f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                              f"{contents}<IsTruncated>false</IsTruncated></ListBucketResult>")
        content = key.startswith(PREFIX + "objects/lobby/")
        assert content or key.startswith(PREFIX + "snapshots/lobby/") and key.endswith(".rfb")
        if self.command == "HEAD":
            assert content
            return self.reply(store.objects[key]) if key in store.objects else self.reply(status=404)
        if self.command == "POST" and query == {"uploads": ""}:
            store.parts.clear()
            return self.reply("<InitiateMultipartUploadResult><UploadId>id/with+special==&amp;end</UploadId>"
                              "</InitiateMultipartUploadResult>")
        if "uploadId" in query:
            assert query["uploadId"] == UPLOAD
            if self.command == "DELETE":
                store.aborts += 1
                store.parts.clear()
                return self.reply(status=204)
            if self.command == "PUT":
                part = int(query["partNumber"])
                store.parts[part] = value
                return self.reply(ETag=f'"tag-{part}"')
            assert self.command == "POST"
            manifest = ElementTree.fromstring(value)
            assert manifest.tag == "CompleteMultipartUpload"
            assert len(manifest) == len(store.parts) == 2
            for index, part in enumerate(manifest, 1):
                assert part.findtext("PartNumber") == str(index)
                assert part.findtext("ETag") == f'"tag-{index}"'
            assert len(store.parts[1]) == 16 * 1024 * 1024
            if fault == "completion":
                return self.reply("    <Error><Code>InternalError</Code></Error>")
            store.objects[key] = b"".join(store.parts.values())
            store.parts.clear()
            return self.reply("<CompleteMultipartUploadResult><ETag>done</ETag></CompleteMultipartUploadResult>")
        if self.command == "PUT":
            assert not query
            if content:
                assert value == b"" or sha256(value).hexdigest() == key.split("/")[-1]
            store.objects[key] = value
            return self.reply()
        if self.command == "DELETE":
            assert not query and (content or Path(key).stem.isdecimal())
            del store.objects[key]
            return self.reply(status=204)
        assert self.command == "GET"
        if key not in store.objects:
            return self.reply(status=404)
        data = store.objects[key]
        if fault == "corrupt" or fault == "bad-object" and content and data:
            data = data[:-1] + bytes([data[-1] ^ 1])
        return self.reply(data)

    def operation(self):
        try:
            self.handle_object()
        except (BrokenPipeError, ConnectionResetError):
            return
        except BaseException as exc:
            self.server.errors.append(exc)
            self.reply(status=500)

    do_GET = do_HEAD = do_POST = do_DELETE = do_PUT = operation


def exercise(binary, root, server):
    port = free_range(3)
    game = root / "game"
    game.mkdir()
    progress = game / "progress"
    progress.write_text("first")
    settings = f"""managed_servers={{lobby={{directory='game', {command()}}}}},
        backups={{directory='snapshots', interval_ms=0, keep=2, max_bytes=33554432, max_files=40,
                  s3={{bucket='{BUCKET}', region='{REGION}', prefix='{PREFIX}', session_token_env='TEST_SESSION',
                      endpoint='http://127.0.0.1:{server.server_port}', timeout_ms=1500}}}}"""
    p = Proxy(binary, root, port, f"lobby='127.0.0.1:{port + 2}'", "lobby", settings)
    p.env.update(RIFT_BACKUP_ACCESS_KEY=ACCESS, RIFT_BACKUP_SECRET_KEY=SECRET)
    p.check(False)
    p.env.update(TEST_SESSION=TOKEN)
    for old, new in (("http://127.0.0.1", "http://example.test"), (BUCKET, "bad/bucket"),
                     ("timeout_ms=1500", "ca='ca.pem'"),
                     (PREFIX, "test/../other"), (REGION, "a/b"), ("timeout_ms=1500", "path_style=false")):
        p.path.write_text(p.source.replace(old, new))
        p.check(False)
    p.path.write_text(p.source)
    p.check()
    assert not server.visits
    store = root / "snapshots" / "lobby"

    def job(line, failure=False):
        p.request(line)
        result = wait_job(p, "lobby", failed=failure)
        assert not server.errors, server.errors
        return result

    with p.running():
        p.request("start lobby")
        p.wait("lobby", "running")
        p.request("stop lobby")
        p.wait("lobby", "stopped")
        assert job("backup lobby refresh")["s3"] == {"refreshed": True, "snapshots": []}
        first = job("backup lobby")
        first_id = first["snapshots"][0]["id"]
        assert first["s3"]["snapshots"][0]["id"] == first_id
        key, = [name for name in server.objects if name.endswith(".rfb")]
        initial_content = {name for name in server.objects if name.startswith(PREFIX + "objects/lobby/")}
        assert initial_content
        first_hash = sha256(b"first").hexdigest()
        first_key = PREFIX + "objects/lobby/" + first_hash[:2] + "/" + first_hash
        assert first_key in initial_content
        folder = key.rsplit("/", 1)[0] + "/"
        assert server.objects[key] == (store / f"{first_id}.rfb").read_bytes()
        untouched = {folder + suffix: b"other" for suffix in ("misc", "00001.rfb", "sub/1.rfb", "name.rfb")}
        server.objects.update(untouched)
        progress.write_text("second")
        server.fault = "403"
        second = job("backup lobby", True)
        second_id = second["snapshots"][0]["id"]
        assert "403" in second["last_error"] and second_id != first_id
        assert key in server.objects and (store / f"{second_id}.rfb").is_file()
        server.fault = ""
        job("backup lobby upload " + second_id)
        assert len(server.objects) == 6 + len(initial_content) + 1
        for content in initial_content:
            assert sum(method == "PUT" and name == content for method, name, _ in server.visits) == 1
        server.fault = "broken-list"
        job("backup lobby refresh", True)
        assert key in server.objects
        print("ok: SigV4, session credentials, percent encoding, pagination and retry after rejection")

        progress.write_text("third")
        payload = game / "large"
        payload.write_bytes(bytes(range(256)) * 66048)
        server.fault = "completion"
        third = job("backup lobby", True)
        third_id = third["snapshots"][0]["id"]
        assert server.aborts == 1 and not server.parts and key in server.objects
        server.fault = ""
        uploaded = job("backup lobby upload")
        assert uploaded["s3"]["snapshots"][0]["id"] == third_id
        assert key not in server.objects and first_key not in server.objects
        assert len(server.objects) == 6 + len(initial_content) + 2
        assert untouched.items() <= server.objects.items()
        assert server.objects[folder + third_id + ".rfb"] == (store / f"{third_id}.rfb").read_bytes()
        print("ok: multipart upload, embedded completion failure, abort and selective retention")

    for path in [*store.glob("*.rfb"), *store.glob("objects/*/*")]:
        path.unlink()
    payload.unlink()
    progress.write_text("unpublished")
    with p.running():
        assert not backup_status(p, "lobby")["snapshots"]
        ids = job("backup lobby refresh")["s3"]["snapshots"]
        assert [x["id"] for x in ids] == [third_id, second_id]
        server.fault = "corrupt"
        job("restore lobby s3 latest", True)
        assert progress.read_text() == "unpublished" and not payload.exists()
        server.fault = "bad-object"
        job("restore lobby s3 latest", True)
        assert progress.read_text() == "unpublished" and not payload.exists()
        server.fault = ""
        job("restore lobby s3 latest")
        assert progress.read_text() == "third" and payload.stat().st_size == 66048 * 256
        job("restore lobby s3 " + second_id)
        assert progress.read_text() == "second" and not payload.exists()
        p.request("restore lobby s3 ../test", success=False)
        job("backups forget lobby " + third_id)
        assert folder + third_id + ".rfb" not in server.objects
        assert folder + second_id + ".rfb" in server.objects
        job("backups forget lobby all")
        assert server.objects == untouched
        server.fault = "delay"
        failed = job("backup lobby refresh", True)
        assert "timed out" in failed["last_error"]
        assert not list(store.glob(".rift-write-*"))
        for secret in (ACCESS, SECRET, TOKEN):
            assert secret not in p.log.read_text() and secret not in json.dumps(failed)
        print("ok: loss of local copies, corruption, remote restores, timeout and credential redaction")

    p.path.write_text(p.source.replace("timeout_ms=1500", "timeout_ms=120000"))
    server.fault = "stall"
    try:
        with p.running():
            p.request("backup lobby refresh")
            assert server.blocked.wait(5)
            start = time.monotonic()
        assert time.monotonic() - start < 5
    finally:
        server.release.set()
    print("ok: drain cancels an outstanding S3 connection before the request timeout")


def exercise_tls(binary, root, server):
    base = free_range(3)
    game = root / "game"
    game.mkdir()
    progress = game / "progress"
    progress.write_text("before")
    settings = f"""managed_servers={{lobby={{directory='game', {command()}}}}},
        backups={{directory='snapshots', interval_ms=0, s3={{bucket='{BUCKET}', region='{REGION}', prefix='{PREFIX}',
            session_token_env='TEST_SESSION', ca='ca.pem', timeout_ms=5000,
            endpoint='https://127.0.0.1:{server.server_port}'}}}}"""
    p = Proxy(binary, root, base, f"lobby='127.0.0.1:{base+2}'", "lobby", settings)
    p.env.update(RIFT_BACKUP_ACCESS_KEY=ACCESS, RIFT_BACKUP_SECRET_KEY=SECRET, TEST_SESSION=TOKEN)
    for invalid in ("absent.pem", "storage.pem", "storage.key"):
        p.path.write_text(p.source.replace("ca.pem", invalid))
        p.check(False)
    p.path.write_text(p.source.replace("ca.pem", "other/ca.pem"))
    with p.running():
        p.request("start lobby")
        p.wait("lobby", "running")
        p.request("stop lobby")
        p.wait("lobby", "stopped")
        p.request("backup lobby refresh")
        failed = wait_job(p, "lobby", failed=True)
        assert "certificate validation" in failed["last_error"], failed
        assert not server.visits
    p.path.write_text(p.source)
    with p.running():
        p.request("backup lobby")
        status = wait_job(p, "lobby")
        assert status["s3"]["snapshots"][0]["id"] == status["snapshots"][0]["id"]
        assert server.names and all(name is None for name in server.names), server.names
    server.host = "localhost"
    server.names.clear()
    p.path.write_text(p.source.replace("https://127.0.0.1", "https://localhost"))
    progress.write_text("after")
    with p.running():
        p.request("restore lobby s3 latest")
        wait_job(p, "lobby")
        assert progress.read_text() == "before"
        assert server.names and all(name == "localhost" for name in server.names), server.names
    print("ok: verified HTTPS backup and restore by IP and DNS name, SNI, private CA isolation and rejected leaves")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("rift"))
    parser.add_argument("--tls", action="store_true", help="use a private test CA from the QUIC fixtures")
    args = parser.parse_args()
    with TemporaryDirectory() as temp, Bucket() as server:
        root = Path(temp)
        if args.tls:
            from bus_gyr import identities
            identities(root, ["storage"])
            (root / "other").mkdir()
            identities(root / "other", [])
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(root / "storage.pem", root / "storage.key")
            context.sni_callback = lambda sock, name, ctx: server.names.append(name)
            server.socket = context.wrap_socket(server.socket, server_side=True)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            check = exercise_tls if args.tls else exercise
            check(args.binary.resolve(strict=True), root, server)
        finally:
            server.shutdown()
            worker.join()
            if server.errors:
                raise server.errors[0]


if __name__ == "__main__":
    main()
