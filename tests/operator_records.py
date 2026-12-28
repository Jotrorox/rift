#!/usr/bin/env python3
"""Check operator records on read-only deployments and with explicit storage."""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile

from admin_gyr import OBSERVER, VARIABLES, configuration, digest, run


def chosen(directory):
    return configuration(extra=f"records_directory={directory},")


def revisions(proxy):
    return [entry["revision"] for entry in proxy.cli("history")["revisions"]]


def exercise(proxy, source):
    changed = source + "-- second deployment\n"
    proxy.command("maintenance on", OBSERVER, expected=403)
    events = proxy.http("/api/audit")["events"]
    assert any(e["action"] == "maintenance" and e["status"] == 403 for e in events), events
    proxy.path.write_text(changed)
    assert proxy.command("reload")["ok"]
    assert revisions(proxy) == [digest(changed), digest(source)]
    assert proxy.http("/api/history/" + digest(source))["source"] == source
    return changed


def volatile(binary, root):
    root.mkdir()
    source = chosen("false")
    with run(binary, root, source) as proxy:
        assert proxy.cli("history")["durable"] is False
        changed = exercise(proxy, source)
        assert proxy.cli("config", "rollback", digest(source), digest(changed))["applied"]
        assert proxy.path.read_text() == source
        proxy.save(chosen("'new-path'"), digest(source), expected=400)
        assert not (root / "new-path").exists()
        # The spare slot for a pending edit must not consume a retained
        # revision, or leave stale bodies behind when the ring wraps.
        current = source
        for index in range(66):
            update = source + f"-- deployment {index}\n"
            assert proxy.save(update, digest(current))["applied"]
            current = update
        kept = revisions(proxy)
        assert len(kept) == 64 and kept[0] == digest(current)
        assert kept[-1] == digest(source + "-- deployment 2\n")
        assert proxy.http("/api/history/" + kept[-1])["source"] == source + "-- deployment 2\n"
        proxy.http("/api/history/" + digest(source), expected=404)
        for _ in range(1024):
            proxy.command("maintenance on", OBSERVER, expected=403)
        events = proxy.http("/api/audit")["events"]
        assert 1 < len(events) < 1024 and all(e["status"] == 403 for e in events), len(events)
    assert not (root / "rift.lua.records").exists()
    with run(binary, root, current) as proxy:
        assert revisions(proxy) == [digest(current)]
        assert not any(e["action"] == "maintenance" for e in proxy.http("/api/audit")["events"])
    print("ok: in-memory audit tail, rollback, 64 retained sources, restart and directory guard")


def external(binary, root):
    root.mkdir()
    storage = root / "logs"
    source = chosen("'logs'")
    with run(binary, root, source) as proxy:
        changed = exercise(proxy, source)
        assert proxy.http("/api/history")["durable"] is True
        assert (storage / "deployment").is_file()
        assert (storage / "audit.jsonl").is_file()
        assert (storage / (digest(source) + ".lua")).read_text() == source
        proxy.save(chosen("false"), digest(changed), expected=400)
        result = subprocess.run([binary, "check", "--strict", proxy.path], cwd=root,
                                env=os.environ | VARIABLES, capture_output=True, timeout=20)
        assert result.returncode == 0, (result.stderr, result.stdout)
    assert not (root / "rift.lua.records").exists()
    with run(binary, root, changed) as proxy:
        assert revisions(proxy) == [digest(changed), digest(source)]
        assert proxy.cli("config", "rollback", digest(source), digest(changed))["applied"]
    # A configured destination must never be silently discarded, even when
    # replaced by a file. The default destination rejects invalid trees too.
    bad = root / "blocked"
    bad.write_text("unchanged")
    path = root / "rift.lua"
    for text in (chosen("'blocked'"), chosen("''"), chosen("123"), chosen("true"),
                 chosen("'a\\nb'"), chosen("'logs'").replace("admin = {", "admin = {records_directory=false,")):
        path.write_text(text)
        result = subprocess.run([binary, "--config", path], cwd=root, env=os.environ | VARIABLES,
                                capture_output=True, timeout=10)
        assert result.returncode == 1 and b"record" in result.stderr, result
    assert bad.read_text() == "unchanged"
    print("ok: records_directory persistence, strict host checks, conflicts and invalid destinations")


def readonly(binary, root):
    root.mkdir()
    path = root / "rift.lua"
    path.touch()
    (root / "run.log").touch()
    root.chmod(0o555)
    try:
        # The running service may read its source and write to pre-opened
        # files. Its account cannot create a sibling directory or rename a file.
        if os.access(root, os.W_OK):
            print("skip: current account can write a mode 0555 directory")
            return
        source = configuration()
        with run(binary, root, source) as proxy:
            changed = exercise(proxy, source)
            assert b"records are in memory" in proxy.log.read_bytes()
            assert proxy.http("/api/config")["source"] == changed
            assert not (root / "rift.lua.records").exists()
        source = chosen("'../persistent'")
        with run(binary, root, source) as proxy:
            exercise(proxy, source)
            assert (root.parent / "persistent" / "audit.jsonl").is_file()
        print("ok: read-only configuration directory with default and explicit records")
    finally:
        root.chmod(0o755)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    binary = parser.parse_args().binary.resolve()
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        volatile(binary, root / "volatile")
        external(binary, root / "external")
        readonly(binary, root / "locked")


if __name__ == "__main__":
    main()
