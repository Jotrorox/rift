#!/usr/bin/env python3
"""Exercise instance databases through Rift's public CLI and authenticated API.

    python3 tests/database_gyr.py --binary ./rift

Use --postgres or --mariadb to also test an empty, disposable server database.
Set RIFT_TEST_POSTGRES_URL or RIFT_TEST_MARIADB_URL and optionally
RIFT_TEST_DATABASE_CA. The server tests create and populate rift_state.
"""
import argparse
from contextlib import closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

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


def run(proxy, *args, success=False):
    result = subprocess.run([proxy.binary, *args, proxy.path], cwd=proxy.root,
                            env=proxy.env, capture_output=True, timeout=15)
    out = (result.stdout + result.stderr).decode(errors="replace")
    assert (result.returncode == 0) == success, (args, result.returncode, out)
    assert result.returncode in (0, 1, 2), (args, result.returncode, out)
    return out


def copy(proxy, direction, path, *, replace=False, success=True):
    return run(proxy, "database", "copy", direction, path,
               *(["--replace"] if replace else []), success=success)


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
            proxy.request()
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


def check_directory(owner, root, backend):
    # Exercise the actual Join Game hook. A fresh registration should be
    # immediately visible to Lua, and changing its preferred language should
    # affect the current session without losing the client-reported locale.
    server = Backend("lobby")
    try:
        extra = """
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
        assert [x[0] for x in rows(image)] == [1, 2, 4, 5]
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
            db.execute("UPDATE rift_state SET payload='AAE=' WHERE slot=5")
            db.commit()
        owner.check(valid=False)
        owner.path.write_text(owner.source)
        assert not server.errors, server.errors
    finally:
        server.close()
    print(f"ok: {backend} player history, Lua lookup, search, language, copy and corruption handling")


def exercise(binary, root, backend):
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
            active.kill()
            assert active.wait(timeout=5) != 0
            wait_ready(standby, waiting)
            restored(standby)
            assert standby.request("perms check Alice latest")["message"].endswith(" = true")
            standby.request("shutdown")
            assert waiting.wait(timeout=8) == 0, standby.log.read_text()
    with owner.running():
        restored(owner)
    copy(owner, "--to", snapshot)
    image = rows(snapshot)
    assert [(i, f) for i, f, _ in image] == [(1, 1), (2, 1)], image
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
    print(f"ok: {backend} durability, ownership, standby takeover and transactional copies")
    check_directory(owner, root, backend)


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
    args = parser.parse_args()
    if not __debug__:
        parser.error("assertions must be enabled")
    binary = args.binary.resolve()
    with TemporaryDirectory(prefix="rift-db-errors-") as work:
        check_errors(binary, Path(work))
    with TemporaryDirectory(prefix="rift-db-optional-") as work:
        check_optional_stores(binary, Path(work))
    for backend in ("sqlite", "postgres", "mariadb"):
        if backend == "sqlite" or getattr(args, backend):
            with TemporaryDirectory(prefix="rift-db-") as work:
                exercise(binary, Path(work), backend)


if __name__ == "__main__":
    main()
