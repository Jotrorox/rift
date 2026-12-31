#!/usr/bin/env python3
"""Exercise real membership changes, fencing and recovery over mTLS QUIC."""
import asyncio
import hashlib
import secrets
import shutil
import socket
import subprocess

from bus_gyr import HOST, OK, ack, addresses, binary_argument, consumer, fetch, network, send_one, store
from cluster_gyr import eventually
from proxy import Backend, Player, offline


def config(node, founders, backend, *, additions=(), learners=(), witnesses=(), retired=(),
           bootstrap=True, group="membership", storage=None):
    """Late members retain their original seed routes for the life of a store."""
    def names(group):
        return "{" + ",".join(f'"{item.name}"' for item in group) + "}"

    peers = ", ".join(f'{other.name} = false' if other in retired else f'{other.name} = "{HOST}:{other.peer}"'
                      for other in [*founders, *additions] if other is not node)
    store = storage or f"state-{node.name}"
    (node.root / store).mkdir(exist_ok=True)
    extra = 'replicated_streams = true, streams = { jobs = { subjects = {"game.>"} } },'
    return node.source(backend=backend.port, extra=extra, cluster=f'''
  cluster = {{
    peer = "{node.name}", group = "{group}", listen = "{HOST}:{node.peer}",
    peers = {{ {peers} }}, learners = {names(learners)}, witnesses = {names(witnesses)},
    join = {names(additions)},
    certificate = "{node.name}.pem", private_key = "{node.name}.key", ca = "ca.pem",
    storage_path = "{store}", bootstrap = {str(bootstrap).lower()},
    claims = true, permissions = true, queues = true,
  }},''')


def members(node):
    status = node.command("cluster members")
    rows = status["members"]
    assert all(row["id"] == row["slot"] == i for i, row in enumerate(rows, 1)), rows
    return {row["name"]: row for row in rows}


def closed_ports(node):
    # A witness runs its peer and operator endpoints only. Check both
    # configured client ports, even when the shared source defines them.
    with socket.socket() as game:
        game.settimeout(1)
        assert game.connect_ex((HOST, node.game)) != 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as bus:
        bus.bind((HOST, node.bus))


async def converge(nodes, roles, leader=None):
    def predicate(states):
        state = states[0]["state"]
        primary = state["leader"]
        return primary in roles and roles[primary] == "voter" and (not leader or primary == leader.name) and all(
            s["state"]["leader"] == primary and s["state"]["term"] == state["term"] and
            s["state"]["ready"] and not s["state"]["changing"] and
            s["role"] == roles[s["peer"]] and (s["witness"] or s["claims"]["ready"]) and
            all(p["connected"] and p["role"] == roles[p["name"]] for p in s["peers"] if p["name"] in roles)
            for s in states)

    states = await eventually(lambda: [n.command("cluster") for n in nodes], predicate, timeout=18)
    primary = next(n for n in nodes if n.name == states[0]["state"]["leader"])
    await eventually(lambda: members(primary),
                     lambda rows: all(name in rows and rows[name]["role"] == role and
                                      rows[name].get("lag") == 0 for name, role in roles.items()))
    return primary


async def wait_value(nodes, value):
    for node in nodes:
        await eventually(lambda: node.command("cluster get marker"), lambda s: s["value"] == value)


def marker(node, value):
    assert node.command(f"cluster set marker {value}")["queued"]


def crash(node):
    node.process.kill()
    node.process.wait(timeout=5)
    node.process = None


async def initial_roles(nodes, backend):
    a, b, w, observer = nodes
    roles = {a.name: "voter", b.name: "voter", w.name: "witness", observer.name: "learner"}

    def source(n, initial):
        return config(n, nodes, backend, learners=[observer], witnesses=[w], bootstrap=initial)

    original = source(a, True)
    a.check(original, True)
    for invalid in (
        original.replace('{"observer"}', '{"unknown"}'),
        original.replace('{"observer"}', '{"observer", "observer"}'),
        original.replace('{"observer"}', '{[2]="observer"}'),
        original.replace('{"observer"}', '{"alpha","bravo","observer"}'),
        original.replace('{"charlie"}', '{"unknown"}'),
        original.replace("join = {}", 'join = {"bravo"}'),
        original.replace("join = {}", 'join = {"ghost","alpha"}'),
        original.replace(f'bravo = "{HOST}:{b.peer}"', "bravo = false"),
    ):
        a.check(invalid, False)
    assert not list((a.root / "state-alpha").iterdir())
    for n, wrong_role in ((a, "witness"), (w, "peer")):
        n.config.write_text(source(n, True))
        attempt = subprocess.run([n.binary, wrong_role, "--config", n.config], cwd=n.root,
                                 env=n.env, capture_output=True, timeout=10)
        assert attempt.returncode == 1 and f"rift {wrong_role} requires".encode() in attempt.stderr, attempt
        assert not any((n.root / f"state-{n.name}").iterdir())
    for n in nodes:
        n.start(source(n, True), "witness" if n is w else "peer")
    leader = await converge(nodes, roles)
    follower = b if leader is a else a
    closed_ports(w)
    w.command("bus publish game.test hello", ok=False)
    assert w.metrics()["rift_cluster_witness"] == 1
    assert observer.metrics()["rift_cluster_raft_voter"] == 0
    assert observer.metrics()["rift_cluster_raft_voters"] == 3
    assert observer.metrics()["rift_cluster_raft_learners"] == 1
    assert w.command("cluster")["voter"]
    assert observer.command("cluster")["state"]["voters"] == [1, 2, 3]
    marker(observer, "initial")
    await wait_value(nodes, "initial")
    first = Player(observer.game, "Learner", 767)
    try:
        assert first.kicked is None and first.where() == "lobby"
    finally:
        first.close()
    await eventually(lambda: leader.command("cluster"), lambda s: not s["claims"]["active"])

    # A learner is reachable and caught up, but never substitutes for
    # a missing voter. No minority may force an election or remove peers.
    follower.stop()
    w.stop()
    for n in (leader, observer):
        await eventually(lambda: n.command("cluster"), lambda s: not s["state"]["ready"])
    leader.command("cluster set marker isolated", ok=False)
    leader.command(f"cluster demote {follower.name}", ok=False)
    leader.command(f"cluster demote {follower.name} --force", ok=False)
    observer.command("cluster promote observer", ok=False)
    denied = Player(leader.game, "Partitioned", 767)
    try:
        assert denied.kicked and (b"cannot confirm" in denied.kicked or b"synchronizing" in denied.kicked), denied.kicked
    finally:
        denied.close()

    # Bringing back the witness suffices for a majority and automatic
    # recovery. The learner forwards through the elected player proxy.
    w.start(source(w, False))
    remaining = [leader, observer, w]
    await converge(remaining, {n.name: roles[n.name] for n in remaining})
    marker(observer, "restored")
    await wait_value(remaining, "restored")
    # Of the two remaining voters only the witness has the last entry.
    # It must win, catch up the stale voter and hand leadership back.
    leader.stop()
    await eventually(lambda: w.command("cluster"), lambda s: not s["state"]["ready"])
    follower.start(source(follower, False))
    remaining = [follower, observer, w]
    await converge(remaining, {n.name: roles[n.name] for n in remaining}, leader=follower)
    await wait_value([follower], "restored")
    leader.start(source(leader, False))
    await converge(nodes, roles)
    await wait_value(nodes, "restored")
    print("ok: witness and learner roles, minority fencing, automatic recovery")

    # Interrupt the leader immediately after accepting a joint change.
    # Its response precedes commitment, so the new leader may see either
    # stable set. The survivors can form both majorities and must finish
    # any joint transition before accepting a new operation.
    primary = await converge(nodes, roles)
    old_term = primary.command("cluster")["state"]["term"]
    edit(primary, "promote observer")
    crash(primary)
    survivors = [n for n in nodes if n is not primary]
    states = await eventually(lambda: [n.command("cluster") for n in survivors],
                              lambda result: len({tuple(s["state"]["voters"]) for s in result}) == 1
                              and all(s["state"]["term"] > old_term and s["state"]["leader"] != primary.name
                                      and s["state"]["ready"] and not s["state"]["changing"] for s in result),
                              timeout=18)
    voters = states[0]["state"]["voters"]
    assert voters in ([1, 2, 3], [1, 2, 3, 4]), states
    if len(voters) == 4:
        roles[observer.name] = "voter"
    active = {n.name: roles[n.name] for n in survivors}
    new_leader = await converge(survivors, active)
    if len(voters) == 3:
        edit(new_leader, "promote observer")
        active[observer.name] = roles[observer.name] = "voter"
        await converge(survivors, active)
    primary.start(source(primary, False))
    await converge(nodes, roles)
    await wait_value(nodes, "restored")
    print("ok: leader crash during reconfiguration, convergence and voter restart")


def edit(node, operation):
    assert node.command(f"cluster {operation}")["queued"]


def recover(node, dest, group, expected, *, confirmed=True):
    args = [node.binary, "cluster", "recover", node.config, dest, group]
    if confirmed:
        args.append("--i-understand-data-loss")
    proc = subprocess.run(args, cwd=node.root, env=node.env, capture_output=True, timeout=15)
    assert (proc.returncode == 0) == expected, (args, proc.stdout, proc.stderr)
    assert node.env["RIFT_CLUSTER_TOKEN"].encode() not in proc.stdout + proc.stderr
    return proc


def digest(directory):
    return {f.name: hashlib.sha256(f.read_bytes()).digest() for f in directory.iterdir() if f.is_file()}


async def disaster(node, late, backend):
    destination = "new-state"
    group = "new-membership"
    path = node.root / destination
    source_path = node.root / f"state-{node.name}"
    before = digest(source_path)
    assert not path.exists()
    recover(node, destination, group, False, confirmed=False)
    recover(node, destination, "membership", False)
    recover(node, source_path, group, False)
    recover(node, source_path / "nested", group, False)
    assert not (source_path / "nested").exists()
    assert not path.exists()
    output = recover(node, destination, group, True)
    assert b"committed index" in output.stdout and b"fenced" in output.stdout
    assert (path / "raft.state").stat().st_size > 0
    recovered = digest(path)
    recover(node, destination, group, False)
    assert digest(path) == recovered and digest(source_path) == before
    node.env["RIFT_CLUSTER_TOKEN"] = secrets.token_hex(24)
    fresh = config(node, [node], backend, group=group, storage=destination, bootstrap=False)
    node.start(fresh)
    await converge([node], {node.name: "voter"})
    await wait_value([node], "durable")
    assert node.command("perms")["revision"] == 2
    assert node.command("cluster")["claims"]["active"] == 0
    assert node.command("cluster members")["founders"] == 1
    assert list(members(node)) == [node.name]
    async with node.client() as c:
        assert await fetch(c) == [(1, 2, b"payload")]
        assert await send_one(c, ack(1)) == OK
    marker(node, "recovered")
    await wait_value([node], "recovered")
    node.stop()
    node.start(fresh)
    await converge([node], {node.name: "voter"})
    await wait_value([node], "recovered")
    async with node.client() as c:
        assert await fetch(c) == []
    print("ok: fenced one-voter recovery, snapshots, permissions and stream redelivery")

    # Before automatic expiry, retiring an explicitly fenced learner
    # immediately releases its last claim.
    late.env["RIFT_CLUSTER_TOKEN"] = node.env["RIFT_CLUSTER_TOKEN"]
    edit(node, f"add {late.name} {HOST}:{late.peer}")
    await eventually(lambda: members(node), lambda rows: late.name in rows)
    late.start(config(late, [node], backend, additions=[late], group=group, storage="new-learner"))
    await converge([node, late], {node.name: "voter", late.name: "learner"})
    player = Player(late.game, "LostLearner", 767)
    try:
        assert not player.kicked
        await eventually(lambda: node.command("cluster"), lambda s: s["claims"]["active"] == 1)
        node.command(f"cluster remove {late.name}", ok=False)
        node.command(f"cluster remove {late.name} --force", ok=False)
        crash(late)
    finally:
        player.close()
    await eventually(lambda: node.command("cluster"), lambda s: not s["peers"][0]["connected"])
    node.command(f"cluster remove {late.name}", ok=False)
    # Wait until both directions of the dead link have timed out.
    await eventually(lambda: node.command("cluster"), lambda s:
                     not s["peers"][0]["inbound"] and not s["peers"][0]["outbound"])
    edit(node, f"remove {late.name} --force")
    await eventually(lambda: members(node), lambda rows: rows[late.name]["role"] == "removed")
    assert node.command("cluster")["claims"]["active"] == 0
    print("ok: explicit retirement after a learner crash releases abandoned claims")


async def dynamic(nodes, backend):
    # The founder sorts after later additions. Their stable slot numbers
    # depend on admission order, not a local sort of the current members.
    seed, a, w, d = nodes

    def source(n, initial, *, witness=True, storage=None):
        added = nodes[1:nodes.index(n) + 1]
        return config(n, [seed], backend, additions=added, bootstrap=initial,
                      witnesses=[w] if w in added and witness else [], storage=storage)

    seed.start(source(seed, True))
    roles = {seed.name: "voter"}
    await converge([seed], roles)
    marker(seed, "before")
    await wait_value([seed], "before")
    for invalid in (
        f"add {seed.name} {HOST}:{a.peer}", f"add {a.name} {HOST}:{seed.peer}",
        f"add {a.name} {HOST}:0", f"add {a.name} {HOST}:{a.peer} --bogus",
        "promote ghost", "demote sierra", "remove sierra", "transfer-leader sierra",
    ):
        seed.command(f"cluster {invalid}", ok=False)
    edit(seed, f"add {a.name} {HOST}:{a.peer}")
    await eventually(lambda: members(seed), lambda rows: rows.get(a.name, {}).get("role") == "learner")
    seed.command("cluster promote alpha", ok=False)
    seed.command(f"cluster add alpha {HOST}:{a.peer}", ok=False)
    a.start(source(a, True))
    roles[a.name] = "learner"
    await converge([seed, a], roles)
    await wait_value([a], "before")
    assert members(a)[a.name]["id"] == 2
    edit(seed, "promote alpha")
    roles[a.name] = "voter"
    await converge([seed, a], roles)
    assert members(seed)[a.name]["initial_voter"] is False
    print("ok: singleton bootstrap, live join and joint-consensus promotion")

    # The follower forwards an add to the elected leader. A joining
    # witness must match the role recorded at allocation time.
    edit(a, f"add {w.name} {HOST}:{w.peer} --witness")
    await eventually(lambda: members(seed), lambda rows: rows.get(w.name, {}).get("witness"))
    w.start(source(w, True, witness=False, storage="wrong-role"))
    await asyncio.sleep(.8)
    assert not w.command("cluster")["state"]["ready"]
    assert not any(row["connected"] for row in w.command("cluster")["peers"])
    closed_ports(w)
    w.stop()
    w.start(source(w, True))
    roles[w.name] = "learner"
    await converge([seed, a, w], roles)
    closed_ports(w)
    edit(seed, f"promote {w.name}")
    roles[w.name] = "witness"
    await converge([seed, a, w], roles)
    # A transfer may be requested while the application and audit logs
    # are advancing. The campaign must wait for these writes to replicate.
    marker(seed, "handoff")
    seed.command(f"cluster transfer-leader {w.name}", ok=False)
    edit(seed, f"transfer-leader {a.name}")
    await converge([seed, a, w], roles, leader=a)
    await wait_value([seed, a, w], "handoff")
    assert "--force" in str(a.command(f"cluster demote {seed.name}", ok=False))
    edit(a, f"demote {seed.name} --force")
    roles[seed.name] = "learner"
    await converge([seed, a, w], roles, leader=a)
    a.command(f"cluster demote {a.name}", ok=False)
    a.command(f"cluster demote {a.name} --force", ok=False)
    edit(a, f"remove {seed.name}")
    del roles[seed.name]
    await eventually(lambda: members(a), lambda rows: rows[seed.name]["role"] == "removed")
    seed.stop()
    await converge([a, w], roles, leader=a)
    assert [row["name"] for row in a.command("cluster")["peers"]] == [w.name]
    a.command(f"cluster add {seed.name} {HOST}:{seed.peer}", ok=False)
    edit(a, f"add {d.name} {HOST}:{d.peer}")
    await eventually(lambda: members(a), lambda rows: rows.get(d.name, {}).get("id") == 4)
    d.start(source(d, True))
    roles[d.name] = "learner"
    await converge([a, w, d], roles, leader=a)
    await wait_value([d], "handoff")
    edit(a, f"promote {d.name}")
    roles[d.name] = "voter"
    await converge([a, w, d], roles, leader=a)
    print("ok: witness join, leadership transfer, demotion, removal and stable slot IDs")

    a.command("reload")
    marker(a, "durable")
    await wait_value([a, w, d], "durable")
    assert "Updated permissions at revision" in a.command(f"perms user {offline('Second')} meta set queue_priority 8")
    for n in (a, w, d):
        await eventually(lambda: n.command("perms"), lambda p: p["revision"] == 2)
    for n in (a, w, d):
        n.stop()
    for n in (d, w, a):
        n.start(source(n, False))
    leader = await converge([a, w, d], roles)
    await wait_value([a, w, d], "durable")
    assert members(leader)[seed.name]["role"] == "removed"
    # The former founder still has its original credentials and storage.
    # It cannot rejoin the new roster or regain a quorum on its own.
    seed.start(source(seed, False))
    await asyncio.sleep(.8)
    assert not seed.command("cluster")["state"]["ready"]
    closed_ports(seed)
    seed.command("cluster set marker stale", ok=False)
    seed.stop()
    print("ok: full restart, durable role changes and exclusion of retired members")

    async with leader.client() as c:
        assert (await send_one(c, store("game.job", b"payload")))[0] == 11
        assert await send_one(c, consumer()) == OK
        assert await fetch(c) == [(1, 1, b"payload")]
    result = recover(leader, "new-state", "new-membership", False)
    assert b"cannot lock" in result.stderr, result.stderr
    for n in (a, w, d):
        n.stop()
    await disaster(leader, seed, backend)


async def deployment_recovery(nodes, backend):
    node, = nodes
    node.env["RIFT_PEER"] = node.name

    def source(group, directory, initial):
        text = config(node, nodes, backend, group=group, storage=directory, bootstrap=initial)
        command = '''
local result = "pending"
rift.command("fencetest", {console=true, run=function(p)
    if p.args == "acquire" then
        result = "pending"
        rift.cluster.lease("recovery", 60000, function(r)
            result = r.ok and ("token/" .. r.token) or r.error
        end)
    end
    return result
end})
'''
        return command + text.replace("claims = true,", "configuration = true, claims = true,")

    async def installed(text):
        expected = hashlib.sha256(text.encode()).hexdigest()
        await eventually(lambda: node.command("cluster configuration"),
                         lambda s: s["ready"] and s["revision"] == expected)

    async def acquire():
        node.command("plugins run fencetest acquire")
        result = await eventually(lambda: node.command("plugins run fencetest"), lambda r: r != "pending")
        assert result.startswith("token/"), result
        return int(result.split("/")[1])

    original = source("before", "state-live", True)
    node.start(original)
    await converge(nodes, {node.name: "voter"})
    await installed(original)
    deployed = original + "\n-- deployed revision\n"
    node.config.write_text(deployed)
    node.command("reload")
    await installed(deployed)
    fence = await acquire()
    node.stop()
    # A damaged copy is rejected before creating the destination.
    corrupt = node.root / "state-corrupt"
    shutil.copytree(node.root / "state-live", corrupt)
    data = bytearray((corrupt / "raft.state").read_bytes())
    data[-1] ^= 1
    (corrupt / "raft.state").write_bytes(data)
    node.config.write_text(deployed.replace("state-live", "state-corrupt"))
    recover(node, "recovered", "after", False)
    assert not (node.root / "recovered").exists()
    node.config.write_text(deployed)
    recover(node, "recovered", "after", True)
    assert (node.root / "recovered" / "deployed.lua").read_text() == deployed
    node.env["RIFT_CLUSTER_TOKEN"] = secrets.token_hex(24)
    replacement = source("after", "recovered", False)
    node.start(replacement)
    await converge(nodes, {node.name: "voter"})
    await installed(replacement)
    assert node.config.read_text() == replacement
    assert await acquire() > fence
    print("ok: corruption rejection, deployed source export, new group and lease fencing")

    # Dormant learners do not affect quorum. Removal frees an address,
    # while the original identity and name stay retired.
    assert node.command("cluster members")["slots"] == 255
    ports = [p for p in addresses(35, socket.SOCK_DGRAM) if p not in (node.peer, node.bus)][:33]
    for i, port in enumerate(ports[:-1], start=2):
        edit(node, f"add learner{i} {HOST}:{port}")
        await eventually(lambda: members(node), lambda rows: len(rows) == i)
    edit(node, "remove learner4")
    await eventually(lambda: members(node), lambda rows: rows["learner4"]["role"] == "removed")
    assert node.metrics()["rift_cluster_membership_slots_free"] == 255 - 33
    node.command(f"cluster add learner4 {HOST}:{ports[-1]}", ok=False)
    edit(node, f"add extra {HOST}:{ports[2]}")
    rows = await eventually(lambda: members(node), lambda r: "extra" in r)
    assert rows["extra"]["slot"] == rows["extra"]["id"] == 34
    assert rows["learner4"]["slot"] == 4 and rows["learner4"]["role"] == "removed"
    node.command(f"cluster add duplicate {HOST}:{ports[2]}", ok=False)
    assert node.metrics()["rift_cluster_membership_slots_free"] == 255 - 34
    marker(node, "full")
    await wait_value(nodes, "full")
    print("ok: retired identities, address reuse and quorum with offline learners")


async def replace_in_place(nodes, backend):
    seed, old, late = nodes
    founders = [seed, old]
    roles = {seed.name: "voter", old.name: "learner"}

    def source(n, *, initial=True, replacement=False):
        joining = [late] if n is late else []
        text = config(n, founders, backend, additions=joining, learners=[old], bootstrap=initial,
                      storage="state-replacement" if replacement and n is old else None)
        if not replacement:
            return text
        hint = f'{{name="{old.name}", replaces=2}}'
        if n is late:
            return text.replace('join = {', f'join = {{{hint},')
        return text.replace('join = {}', f'join = {{{hint}}}')

    seed.start(source(seed))
    old.start(source(old))
    await converge(founders, roles)
    await eventually(lambda: seed.command("cluster"), lambda s: s["state"]["features"] & 4)
    marker(seed, "original")
    await wait_value(founders, "original")
    replace = f"replace {old.name} {old.name} --fenced"
    seed.command(f"cluster {replace}", ok=False)
    old.stop()
    await eventually(lambda: seed.command("cluster"), lambda s:
                     not s["peers"][0]["inbound"] and not s["peers"][0]["outbound"])
    edit(seed, replace)
    rows = (await eventually(lambda: seed.command("cluster members"),
                             lambda s: s["allocations"] == 3))["members"]
    assert [(p["name"], p["id"], p["role"]) for p in rows[1:]] == [
        (old.name, 2, "removed"), (old.name, 3, "learner")]
    assert rows[1]["address"] == rows[2]["address"]
    # Neither the original disk nor a new join with a made-up predecessor
    # can use the live route despite presenting the same name and key.
    old.start(source(old, initial=False))
    await asyncio.sleep(.8)
    assert not old.command("cluster")["state"]["ready"]
    assert not seed.command("cluster")["peers"][0]["connected"]
    closed_ports(old)
    old.stop()
    fresh = source(old, replacement=True)
    old.check(fresh.replace("replaces=2", "replaces=1"), False)
    old.check(fresh.replace("replaces=2", "replaces=3"), False)
    old.start(fresh)
    await converge(founders, roles)
    assert old.command("cluster")["id"] == 3
    await wait_value(founders, "original")
    old.command("reload")
    edit(seed, f"add {late.name} {HOST}:{late.peer}")
    await eventually(lambda: members(seed), lambda r: late.name in r)
    late.start(source(late, replacement=True))
    roles[late.name] = "learner"
    await converge(nodes, roles)
    assert late.command("cluster")["id"] == 4
    edit(seed, f"promote {old.name}")
    roles[old.name] = "voter"
    await converge(nodes, roles)
    assert seed.command("cluster")["state"]["voters"] == [1, 3]
    for node in nodes:
        node.stop()
    for node in nodes:
        node.start(source(node, initial=False, replacement=node is not seed))
    leader = await converge(nodes, roles)
    marker(leader, "replacement")
    await wait_value(nodes, "replacement")
    print("ok: same-name replacement retains the original tombstone across joins and restart")


async def replace_and_leave(nodes, backend):
    seed, old, new = nodes
    new.peer = old.peer

    def source(n, initial):
        return config(n, [seed], backend, additions=nodes[1:nodes.index(n) + 1],
                      retired=[old] if n is new else [], bootstrap=initial)

    seed.start(source(seed, True))
    await converge([seed], {seed.name: "voter"})
    seed.command("cluster transfer-leader", ok=False)
    seed.command("cluster leave", ok=False)
    edit(seed, f"add {old.name} {HOST}:{old.peer}")
    await eventually(lambda: members(seed), lambda rows: old.name in rows)
    old.start(source(old, True))
    await converge([seed, old], {seed.name: "voter", old.name: "learner"})
    replace = f"replace {old.name} {new.name}"
    seed.command(f"cluster {replace} --fenced", ok=False)
    old.stop()
    await eventually(lambda: seed.command("cluster"), lambda s:
                     not s["peers"][0]["inbound"] and not s["peers"][0]["outbound"])
    seed.command(f"cluster {replace}", ok=False)
    seed.command(f"cluster replace {old.name} {old.name}", ok=False)
    edit(seed, f"{replace} --fenced")
    rows = await eventually(lambda: members(seed), lambda r: new.name in r)
    assert rows[old.name]["role"] == "removed" and rows[new.name]["role"] == "learner"
    assert rows[old.name]["address"] == rows[new.name]["address"]
    assert rows[old.name]["id"] != rows[new.name]["id"]

    # Reusing a socket address cannot revive the old identity.
    old.start(source(old, False))
    await asyncio.sleep(.8)
    assert not old.command("cluster")["state"]["ready"]
    closed_ports(old)
    old.stop()
    new.start(source(new, True))
    await converge([seed, new], {seed.name: "voter", new.name: "learner"})
    assert members(new)[old.name]["role"] == "removed"
    new.command("reload")
    edit(seed, f"promote {new.name}")
    await converge([seed, new], {seed.name: "voter", new.name: "voter"})
    edit(seed, "transfer-leader")
    await converge([seed, new], {seed.name: "voter", new.name: "voter"}, leader=new)
    player = Player(seed.game, "Leaving", 767)
    try:
        assert not player.kicked
        seed.command("cluster leave", ok=False)
    finally:
        player.close()
    await eventually(lambda: new.command("cluster"), lambda s:
                     not s["claims"]["active"] and not s["peers"][0]["players"])
    assert "--force" in str(seed.command("cluster leave", ok=False))
    edit(seed, "leave --force")
    await eventually(lambda: members(new), lambda r: r[seed.name]["role"] == "removed")
    seed.stop()
    await converge([new], {new.name: "voter"})
    marker(new, "successor")
    await wait_value([new], "successor")
    new.stop()
    new.start(source(new, False))
    await converge([new], {new.name: "voter"})
    assert new.command("cluster")["state"]["voters"] == [3]
    await wait_value([new], "successor")
    print("ok: fenced address replacement, old-store rejection and graceful voter leave")


def main():
    binary = binary_argument()
    backend = Backend("lobby")
    try:
        cases = ((initial_roles, ["alpha", "bravo", "charlie", "observer"]),
                 (dynamic, ["sierra", "alpha", "willy", "delta"]),
                 (deployment_recovery, ["deployer"]),
                 (replace_in_place, ["alpha", "bravo", "charlie"]),
                 (replace_and_leave, ["founder", "old", "new"]))
        for case, names in cases:
            with network(binary, names) as nodes:
                try:
                    asyncio.run(asyncio.wait_for(case(nodes, backend), 130))
                except BaseException:
                    for n in nodes:
                        if n.log.exists():
                            print(n.name, n.log.read_text()[-1200:])
                    raise
    finally:
        backend.close()


if __name__ == "__main__":
    main()
