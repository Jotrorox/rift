#!/usr/bin/env python3
"""Exercise private stores through real LuaJIT workers, SQL and offline copies.

Use --postgres or --mariadb with the test URL of an empty disposable database.
"""
import argparse
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import struct
import subprocess
from tempfile import TemporaryDirectory

from plugins_persistent import check, config, console, eventually, ready_operator, running


LARGE = r'''
local s = rift.store
local value = string.rep("\0\255", 32768)
local initial = s.get("private", "boots")
if not initial then
    for i = 1, 129 do s.set("private", string.format("k%03d", i), tostring(i)) end
    for i = 17, 1, -1 do s.set("binary", string.format("k%03d", i), value) end
    s.set("private", "blank", "")
    s.set("private", "integer", "9007199254740991")
    assert(not pcall(s.increment, "private", "integer", 1))
    assert(s.get("private", "integer") == "9007199254740991")
end
assert(s.get("private", "blank") == "" and s.get("private", "absent") == nil)
assert(not pcall(s.set, "binary", "k001", value .. "x"))
assert(s.get("binary", "k001") == value)
local ns = string.rep("a", 115) -- plugin.large. adds 13 bytes
assert(s.get(ns, "missing") == nil and not pcall(s.get, ns .. "a", "missing"))
local boots = s.increment("private", "boots", 1)
local answer = "pending"
rift.command("large", {console=true, run=function(p)
    if p.args == "list" then
        local list = s.list("binary")
        assert(#list == 17 and list[17].key == "k017")
        for _, row in ipairs(list) do assert(row.value == value) end
        local keys = s.list("private", "k")
        assert(#keys == 129 and keys[1].key == "k001" and keys[129].key == "k129")
        return "listed"
    end
    if p.args == "job" then
        rift.background.run("read", function(result, err) answer = result or err end)
        return "queued"
    end
    if p.args == "result" then return answer end
    if p.args == "mark" then s.set("private", "marker", "new") end
    if p.args == "mark" or p.args == "marker" then
        return s.get("private", "marker") or "absent"
    end
    if p.args == "replace" then
        s.set("binary", "k001", value:sub(1, -2))
        s.set("binary", "k001", value)
        return "updated"
    end
    if p.args == "shrink" then
        assert(not pcall(s.set, "new", "row", "x"))
        assert(not pcall(s.set, "private", "k001", "longer"))
        assert(s.delete("binary", "k017") and not s.delete("binary", "k017"))
        s.set("private", "k001", "")
        return "shrunk"
    end
    return tostring(boots)
end})
'''

WORKER = r'''
rift.on("work", function()
    local s = rift.store
    local x = s.get("binary", "k001")
    assert(x == string.rep("\0\255", 32768))
    assert(s.list("binary", "k001")[1].value == x)
    return tostring(s.increment("private", "jobs", 1))
end)
'''

TINY = r'''
local s = rift.store
-- plugin.tiny. + namespace + key + value + 8 = 23 bytes.
if not s.get("n", "k") then s.set("n", "k", "t") end
assert(s.get("n", "k") == "t")
assert(not pcall(s.set, "n", "k", "tt") and not pcall(s.set, "n", "x", ""))
rift.command("tiny", {console=true, run=function()
    assert(s.get("private", "boots") == nil)
    return s.get("n", "k")
end})
'''

MAIN = r'''
rift.command("mainstore", {console = true, run = function()
    local s = rift.store
    assert(not pcall(s.get, "plugin.tiny.n", "k"))
    local n = s.increment("n", "k", 1)
    assert(not pcall(s.set, "n", "x", ""))
    return tostring(n)
end})
'''

ENTRIES = '''
    large = {path="plugins/large/init.lua", trusted=true, timeout_ms=10000,
             background={workers=1}, deadlines={init=10000,command=5000,work=5000}},
    tiny = {path="plugins/tiny/init.lua", trusted=true}
'''


def source(database, *, shrink=False):
    limits = 'entries=1, bytes=1' if shrink else 'entries=200'
    storage = '''
        storage={%s quota={entries=1,bytes=2097152,plugins={
            large={%s},tiny={bytes=23}
        }}},
    ''' % ('database=true,' if database else '', limits)
    db = 'database={' + database + '},' if database else ''
    return MAIN + config(25566, ENTRIES).replace('return {', 'return {' + db + storage, 1)


def install(root):
    for name, code in [('tiny', TINY), ('large', LARGE)]:
        path = root / 'plugins' / name
        path.mkdir(parents=True)
        (path / 'init.lua').write_text(code)
    (root / 'plugins/large/worker.lua').write_text(WORKER)


def copy(binary, path, direction, file):
    result = subprocess.run([binary, 'database', 'copy', direction, file, path],
                            capture_output=True, timeout=30)
    assert result.returncode == 0, (result.stderr, result.stdout)


def exercise(binary, root, database):
    path = root / 'rift.lua'
    install(root)
    original = source(database)
    check(binary, path, original)
    assert not list(root.glob('.rift-*.store')) and not (root / 'state.db').exists()
    with running(binary, path) as (_, wait):
        admin = ready_operator(wait)
        assert console(admin, 'tiny') == 't' and console(admin, 'large') == '1'
        assert console(admin, 'mainstore') == '1'
        assert console(admin, 'large list') == 'listed'
        assert console(admin, 'large job') == 'queued'
        eventually(lambda: console(admin, 'large result'), lambda value: value == '1')
        assert console(admin, 'large replace') == 'updated'
        # An initializer may have completed several mutations before failing.
        # Neither the active worker nor the following restart may see them.
        guest = root / 'plugins/large/init.lua'
        guest.write_text(LARGE + '\nerror("refused after store writes")\n')
        path.write_text(original + '\n-- invalid revision')
        wait('refused after store writes')
        assert console(admin, 'large') == '1'
    guest.write_text(LARGE)
    path.write_text(original)
    if not database:
        assert (root / '.rift-large.store').stat().st_size > 1048576
    else:
        assert not list(root.glob('.rift-*.store'))
    with running(binary, path) as (_, wait):
        admin = ready_operator(wait)
        assert console(admin, 'large') == '2'
        assert console(admin, 'large list') == 'listed'
        assert console(admin, 'mainstore') == ('2' if database else '1')
    if database:
        exported = root / 'snapshot.db'
        copy(binary, path, '--to', exported)
        with closing(sqlite3.connect(exported)) as sql:
            rows = sql.execute('SELECT slot FROM rift_state WHERE format=4').fetchall()
            assert len(rows) >= 6 and all(slot < 0 for (slot,) in rows)
        path.write_text(source('backend="sqlite", file="copy.db"'))
        copy(binary, path, '--from', exported)
        database = 'backend="sqlite",file="copy.db"'
    path.write_text(source(database, shrink=True))
    with running(binary, path) as (_, wait):
        admin = ready_operator(wait)
        assert console(admin, 'large') == '3'
        assert console(admin, 'large shrink') == 'shrunk'
        assert console(admin, 'tiny') == 't'
        assert console(admin, 'mainstore') == ('3' if database else '1')
    if database:
        with closing(sqlite3.connect(root / 'copy.db')) as sql, sql:
            # Remove both banks. A missing page must not be interpreted as
            # an empty owner, even if its plugin is no longer installed.
            sql.execute('DELETE FROM rift_state WHERE slot < -128')
        check(binary, path, source(database).replace(ENTRIES, ''), 'private plugin database storage')


def migration(binary, root):
    name = root / 'plugins/tiny'
    name.mkdir(parents=True)
    (name / 'init.lua').write_text('''
        local s=rift.store
        rift.command("inspect",{console=true, run=function() return s.get("n","k") end})
    ''')
    frame = b'\x01\x01\x00\x01n\x00\x01k\x00\x03old'
    file = root / '.rift-tiny.store'
    file.write_bytes(struct.pack('>H', len(frame)) + frame)
    path = root / 'rift.lua'
    cfg = config(25566, 'tiny={path="plugins/tiny/init.lua",trusted=true}').replace(
        'return {', 'return {database={backend="sqlite",file="state.db"},', 1)
    check(binary, path, cfg)
    assert not (root / 'state.db').exists()
    for _ in range(2):
        with running(binary, path) as (_, wait):
            assert console(ready_operator(wait), 'inspect') == 'old'
        file.write_bytes(b'ignored after successful import')


def capacity(binary, root):
    # Both owners can load the same packed image. Construct it directly to
    # avoid a million synchronous file writes while filling each store.
    data = bytearray(b'RLS1')
    header = struct.pack('>HHI', 1, 5, 0) + b'n'
    for i in range(1 << 20):
        data.extend(header)
        data.extend(b'%05x' % i)
    # CRC-32C over the header and records, including the final empty value.
    lookup = []
    for c in range(256):
        for _ in range(8):
            c = (c >> 1) ^ (0x82f63b78 if c & 1 else 0)
        lookup.append(c)
    crc = 0xffffffff
    for byte in data:
        crc = lookup[(byte ^ crc) & 255] ^ (crc >> 8)
    data.extend(struct.pack('>I', crc ^ 0xffffffff))
    (root / 'main.rls').write_bytes(data)
    (root / '.rift-big.store').write_bytes(data)
    plugin = root / 'plugins/big'
    plugin.mkdir(parents=True)
    command = '''
        rift.command("state", {console=true,run=function(p)
            local s = rift.store
            assert(s.get("n", "00000") == "")
            if p.args == "check" then
                assert(s.get("n", "fffff") == "")
                assert(not pcall(s.set, "n", "zzzzz", "extra"))
                assert(s.delete("n", "fffff"))
                s.set("n", "zzzzz", "added")
            end
            assert(s.get("n", "fffff") == nil)
            assert(not pcall(s.set, "n", "fffff", "x"))
            return s.get("n", "zzzzz")
        end})
    '''
    (plugin / 'init.lua').write_text(command.replace('"state"', '"private"'))
    path = root / 'rift.lua'
    cfg = config(25566, 'big={path="plugins/big/init.lua",trusted=true,timeout_ms=10000}')
    path.write_text(command + cfg.replace('return {', '''return {
        storage={path="main.rls",quota={entries=1048576,bytes=1073741824}},''', 1))
    for op in (' check', ''):
        with running(binary, path) as (_, wait):
            admin = ready_operator(wait)
            for name in ('state', 'private'):
                assert console(admin, name + op) == 'added'
    print('ok 1,048,576 records per owner, capacity refusal, deletion and restart')


def main_pages(binary, root):
    """Interrupt a publication between its inactive pages and final header."""
    path = root / 'rift.lua'
    db = root / 'main.db'
    path.write_text(r'''
        rift.command("pages", {console=true, run=function(p)
            local s = rift.store
            local value = string.rep("\255\0", 32768)
            if p.args == "edit" then
                s.set("pages", "17", value:sub(1, -2))
                return "shortened"
            elseif p.args == "read" then
                for i = 1, 16 do assert(s.get("pages", tostring(i)) == value) end
                return tostring(#s.get("pages", "17"))
            end
            s.set("pages", p.args, value)
            return "added"
        end})
    ''' + config(25566, '').replace('return {', '''return {
        database={backend="sqlite", file="main.db"},
        storage={database=true,quota={entries=1048576,bytes=1073741824}},''', 1))

    def manifest():
        with closing(sqlite3.connect(db)) as sql:
            value, = sql.execute('SELECT payload FROM rift_state WHERE slot=3').fetchone()
            assert value.startswith('RKS2\n')
            return value

    with running(binary, path) as (_, wait):
        admin = ready_operator(wait)
        for i in range(1, 18):
            assert console(admin, f'pages {i}') == 'added'
    original = manifest()
    with running(binary, path) as (_, wait):
        admin = ready_operator(wait)
        assert console(admin, 'pages read') == '65536'
        assert console(admin, 'pages edit') == 'shortened'
    updated = manifest()
    assert original.splitlines()[1] != updated.splitlines()[1]
    for state, expected in ((original, '65536'), (updated, '65535')):
        with closing(sqlite3.connect(db)) as sql, sql:
            sql.execute('UPDATE rift_state SET payload=? WHERE slot=3', (state,))
        with running(binary, path) as (_, wait):
            assert console(ready_operator(wait), 'pages read') == expected


async def seeded(nodes):
    from cluster_bootstrap import invoke, launch
    from cluster_configuration import applied, source as deployment
    from cluster_gyr import ready

    node, = nodes
    node.env['RIFT_PEER'] = node.name
    install(node.root)
    services = f'''
  database = {{backend="sqlite", file="standalone.db"}},
  storage = {{quota={{bytes=2097152,plugins={{tiny={{bytes=23}}}}}}}},
  components = {{{ENTRIES}}},
  listeners ='''
    target = deployment(nodes, 123).replace('require("initial_" .. rift.peer)', 'false')
    target = target.replace('  listeners =', services)
    node.start(target.split('  cluster = {')[0] + '}\n')
    assert node.command('plugins run large') == 1
    assert node.command('plugins run large mark') == 'new'
    node.stop()
    # A retained file from before SQL activation must never override that
    # owner's newer database image, even during offline initialization.
    (node.root / '.rift-large.store').write_bytes(b'obsolete')
    node.config.write_text(target)
    invoke(node, 'cluster', 'init', node.config)
    (node.root / 'standalone.db').rename(node.root / 'offline.db')
    launch(node)
    await ready(node)
    await applied(nodes, target, 123)
    assert node.command('plugins run large') == 2
    assert node.command('plugins run large list') == 'listed'
    assert node.command('plugins run large marker') == 'new'
    print('ok paged plugin data migrates from a standalone database to a new Raft group')


async def clustered(nodes):
    from cluster_configuration import applied, source as deployment
    from cluster_replication import COUNTER, converged, counter, export, restore
    from cluster_gyr import eventually as reached

    root = nodes[0].root
    install(root)
    modules = root / 'lua'
    modules.mkdir()
    for node in nodes:
        node.env['RIFT_PEER'] = node.name
        (root / f'state-{node.name}').mkdir()
        (modules / f'initial_{node.name}.lua').write_text('return true')

    def configuration(peers):
        options = f'''
  storage = {{quota={{bytes=2097152,plugins={{tiny={{bytes=23}}}}}}}},
  components = {{{ENTRIES}}},
  listeners ='''
        return COUNTER + deployment(peers, 123).replace('  listeners =', options)

    def call(peer, args=''):
        return peer.command('plugins run large' + (' ' + args if args else ''))

    text = configuration(nodes)
    await asyncio.gather(*(asyncio.to_thread(peer.start, text) for peer in nodes))
    for node in nodes:
        (modules / f'initial_{node.name}.lua').write_text('return false')
    await converged(nodes)
    await applied(nodes, text, 123)
    # Both initializers span more than one Raft entry. A losing writer
    # must repeat initialization with the newly committed store as base.
    boots = sorted(call(n) for n in nodes)
    assert boots == [1, 2], boots
    for node in nodes:
        assert call(node, 'list') == 'listed'
    assert call(nodes[0], 'replace') == 'updated'
    assert counter(nodes[0], 'put') == 'written'
    assert counter(nodes[0], 'size') == 'size/65536'
    assert not list(root.glob('.rift-*.store'))
    survivor = nodes[0]
    # Reuse the unchanged blocks once, then replace both images. An old
    # descriptor must never expose stale data after portable restoration.
    for generation in range(2):
        previous = root / f'generation-{generation}.rift'
        survivor.command(f'cluster backup {previous}')
        assert previous.stat().st_size > 1048576
    assert call(nodes[1], 'mark') == 'new'
    await reached(lambda: call(survivor, 'marker'), lambda value: value == 'new')
    assert counter(survivor, 'increment') == 'count/1'
    archive = export(nodes, survivor, configuration([survivor]))
    assert archive.stat().st_size > 1048576
    restore(survivor, archive, check_blocks=True)
    await converged([survivor])
    assert call(survivor) == 3
    assert call(survivor, 'list') == 'listed'
    assert call(survivor, 'marker') == 'new'
    assert counter(survivor, 'size') == 'size/65536'
    assert counter(survivor) == 'count/1'
    print('ok simultaneous private initializers, large values and portable Raft recovery')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--postgres', action='store_true')
    parser.add_argument('--mariadb', action='store_true')
    parser.add_argument('--quic', action='store_true')
    parser.add_argument('--capacity', action='store_true', help='exercise a million entries per owner')
    args = parser.parse_args()
    binary = args.binary.resolve()
    os.environ['RIFT_ADMIN_TOKEN'] = secrets.token_hex(24)
    if not any((args.postgres, args.mariadb, args.quic, args.capacity)):
        with TemporaryDirectory() as root:
            main_pages(binary, Path(root))
        print('ok main Lua SQL page generations and restart')
    runtime = binary.with_name('rift-luajit' + binary.suffix)
    if not (runtime.is_file() or os.getenv('RIFT_LUAJIT') or shutil.which('luajit')):
        print('skip private plugin tests, set RIFT_LUAJIT or install LuaJIT 2.1')
        raise SystemExit(0)
    if args.capacity:
        with TemporaryDirectory() as root:
            capacity(binary, Path(root))
    elif args.quic:
        from bus_gyr import network
        with network(binary, ['solo']) as nodes:
            asyncio.run(seeded(nodes))
        with network(binary, ['alpha', 'bravo']) as nodes:
            asyncio.run(clustered(nodes))
    elif not args.postgres and not args.mariadb:
        with TemporaryDirectory() as root:
            migration(binary, Path(root))
        with TemporaryDirectory() as root:
            exercise(binary, Path(root), '')
        with TemporaryDirectory() as root:
            exercise(binary, Path(root), 'backend="sqlite",file="state.db"')
        print('ok private files, staged migration, SQL pages, copy, binary IPC and isolated quotas')
    for backend in ('postgres', 'mariadb'):
        if getattr(args, backend):
            env = f'RIFT_TEST_{backend.upper()}_URL'
            assert os.environ.get(env), f'configure an empty disposable database in {env}'
            settings = f'backend="{backend}",url_env="{env}"'
            if ca := os.environ.get('RIFT_TEST_DATABASE_CA'):
                settings += f',ca={json.dumps(str(Path(ca).resolve()))}'
            with TemporaryDirectory() as root:
                exercise(binary, Path(root), settings)
            print(f'ok private stores on {backend}')
