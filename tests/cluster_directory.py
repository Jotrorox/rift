#!/usr/bin/env python3
"""Rebuild a local SQL directory from a portable Raft backup.

The optional server tests need fresh, disposable databases. See docs/development.md.
"""
import argparse
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess

from bus_gyr import HOST, network
from cluster_gyr import eventually
from cluster_membership import config, converge
from cluster_operations import restore
from proxy import Backend, Player, offline


def materialized(path, count):
    with closing(sqlite3.connect(path)) as sql:
        rows = sql.execute("SELECT slot,format,payload FROM rift_state WHERE slot>=4 ORDER BY slot")
        found = {}
        for i, (slot, version, text) in enumerate(rows):
            payload = base64.b64decode(text, validate=True)
            assert slot == i + 4 and version == 2 and int.from_bytes(payload[:4], "big") == i
            name, _ip, _server, language = payload[44:-4].split(b"\0")
            assert offline(name.decode()).bytes == payload[4:20]
            found[name.decode()] = language.decode()
        assert found.keys() == {f"Mirror{i}" for i in range(count)}
        assert sql.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return found


async def exercise(seed, target, backend, db, count):
    seed.start(config(seed, [seed], backend))
    await converge([seed], {seed.name: "voter"})

    def visit(i):
        with closing(Player(seed.game, f"Mirror{i}", 774)) as player:
            player.echo(b"checkpoint")

    with ThreadPoolExecutor(8) as clients:
        list(clients.map(visit, range(count)))
    await eventually(lambda: seed.command("cluster"), lambda row: row["claims"]["active"] == 0)
    seed.command("language Mirror0 de_DE")
    archive = seed.root / "portable.rift"
    subprocess.run([seed.binary, "admin", "--address", f"{HOST}:{seed.admin}",
                    "cluster", "backup", archive.name], cwd=seed.root, env=seed.env,
                   check=True, capture_output=True, timeout=30)
    seed.stop()

    options = f"backend='{db}',permissions=false"
    if db != "sqlite":
        options += f",url_env='RIFT_TEST_{db.upper()}_URL'"
        if ca := os.environ.get("RIFT_TEST_DATABASE_CA"):
            options += f",ca={json.dumps(str(Path(ca).resolve()))}"
    fresh = config(target, [target], backend, group="restored", bootstrap=False)
    fresh = fresh.replace("return {", f"return {{ database={{{options}}},")
    target.config.write_text(fresh)
    destination = target.root / f"state-{target.name}"
    destination.rmdir()
    restore(target, archive, destination, "restored", True)

    # First restore populates a blank mirror. The second startup folds a
    # later log entry over the same checkpoint and upserts existing rows.
    for attempt in range(2):
        target.start(fresh)
        await converge([target], {target.name: "voter"})
        if not attempt:
            target.command(f"language Mirror{count - 1} fr_CA")
        await eventually(target.metrics, lambda r: r["rift_cluster_directory_pending_rows"] == 0, timeout=45)
        assert target.command("directory Mirror0")["player"]["language"] == "de_DE"
        assert target.command(f"directory Mirror{count - 1}")["player"]["language"] == "fr_CA"
        target.stop()
        exported = target.root / f"directory-{attempt}.sqlite3"
        subprocess.run([target.binary, "database", "copy", "--to", exported, target.config],
                       cwd=target.root, env=target.env, check=True, capture_output=True, timeout=60)
        rows = materialized(exported, count)
        assert rows["Mirror0"] == "de_DE" and rows[f"Mirror{count - 1}"] == "fr_CA"
    print(f"ok: {db} Raft snapshot, {count} accounts, language change, repeated projection and copy")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--postgres", action="store_true")
    parser.add_argument("--mariadb", action="store_true")
    parser.add_argument("--players", type=int, default=513)
    args = parser.parse_args()
    if not __debug__ or not 2 <= args.players <= 100000:
        parser.error("enable assertions and choose 2 to 100000 players")
    for db in ("sqlite", "postgres", "mariadb"):
        if db == "sqlite" or getattr(args, db):
            with closing(Backend("lobby")) as backend, network(args.binary.resolve(), ["seed", "fresh"]) as nodes:
                asyncio.run(exercise(*nodes, backend, db, args.players))


if __name__ == "__main__":
    main()
