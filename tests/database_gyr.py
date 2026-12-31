#!/usr/bin/env python3
"""Exercise instance databases through Rift's public CLI and authenticated API.

    python3 tests/database_gyr.py --binary ./rift

Use --postgres or --mariadb to also test an empty, disposable server database.
Set RIFT_TEST_POSTGRES_URL or RIFT_TEST_MARIADB_URL and optionally
RIFT_TEST_DATABASE_CA. The server tests create and populate rift_state.
"""
import argparse
import base64
from contextlib import closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import random
import shutil
import socket
import sqlite3
import struct
import subprocess
from tempfile import TemporaryDirectory
import threading

from managed_gyr import Proxy, await_condition, free_range
from proxy import Backend, offline


def controller(binary, root, port, first, settings, env=None):
    root.mkdir(exist_ok=True)
    # Zero initial registrations and a manual recipe. No game process should
    # run, even while we deliberately crash or fence a controller.
    opts = f"""database={{{settings}}}, service_groups={{arena={{
        instances=0,port_range={{{first},{first + 1}}},command={{"unstarted"}}
    }}}}"""
    proxy = Proxy(binary, root, port, "", "arena", opts)
    if env:
        proxy.env.update(env)
    return proxy


def run(proxy, *args, success=False, timeout=15):
    result = subprocess.run([proxy.binary, *args, proxy.path], cwd=proxy.root,
                            env=proxy.env, capture_output=True, timeout=timeout)
    out = (result.stdout + result.stderr).decode(errors="replace")
    assert (result.returncode == 0) == success, (args, result.returncode, out)
    assert result.returncode in (0, 1, 2), (args, result.returncode, out)
    return out


def copy(proxy, direction, path, *, replace=False, success=True, timeout=15):
    return run(proxy, "database", "copy", direction, path,
               *(["--replace"] if replace else []), success=success, timeout=timeout)


@contextmanager
def process(proxy):
    with proxy.log.open("ab") as log:
        proc = subprocess.Popen([proxy.binary, "--config", proxy.path], cwd=proxy.root,
                                env=proxy.env, stdout=log, stderr=subprocess.STDOUT)
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def wait_ready(proxy, proc):
    def ready():
        assert proc.poll() is None, proxy.log.read_text()
        try:
            if proxy.request(endpoint="/api/status")["admission"] == "startup":
                return False
            with socket.create_connection(("127.0.0.1", proxy.front), timeout=1):
                return True
        except (OSError, http.client.HTTPException):
            return False

    await_condition(ready, timeout=12)


def wait_standby(proxy, proc):
    def waiting():
        assert proc.poll() is None, proxy.log.read_text()
        return "standing by" in proxy.log.read_text()

    await_condition(waiting, timeout=10)
    for port in (proxy.front, proxy.admin):
        with socket.socket() as sock:
            assert sock.connect_ex(("127.0.0.1", port)) != 0, "standby opened a listener"


def rows(path):
    assert path.is_file()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return db.execute("SELECT slot,format,payload FROM rift_state ORDER BY slot").fetchall()


def restored(proxy):
    assert proxy.request()["groups"][0]["instances"] == 1
    assert proxy.state("arena")["state"] == "stopped"
    assert proxy.request("perms check Alice first")["message"].endswith(" = true")


def archive_permissions(proxy):
    # Force multiple numbered audit pages in every SQL backend. The live
    # notification for this import holds only a small subset of the edit.
    rng = random.Random(427)
    keys = [f"audit.{rng.randbytes(64).hex()}" for _ in range(3500)]
    data = {"groups": {"audit": {"nodes": [{"key": key} for key in keys]}}}
    (proxy.root / "audit.json").write_text(json.dumps(data))
    proxy.request("perms import audit.json")
    event, = proxy.request(endpoint="/api/perms/audit?limit=1")["events"]
    assert not event.get("ops_truncated")
    assert {op["after"]["key"] for op in event["ops"] if op["op"] == "node"} == set(keys)
    return event


def verify_archive_rows(image, other):
    assert [(i, f) for i, f, _ in image[:len(other)]] == other
    pages = image[len(other):]
    assert len(pages) >= 2
    for page, (slot, version, data) in enumerate(pages):
        assert slot == 4194308 + page and version == 3 and data.startswith(f"{page}\n")


def check_directory(owner, root, backend):
    # Exercise the actual Join Game hook. A fresh registration should be
    # immediately visible to Lua, and changing its preferred language should
    # affect the current session without losing the client-reported locale.
    server = Backend("lobby")
    try:
        extra = """
        authentication={allow_offline_hooks=true},
        on_join=function(ctx)
          local dir = rift.players
          local entry = assert(dir.lookup(ctx.uuid))
          assert(entry.name == ctx.name and entry.online)
          assert(entry.last_server == "lobby")
          assert(dir.search(string.sub(ctx.name, 1, 2), 1)[1].uuid == ctx.uuid)
          if not entry.language then
            assert(dir.set_language(ctx.name, "fr_CA"))
          end
        end,
        """
        config = (owner.source.replace("backends={}", f"backends={{lobby='127.0.0.1:{server.port}'}}")
                  .replace("public='arena'", "public='lobby'")
                  .replace("shutdown_timeout_ms=1000,", "shutdown_timeout_ms=1000," + extra))
        owner.path.write_text(config)
        owner.check()
        with owner.running():
            owner.request("directory Nobody", success=False)
            owner.request("language Nobody en_US", success=False)
            with closing(owner.player("Alicia")) as player:
                assert player.where() == "lobby"
                alice = owner.request("directory alicia")["player"]
                assert alice["online"] and alice["language"] == "fr_CA", (alice, owner.log.read_text())
                assert alice["last_server"] == "lobby" and alice["last_ip"] == "127.0.0.1"
                assert alice["uuid"] == str(offline("Alicia")), alice
                assert owner.request(endpoint="/api/directory/" + alice["uuid"])["player"] == alice
                owner.request("language Alicia de-DE")
                assert owner.request("players")["players"][0]["language"] == "de-DE"
                owner.request("language Alicia invalid/tag", success=False)
            await_condition(lambda: not owner.request("directory Alicia")["player"]["online"])
            with closing(owner.player("Alex")) as player:
                assert player.where() == "lobby"
            await_condition(lambda: not owner.request("directory Alex")["player"]["online"])
            entries = owner.request("directory search AL 2")["players"]
            assert [entry["name"] for entry in entries] == ["Alex", "Alicia"]
            owner.request("directory search AL 101", success=False)
            owner.request("language Alex default")
            assert owner.request("directory Alex")["player"]["language"] is None
        with owner.running():
            persisted = owner.request(endpoint="/api/directory")["players"]
            assert len(persisted) == 2, persisted
            entry = owner.request("directory " + offline("Alicia").hex)["player"]
            assert not entry["online"] and entry["language"] == "de-DE"
            assert entry["first_seen"] == alice["first_seen"] <= entry["last_seen"]
            with closing(owner.player("Alicia")) as player:
                assert player.where() == "lobby"
                assert owner.request("players")["players"][0]["language"] == "de-DE"
        image = root / "directory.db"
        copy(owner, "--to", image)
        verify_archive_rows(rows(image), [(1, 1), (2, 1), (4, 2), (5, 2)])
        start = config.index("database={")
        end = config.index("}, service_groups", start)
        cloned = config[:start] + f"database={{backend='sqlite',file={json.dumps(str(image))}" + config[end:]
        owner.path.write_text(cloned)
        owner.check()
        with owner.running():
            assert owner.request("directory Alicia")["player"]["language"] == "de-DE"
            private = cloned.replace("shutdown_timeout_ms=1000,", "shutdown_timeout_ms=1000,players={record_ip=false},")
            owner.path.write_text(private)
            owner.request("reload")
            with closing(owner.player("Alicia")) as player:
                assert player.where() == "lobby"
                row = owner.request("directory Alicia")["player"]
                assert row["last_ip"] == "" and row["language"] == "de-DE"
        with owner.running():
            row = owner.request("directory Alicia")["player"]
            assert row["last_ip"] == "" and row["first_seen"] == alice["first_seen"]
        owner.path.write_text(private.replace("record_ip=false", "record_ip=1"))
        owner.check(valid=False)
        owner.path.write_text(private)
        with closing(sqlite3.connect(image)) as db:
            db.execute("UPDATE rift_state SET format=1 WHERE slot=5")
            db.commit()
        owner.check(valid=False)
        with closing(sqlite3.connect(image)) as db:
            db.execute("UPDATE rift_state SET format=2, payload='AAE=' WHERE slot=5")
            db.commit()
        owner.check(valid=False)
        owner.path.write_text(owner.source)
        assert not server.errors, server.errors
    finally:
        server.close()
    print(f"ok: {backend} player history, Lua lookup, search, language, copy and corruption handling")


def player_rows(count):
    """Make independently checksummed rows with time order different from slot order."""
    table = []
    for seed in range(256):
        x = seed
        for _ in range(8):
            x = (x >> 1) ^ (0x82F63B78 if x & 1 else 0)
        table.append(x)
    for i in range(count):
        name = f"Rider{i:08d}"
        # Two UUIDs share a folded name. The lower slot is the most recent.
        identity = offline(name)
        label = "dUP" if i == 1 else "Dup" if i == count - 2 else name
        stamp = count + 1 if i == 1 else i + 1
        data = (struct.pack(">I16sQQQ", i, identity.bytes, 1, 100, stamp) +
                label.encode() + b"\0\0lobby\0fr_CA")
        crc = 0xffffffff
        for byte in data:
            crc = (crc >> 8) ^ table[(crc ^ byte) & 255]
        value = base64.b64encode(data + struct.pack(">I", crc ^ 0xffffffff)).decode()
        yield i + 4, 2, value


def paged_directory(proxy, root, backend, count, make):
    source = root / "directory-source.sqlite3"
    with closing(sqlite3.connect(source)) as sql:
        sql.execute("CREATE TABLE rift_state(slot INTEGER PRIMARY KEY, format INTEGER NOT NULL, payload TEXT NOT NULL)")
        sql.executemany("INSERT INTO rift_state VALUES(?,?,?)", player_rows(count))
        sql.commit()
    verify_directory_copy(proxy, source, backend, count, make)


def verify_directory_copy(proxy, source, backend, count, make):
    timeout = max(60, count // 1000)
    startup = max(10, count // 5000)
    copy(proxy, "--from", source, replace=True, timeout=timeout)
    newest = f"Rider{count-1:08d}"
    with proxy.running(startup_timeout=startup):
        latest = proxy.request("directory")["players"]
        assert [p["name"] for p in latest[:2]] == ["dUP", newest], latest
        assert proxy.request("directory DUP")["player"]["uuid"] == str(offline("Rider00000001"))
        assert proxy.request("directory rider00000000")["player"]["last_server"] == "lobby"
        assert proxy.request("directory search ri 1")["players"][0]["name"] == newest
        proxy.request("language " + newest + " pl_PL")
    output = source.parent / "directory-copy.sqlite3"
    copy(proxy, "--to", output, timeout=timeout)
    clone = make("clone", proxy.front, f"backend='sqlite',file={json.dumps(str(output))}")
    with clone.running(startup_timeout=startup):
        assert clone.request("directory " + newest)["player"]["language"] == "pl_PL"
        assert clone.request("directory search du 2")["players"][0]["name"] == "dUP"
    with closing(sqlite3.connect(output)) as sql:
        assert sql.execute("SELECT COUNT(*) FROM rift_state WHERE slot>=4").fetchone() == (count,)
        # Fail after a whole page of inserts, then prove the prior directory
        # and the registration snapshot survived the transaction rollback.
        original = sql.execute("SELECT payload FROM rift_state WHERE slot IN (1,?) ORDER BY slot",
                               (count + 3,)).fetchall()
        assert len(original) == 2
        sql.execute("""CREATE TRIGGER reject_later_page BEFORE INSERT ON rift_state WHEN NEW.slot=4100
                     BEGIN SELECT RAISE(FAIL,'directory rollback'); END""")
        sql.commit()
        refused = copy(clone, "--from", source, replace=True, success=False, timeout=timeout)
        assert "instance database copy failed" in refused, refused
        assert sql.execute("SELECT COUNT(*) FROM rift_state WHERE slot>=4").fetchone() == (count,)
        assert sql.execute("SELECT payload FROM rift_state WHERE slot IN (1,?) ORDER BY slot",
                           (count + 3,)).fetchall() == original
        sql.execute("DROP TRIGGER reject_later_page")
        # Remove the last row of the first page. The missing key must be
        # caught even though the next query still returns a well-formed row.
        sql.execute("DELETE FROM rift_state WHERE slot=4099")
        sql.commit()
    rejected = run(clone, "check", timeout=startup)
    assert "unreadable or corrupt player directory" in rejected, rejected
    print(f"ok: {backend} paged import, lookup, recency, edit, copy, rollback and gap rejection ({count} rows)")


def check_sqlite_pages(binary, root):
    # Disabling the in-memory directory isolates the worker's own checks.
    # Even a sparse mirror must not hide a malformed row on a later page.
    base = free_range(4)
    proxy = controller(binary, root, base, base + 2, "backend='sqlite',players=false")
    db = root / "rift.sqlite3"
    with closing(sqlite3.connect(db)) as sql:
        sql.execute("CREATE TABLE rift_state(slot INTEGER PRIMARY KEY, format INTEGER NOT NULL, payload TEXT NOT NULL)")
        sql.executemany("INSERT INTO rift_state VALUES(?,?,?)", player_rows(8193))
        sql.commit()
        proxy.check()
        sql.execute("DELETE FROM rift_state WHERE slot=4099")
        sql.execute("UPDATE rift_state SET slot=4194307,format=1 WHERE slot=8196")
        sql.commit()
        assert "unsupported SQLite" in run(proxy, "check")
        sql.execute("UPDATE rift_state SET format=2,payload='' WHERE slot=4194307")
        sql.commit()
        assert "unsupported SQLite" in run(proxy, "check")
        sql.execute("UPDATE rift_state SET payload=? WHERE slot=4194307", ("A" * 345,))
        sql.commit()
        assert "unsupported SQLite" in run(proxy, "check")
        sql.execute("UPDATE rift_state SET slot=4194308,payload='AAE=' WHERE slot=4194307")
        sql.commit()
        assert "unsupported SQLite" in run(proxy, "check")
        # A damaged schema can lack the primary key. Put equal keys on
        # opposite sides of the first page boundary.
        sql.execute("DROP TABLE rift_state")
        sql.execute("CREATE TABLE rift_state(slot INTEGER, format INTEGER, payload TEXT)")
        sql.executemany("INSERT INTO rift_state VALUES(?,?,?)", player_rows(4096))
        sql.execute("INSERT INTO rift_state SELECT * FROM rift_state WHERE slot=4099")
        sql.commit()
        assert "unsupported SQLite" in run(proxy, "check")
    print("ok: SQLite validation checks later pages, sparse keys and the directory ceiling")


def exercise(binary, root, backend, count):
    base = free_range(8)
    db = root / "state" / "rift.sqlite3"
    env = {}
    if backend == "sqlite":
        cfg = f"backend='sqlite',file={json.dumps(str(db))}"
    else:
        env["DB_URL"] = os.environ[f"RIFT_TEST_{backend.upper()}_URL"]
        cfg = f"backend='{backend}',url_env='DB_URL'"
        if ca := os.environ.get("RIFT_TEST_DATABASE_CA"):
            cfg += f",ca={json.dumps(str(Path(ca).resolve()))}"

    def make(name, port, settings=cfg):
        return controller(binary, root / name, port, base + 6, settings, env)

    owner = make("owner", base)
    standby = make("standby", base + 2, cfg + ",standby=true")
    blocked = make("blocked", base + 4)
    owner.check()
    if backend == "postgres":
        unknown = make("missing-schema", base, cfg + ",schema='rift_absent_for_test'")
        assert "schema is missing" in run(unknown, "check")
    if backend == "sqlite":
        assert not db.parent.exists(), "check created a SQLite file or directory"
    else:
        # Importing into a populated database is deliberately disallowed.
        # The import also exercises SQL transaction and parameter handling.
        seed = make("seed", base, "backend='sqlite'")
        with seed.running():
            seed.request("perms user Bob permission set imported")
        out = copy(owner, "--from", seed.root / "rift.sqlite3")
        assert "copied instance database" in out

    snapshot = root / "export.db"
    with process(owner) as active:
        wait_ready(owner, active)
        if backend != "sqlite":
            assert owner.request("perms check Bob imported")["message"].endswith(" = true")
        assert not owner.request()["servers"]
        owner.request("create arena")
        owner.request("perms user Alice permission set first")
        owner.check()
        assert "already owned" in run(blocked, "--config")
        assert "already owned" in copy(blocked, "--to", snapshot, success=False)
        assert not snapshot.exists()
        owner.path.write_text(owner.source.replace(cfg, cfg + ",permissions=false"))
        owner.request("reload", success=False)
        owner.path.write_text(owner.source)
        restored(owner)
        with process(standby) as waiting:
            wait_standby(standby, waiting)
            # Ensure state is loaded after acquiring the lock, not when
            # standby first connects. A hard crash tests pipe EOF cleanup.
            owner.request("perms user Alice permission set latest")
            event = archive_permissions(owner)
            active.kill()
            assert active.wait(timeout=5) != 0
            wait_ready(standby, waiting)
            restored(standby)
            assert standby.request("perms check Alice latest")["message"].endswith(" = true")
            assert standby.request(endpoint="/api/perms/audit?limit=1")["events"] == [event]
            standby.request("shutdown")
            assert waiting.wait(timeout=8) == 0, standby.log.read_text()
    with owner.running():
        restored(owner)
    copy(owner, "--to", snapshot)
    image = rows(snapshot)
    verify_archive_rows(image, [(1, 1), (2, 1)])
    assert json.loads(image[0][2])["slots"][0]["name"] == "arena"
    if backend == "sqlite":
        assert image == rows(db)
        if os.name == "posix":
            assert not db.stat().st_mode & 0o077
            assert not snapshot.stat().st_mode & 0o077

    restored_db = make("restored", base, "backend='sqlite'")
    copy(restored_db, "--from", snapshot)
    target = restored_db.root / "rift.sqlite3"
    assert rows(target) == image
    assert "--replace" in copy(restored_db, "--from", snapshot, success=False)
    assert rows(target) == image
    with restored_db.running():
        restored(restored_db)
        assert restored_db.request(endpoint="/api/perms/audit?limit=1")["events"] == [event]
        restored_db.request("perms user Bob permission set unrelated")
    old = rows(target)
    assert old != image
    # Fail the second insert to prove a failed replace cannot publish half
    # a database even after deleting the pre-existing rows.
    with closing(sqlite3.connect(target)) as sql:
        sql.execute("""CREATE TRIGGER reject_insert BEFORE INSERT ON rift_state WHEN NEW.slot=2
                     BEGIN SELECT RAISE(FAIL,'test rollback'); END""")
        sql.commit()
    copy(restored_db, "--from", snapshot, replace=True, success=False)
    assert rows(target) == old
    with closing(sqlite3.connect(target)) as sql:
        sql.execute("DROP TRIGGER reject_insert")
        sql.commit()
    copy(restored_db, "--from", snapshot, replace=True)
    assert rows(target) == image
    print(f"ok: {backend} durability, ownership, multi-page permission audit, standby takeover and transactional copies")
    check_directory(owner, root, backend)
    paged_directory(owner, root, backend, count, make)


def check_errors(binary, root):
    base = free_range(4)
    proxy = controller(binary, root, base, base + 2, "backend='sqlite'")
    for invalid in (
        "backend='unknown'", "backend='sqlite',url_env='DB'",
        "backend='sqlite'}, managed_state='state.json', permissions={",
        "backend='sqlite'}, permissions={file='permissions.json'",
        "backend='postgres',schema='bad name'",
        "backend='mariadb',timeout_ms=0", "backend='postgres',url_env='invalid env'",
        "backend='postgres',url_env='RIFT_MISSING_DB'",
    ):
        proxy.path.write_text(proxy.source.replace("backend='sqlite'", invalid))
        proxy.check(valid=False)
    proxy.path.write_text(proxy.source.replace("backend='sqlite'", "backend='postgres',url_env='DB_URL'"))
    for url in ("postgres://a:TopSecret@127.0.0.1/db?sslmode=prefer",
                "postgres://a:TopSecret@host/db?sslmode=disable&sslmode=require",
                "postgres://a:TopSecret@host/db?target_session_attrs=unsupported",
                "postgres://a:TopSecret@host,,host/db",
                "postgres://a:TopSecret@host:5555,host:5556/db?port=4444",
                "postgres://a:TopSecret@/db?host=one,two,three&port=1,2",
                "postgres://a:TopSecret@/db?host=%2ftmp&sslmode=require",
                "mariadb://a:TopSecret@127.0.0.1/db", "postgres://a:TopSecret@host:0/db"):
        proxy.env["DB_URL"] = url
        error = run(proxy, "check")
        assert "invalid database connection URL" in error and "TopSecret" not in error, error
    proxy.path.write_text(proxy.source)
    db = root / "rift.sqlite3"
    assert not db.exists()
    missing = root / "missing.db"
    copy(proxy, "--from", missing, success=False)
    assert not missing.exists() and not db.exists()
    if os.name == "posix":
        db.symlink_to(missing)
        proxy.check(valid=False)
        run(proxy, "--config")
        assert not missing.exists()
        db.unlink()
        for suffix in (".lock", "-journal", "-wal", "-shm", "-gyr-lock"):
            side = Path(str(db) + suffix)
            side.symlink_to(missing)
            proxy.check(valid=False)
            run(proxy, "--config")
            assert not missing.exists() and not db.exists()
            side.unlink()
    with proxy.running():
        proxy.request("perms user Alice permission set first")
    # A failed durable write must stop the owner and preserve the last
    # acknowledged permission set. The test trigger affects only slot 2.
    before = rows(db)
    with closing(sqlite3.connect(db)) as sql:
        sql.execute("""CREATE TRIGGER readonly BEFORE INSERT ON rift_state WHEN NEW.slot=2
                     BEGIN SELECT RAISE(FAIL,'denied write'); END""")
        sql.commit()
    with process(proxy) as active:
        wait_ready(proxy, active)
        try:
            proxy.request("perms user Alice permission set lost", success=False)
        except (OSError, http.client.HTTPException):
            # A forced shutdown may close this very operator connection.
            pass
        assert active.wait(timeout=8) == 1, proxy.log.read_text()
        assert "database session failed" in proxy.log.read_text()
    assert rows(db) == before
    with closing(sqlite3.connect(db)) as sql:
        sql.execute("DROP TRIGGER readonly")
        sql.execute("UPDATE rift_state SET format=999 WHERE slot=2")
        sql.commit()
    before = rows(db)
    proxy.check(valid=False)
    run(proxy, "--config")
    assert rows(db) == before
    assert "unsupported" in copy(proxy, "--to", missing, success=False)
    assert not missing.exists()
    print("ok: database validation, secret redaction, path safety and version rejection")


def check_starter(binary, root):
    with closing(Backend("lobby")) as backend:
        proxy = Proxy(binary, root, free_range(2), "", "lobby", "")
        proxy.path.unlink()
        assert "rift.sqlite3" in run(proxy, "init", success=True)
        # Keep the generated storage settings and change only the test ports
        # and the operator socket needed to look up our player.
        starter = proxy.path.read_text()
        source = starter.replace("127.0.0.1:25565", f"127.0.0.1:{proxy.front}")
        source = source.replace("127.0.0.1:25566", f"127.0.0.1:{backend.port}")
        source = source.replace("return {", f"return {{\n    admin = {{listen='127.0.0.1:{proxy.admin}'}},")
        proxy.path.write_text(source)
        proxy.check()
        db = root / "rift.sqlite3"
        assert not db.exists()
        with proxy.running():
            with closing(proxy.player("Morgan")) as player:
                assert player.where() == "lobby"
                # Let a short-lived SQLite reader release its shared lock
                # while the controller is trying to commit a player edit.
                with closing(sqlite3.connect(db, check_same_thread=False)) as reader:
                    reader.execute("BEGIN")
                    assert reader.execute("SELECT COUNT(*) FROM rift_state WHERE slot>=4").fetchone() == (1,)
                    release = threading.Timer(0.08, reader.rollback)
                    release.start()
                    try:
                        proxy.request("language Morgan de_DE")
                    finally:
                        release.join()
        assert db.is_file()
        with proxy.running():
            assert proxy.request("directory Morgan")["player"]["language"] == "de_DE"

        # A standalone binary can still generate and run its own starter.
        # Losing the worker cannot silently switch an existing deployment
        # to a fresh in-memory directory.
        alone = root / "alone"
        alone.mkdir()
        proxy.binary = Path(shutil.copy2(binary, alone / binary.name))
        assert "rift-database" in run(proxy, "check", success=False)
        proxy.path = alone / "rift.lua"
        assert "memory" in run(proxy, "init", success=True)
        assert proxy.path.read_text().replace("-- database =", "database =") == starter
        proxy.check()
    print("ok: starter persists player history across restarts and handles standalone installation")


def check_optional_stores(binary, root):
    base = free_range(4)
    with closing(Backend("lobby")) as backend:
        cfg = """database={backend='sqlite',players=false,permissions=false},
                 permissions={file='permissions.json'}"""
        proxy = Proxy(binary, root, base, f"lobby='127.0.0.1:{backend.port}'", "lobby", cfg)
        proxy.check()
        with proxy.running():
            proxy.request("perms user Carol permission set local")
            with closing(proxy.player("Carol")) as player:
                assert player.where() == "lobby"
                assert not proxy.request("directory")["players"]
                proxy.request("language Carol nl", success=False)
        assert [x[0] for x in rows(root / "rift.sqlite3")] == [1]
        assert (root / "permissions.json").is_file()
        with proxy.running():
            assert proxy.request("perms check Carol local")["message"].endswith(" = true")
    print("ok: disabled player tracking and independent permission storage")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("./rift"))
    parser.add_argument("--postgres", action="store_true")
    parser.add_argument("--mariadb", action="store_true")
    parser.add_argument("--directory-rows", type=int, default=4097)
    args = parser.parse_args()
    if not 4097 <= args.directory_rows <= 4194304:
        parser.error("--directory-rows must be 4097 to 4194304")
    if not __debug__:
        parser.error("assertions must be enabled")
    binary = args.binary.resolve()
    with TemporaryDirectory(prefix="rift-db-errors-") as work:
        check_errors(binary, Path(work))
    with TemporaryDirectory(prefix="rift-db-init-") as work:
        check_starter(binary, Path(work))
    with TemporaryDirectory(prefix="rift-db-optional-") as work:
        check_optional_stores(binary, Path(work))
    with TemporaryDirectory(prefix="rift-db-pages-") as work:
        check_sqlite_pages(binary, Path(work))
    for backend in ("sqlite", "postgres", "mariadb"):
        if backend == "sqlite" or getattr(args, backend):
            with TemporaryDirectory(prefix="rift-db-") as work:
                exercise(binary, Path(work), backend, args.directory_rows)


if __name__ == "__main__":
    main()
