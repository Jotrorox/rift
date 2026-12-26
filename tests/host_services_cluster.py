"""Exercise HTTPS, jobs and fenced leases with three real proxies and an independent TLS server."""

import asyncio
import ssl
import tempfile
from pathlib import Path

from bus_gyr import HOST, binary_argument, identities, network
from cluster_gyr import eventually, ready
from host_services import integrations, service
from host_services import source as lua_source
from script_gyr import check, running


def source(node, nodes, server, *, bootstrap=True, raft=True, local_only=False):
    peers = ", ".join(f'{other.name} = "{HOST}:{other.peer}"' for other in nodes if other is not node)
    store = f"state-{node.name}"
    (node.root / store).mkdir(exist_ok=True)
    storage = f'storage_path = "{store}", permissions = true, bootstrap = {str(bootstrap).lower()},' if raft else ""
    cluster = f'''
        cluster = {{
            peer = "{node.name}", group = "jobs", listen = "{HOST}:{node.peer}",
            peers = {{ {peers} }},
            certificate = "{node.name}.pem", private_key = "{node.name}.key", ca = "ca.pem",
            {storage}
        }},
    '''
    commands = '''
        local c = require("rift.cluster")
        local peers, leaders, completed = 0, 0, 0
        local armed = false
        rift.every("peer", 100, {scope="peer"}, function(ctx)
            assert(ctx.peer == c.peer() and ctx.leader == c.is_leader())
            peers = peers + 1
        end)
        rift.command("jobprobe", {console=true, run=function(p)
            if p.args == "arm" then armed = true end
            return peers .. "/" .. leaders .. "/" .. completed
        end})
        rift.command("permedit", {console=true, run=function()
            local p = rift.permissions
            local old = p.revision()
            local ok, r = pcall(p.apply, {"user", "e4821695-5010-43be-a310-ef9006a47fc4",
                                         "permission", "set", "jobs.report", true})
            if not ok then return "denied" end
            assert(r.changed and r.queued and r.revision == old + 1 and p.revision() == old)
            return "queued/" .. r.revision
        end})
        local replies = {}
        rift.command("leaseprobe", {console=true, run=function(p)
            local op, key, token, ms = p.args:match("^(%a+) (%w+) (%d+) (%d+)$")
            if not op then return replies[p.args] or "missing" end
            replies[key] = "pending"
            local function done(r)
                assert(r.name == key and r.id > 0)
                if r.ok then
                    assert(op == "release" or r.remaining_ms > 0)
                    replies[key] = "ok/" .. r.token
                else replies[key] = r.error end
            end
            if op == "lease" then c.lease(key, tonumber(ms), done)
            elseif op == "renew" then c.renew(key, tonumber(token), tonumber(ms), done)
            else c.release(key, tonumber(token), done) end
            return "submitted"
        end})
    '''
    jobs = "" if local_only else '''
        jobs = {
            singleton = {
                every_ms = 100,
                run = function(ctx)
                    assert(c.is_leader() and ctx.leader and ctx.term > 0 and ctx.peer == c.peer())
                    leaders = leaders + 1
                    if not armed then return end
                    armed = false
                    rift.after(1500, function()
                        if not c.is_leader() then print("stale leader timer") end
                    end)
                    rift.http.request("primary", {path=ctx.peer .. "/stall"}, function(r)
                        assert(c.is_leader() and r.status == 200 and not r.error)
                        completed = completed + 1
                    end)
                end,
            },
        },
    '''
    return commands + node.source(cluster=cluster, callback=jobs + integrations(server))


def probe(node, arm=False):
    value = node.command("plugins run jobprobe" + (" arm" if arm else ""))
    return tuple(map(int, value.split("/")))


def submit(node, key, op="lease", token=0, ms=60000):
    line = f"plugins run leaseprobe {op} {key} {token} {ms}"
    assert node.command(line) == "submitted"


async def result(node, key):
    reply = await eventually(lambda: node.command(f"plugins run leaseprobe {key}"), lambda s: s != "pending")
    return int(reply[3:]) if reply.startswith("ok/") else reply


async def lease(node, *args, **kwargs):
    submit(node, *args, **kwargs)
    return await result(node, args[0])


async def race(nodes, first):
    for node in nodes:
        submit(node, "race")
    replies = [await result(node, "race") for node in nodes]
    assert replies.count("denied") == 2, replies
    owner = next(n for n, reply in zip(nodes, replies) if isinstance(reply, int))
    token = replies[nodes.index(owner)]
    outsider = next(n for n in nodes if n is not owner)
    assert await lease(outsider, "race", "renew", token) == "denied"
    assert await lease(outsider, "race", "release", token) == "denied"
    assert await lease(owner, "race", "renew", token) == token
    assert await lease(owner, "race", "release", token) == token
    assert await lease(outsider, "race") > token
    follower = next(n for n in nodes if n is not first)
    held = await lease(follower, "election")
    assert isinstance(held, int) and held > token
    return follower, held


async def active(nodes, old=None):
    state = await eventually(lambda: nodes[0].command("cluster")["state"],
                             lambda s: s["ready"] and s["leader"] != old)
    leader = next(n for n in nodes if n.name == state["leader"])
    for node in nodes:
        await eventually(lambda n=node: n.command("cluster")["state"],
                         lambda s: s["ready"] and s["leader"] == leader.name)
    before = [probe(n) for n in nodes]
    for node, (peers, leaders, _) in zip(nodes, before):
        await eventually(lambda n=node: probe(n),
                         lambda v, p=peers, count=leaders, n=node: v[0] >= p + 3 and
                         (n is not leader or v[1] >= count + 2))
    for node, (_, leaders, _) in zip(nodes, before):
        if node is not leader:
            assert probe(node)[1] == leaders, node.log.read_text()
    return leader


async def test(nodes, server):
    for node in nodes:
        node.env["RIFT_HOST_TEST_SECRET"] = "test"
    nodes[0].check(source(nodes[0], nodes, server, raft=False), False)
    nodes[0].check(source(nodes[0], nodes, server, raft=False, local_only=True), True)
    for node in nodes:
        node.start(source(node, nodes, server))
    await ready(nodes[0])
    first = await active(nodes)
    nonleader = next(n for n in nodes if n is not first)
    assert nonleader.command("plugins run permedit") == "denied"
    assert first.command("plugins run permedit") == "queued/2"
    for node in nodes:
        state = await eventually(lambda n=node: n.command("perms"), lambda p: p["revision"] == 2)
        assert state["changes"][-1]["actor"] == "lua:operator:admin"
    holder, token = await race(nodes, first)
    first.stop()
    live = [n for n in nodes if n is not first]
    leader = await active(live, first.name)
    follower = next(n for n in live if n is not leader)
    other = next(n for n in live if n is not holder)
    assert await lease(other, "election") == "denied"
    assert await lease(holder, "election", "renew", token) == token
    assert await lease(holder, "election", "release", token) == token
    assert await lease(other, "election") > token
    # Keep one grant across Raft compaction. The stopped member must install
    # a snapshot to participate in the next quorum.
    saved = await lease(leader, "snapshot")
    assert isinstance(saved, int)
    for i in range(72):
        leader.command(f"cluster set checkpoint rev-{i}")
        if i % 12 == 11:
            await eventually(lambda: leader.command("cluster get checkpoint"),
                             lambda v, target=i: v["value"] == f"rev-{target}")
    probe(leader, arm=True)
    await eventually(lambda: len(server.calls), lambda n: n == 1)
    assert server.calls[0][1] == f"/v1/{leader.name}/stall"
    waiting = probe(leader)
    # While the HTTP work is pending the same job must not start a second tick.
    await eventually(lambda: probe(leader), lambda v: v[0] >= waiting[0] + 3)
    assert probe(leader)[1:] == waiting[1:]
    follower.stop()
    await eventually(lambda: leader.command("cluster")["state"], lambda state: not state["ready"])
    assert await lease(leader, "quorum") == "unavailable"
    server.gate.set()
    lost = probe(leader)
    await eventually(lambda: probe(leader), lambda v: v[0] >= lost[0] + 12)
    assert probe(leader)[1:] == (waiting[1], 0), leader.log.read_text()
    assert "stale leader timer" not in leader.log.read_text()
    first.start(source(first, nodes, server, bootstrap=False))
    resumed = await active([leader, first])
    assert await lease(first, "snapshot") == "denied"
    assert await lease(leader, "snapshot", "release", saved) == saved
    recovered = await lease(first, "snapshot")
    assert recovered > saved
    probe(resumed, arm=True)
    await eventually(lambda: probe(resumed), lambda v: v[2] == 1)
    assert len(server.calls) == 2 and server.calls[1][1] == f"/v1/{resumed.name}/stall"
    # A new process with the same peer name must not inherit a prior
    # process's token. Restart everyone to force loading the persisted image.
    for node in nodes:
        node.stop()
    for node in nodes:
        node.start(source(node, nodes, server, bootstrap=False))
    await ready(first)
    await active(nodes)
    assert await lease(first, "snapshot", "renew", recovered) == "denied"
    assert await lease(first, "snapshot", "release", recovered) == "denied"
    assert await lease(first, "afterRestart") > recovered
    for node in nodes:
        assert node.command("perms")["revision"] == 2
    for node in nodes:
        assert "assertion failed" not in node.log.read_text(), node.log.read_text()


def https(binary):
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        other = root / "other"
        other.mkdir()
        identities(root, ["service"])
        identities(other, ["unrelated"])
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(root / "service.pem", root / "service.key")
        context.set_alpn_protocols(["http/1.1"])
        with service(context) as server:
            url = f"https://localhost:{server.server_port}/v1"
            config = f"""
                integrations = {{
                    trusted = {{ url = "{url}", ca = "ca.pem", timeout_ms = 3000 }},
                    wrong = {{ url = "{url}", ca = "other/ca.pem", timeout_ms = 3000 }},
                }},
            """
            path = root / "rift.lua"
            check(binary, path, lua_source(options=config.replace('"ca.pem"', '"service.pem"')),
                  "invalid HTTP integration CA")
            check(binary, path, lua_source("""
                rift.after(10, function()
                    rift.http.request("trusted", {method="POST", path="echo", body="secure"}, function(r)
                        assert(r.status == 201 and r.body == "secure" and not r.error)
                        print("verified")
                    end)
                    rift.http.request("wrong", {path="blocked"}, function(r)
                        assert(r.status == 0 and r.error:find("TLS") and r.body == "")
                        print("untrusted")
                    end)
                end)
            """, config))
            with running(binary, path) as (_, wait):
                wait("verified")
                wait("untrusted")
            assert [v[1] for v in server.calls] == ["/v1/echo"]
    print("ok: HTTPS using a private CA and rejection of an unrelated authority")


def main():
    binary = binary_argument()
    https(binary)
    with service() as server, network(binary, ["alpha", "bravo", "charlie"]) as nodes:
        asyncio.run(asyncio.wait_for(test(nodes, server), timeout=85))
    print("ok: leader jobs, Raft permission edits, failover, quorum loss, late replies, fencing and restart")


if __name__ == "__main__":
    main()
