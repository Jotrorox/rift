#!/usr/bin/env python3
"""Exercise remote player decisions through a real QUIC service and game sockets."""
import asyncio
import io
import json
import shutil
import socket
from contextlib import ExitStack
from pathlib import Path

from bus_gyr import (
    HOST,
    binary_argument,
    failure,
    frame,
    network,
    publish,
    read_frame,
    send_one,
    string,
    subscribe,
    unpack_message,
)
from cluster_gyr import eventually
from minecraft import Client, login_start, varint
from prometheus import parse_metrics
from presentation_gyr import component, plain
from proxy import Backend, Player, offline

PROTOCOL = 774
CONTINUE = b'{"action":"continue"}'
HOOKS = ("login", "initial_server", "before_transfer", "kick")
RULES = ", ".join(f'{hook} = {{subject="game.{hook}", responder="plugin", timeout_ms=3000}}'
                  for hook in HOOKS)


def source(node, lobby, games, rules, extra="", peer=None):
    """The viewer may publish to inboxes, but cannot decide a pinned rule."""
    cluster = "" if peer is None else f'''
        cluster = {{peer = "{node.name}", listen = "{HOST}:{node.peer}",
                   peers = {{ {peer.name} = "{HOST}:{peer.peer}" }},
                   certificate = "{node.name}.pem", private_key = "{node.name}.key",
                   ca = "ca.pem"}},'''
    config = node.source(backend=lobby.port, cluster=cluster, callback=f'''
        plugins = {{ decisions = {{ {rules} }} }},
        {extra}
    ''')
    return (config.replace("backends = {", f'backends = {{ games = "{HOST}:{games.port}",')
            .replace('publish={"game.echo",', 'publish={"_INBOX.>", "game.echo",')
            .replace('subscribe={"game.*",', 'subscribe={"_INBOX.>", "game.*",'))


def metrics(node):
    client = node.admin_client()
    try:
        client.request("GET", "/api/metrics", headers={
            "Authorization": "Bearer " + node.env["RIFT_ADMIN_TOKEN"]})
        result = client.getresponse()
        assert result.status == 200
        return parse_metrics(result.read().decode())
    finally:
        client.close()


def login(node, name):
    return asyncio.create_task(asyncio.to_thread(Player, node.game, name, PROTOCOL, "Play.EXAMPLE.\0extra"))


async def receive(reader, hook, name, *, default=None, server=None, target=None, reason=None, connection=None):
    subject, reply, payload = unpack_message(await read_frame(reader))
    assert subject == f"game.{hook}".encode() and reply.startswith(b"_INBOX.decision."), (subject, reply)
    request = json.loads(payload)
    connection = connection or request["connection_id"]
    assert isinstance(connection, str) and int(connection) > 0
    assert request == {
        "hook": hook, "name": name, "uuid": offline(name).hex, "connection_id": connection,
        "hostname": "Play.EXAMPLE", "protocol": PROTOCOL, "peer_ip": HOST,
        "default_server": default, "server": server, "target": target, "reason": reason,
    }, request
    return reply, connection


def kicked_by(backend, player):
    # Both test backends have compression disabled and one live socket.
    reason = b"World closed"
    body = varint(player.ids["disconnect"]) + b"\x08" + len(reason).to_bytes(2, "big") + reason
    backend.sockets[-1].sendall(varint(len(body)) + body)


def verify_config(node, lobby, games):
    node.check(source(node, lobby, games, RULES), True)
    for invalid in (
        'leave = {subject="game.quit"}', 'login = false', 'login = {}', 'login = {subject=1}',
        'login = {subject="game.x", surprise=0}', 'login = {subject="game.>"}',
        'login = {subject="game..x"}', 'login = {subject="rift"}', 'login = {subject="rift.players"}',
        'kick = {subject="_INBOX"}', 'kick = {subject="_INBOX.test"}',
        'initial_server = {subject="game.x", timeout_ms=0}', 'login = {subject="game.x", timeout_ms=10001}',
        'login = {subject="game.x", timeout_ms=2.5}', 'login = {subject="game.x", max_in_flight=0}',
        'login = {subject="game.x", max_in_flight=65537}', 'login = {subject="game.x", responder="*"}',
        'login = {subject="game.x", on_timeout="retry"}', 'login = {subject="game.x", on_no_responders=true}',
        'login = {subject="game.x", deny_message=""}', 'login = {subject="game.x", deny_message=false}',
        'login = {subject="game.x", deny_message={}}', 'login = {subject="game.x", deny_message={text=1}}',
        'login = {subject="game.x", deny_message={message="missing"}}',
        'login = {subject="game.x", deny_message={plain=""}}',
    ):
        node.check(source(node, lobby, games, invalid), False)
    node.check(source(node, lobby, games, 'login={subject="game.x", timeout_ms=1, max_in_flight=65536}'), True)
    node.check(source(node, lobby, games, 'login={subject="game.x", deny_message={message="known"}}',
                      'text={messages={known="Retry later"}},'), True)


async def lifecycle(node, lobby, games):
    verify_config(node, lobby, games)
    cfg = source(node, lobby, games, RULES, '''
        network = {access={games={deny={"Restricted"}}}},
        on_login = function(p)
            if p.name == "LocalOnly" then return "Lua refused" end
            if p.name == "Redirect" then return {server="games"} end
        end,
        on_initial_server = function(p)
            assert(p.default_server == "lobby" and p.connection_id > 0)
            if p.name == "LuaChoice" then return "games" end
        end,
    ''')
    node.start(cfg)
    # No subscribers must decide immediately. Test with the default fail-closed policy.
    missing = await asyncio.wait_for(login(node, "Absent"), 1.5)
    assert b"unavailable" in missing.kicked
    missing.close()
    async with node.client() as worker, node.client("RIFT_TEST_VIEW") as viewer, node.client("RIFT_TEST_SERVICE") as other:
        reader, handle = await subscribe(worker, "game.>", "validators")
        observer, watch = await subscribe(viewer, "_INBOX.>")
        denied = await asyncio.wait_for(login(node, "LocalOnly"), 1.5)
        assert b"Lua refused" in denied.kicked
        denied.close()

        # A local redirect cannot skip remote admission. A selected initial
        # server, on the other hand, ends that hook without asking twice.
        pending = login(node, "Redirect")
        inbox, _ = await receive(reader, "login", "Redirect", default="games")
        await publish(worker, inbox, b'{"action":"deny","reason":"mini:<red>literal"}')
        player = await pending
        assert b"mini:<red>literal" in player.kicked, player.kicked
        player.close()
        pending = login(node, "LuaChoice")
        inbox, _ = await receive(reader, "login", "LuaChoice", default="lobby")
        # A legal maximum-sized reply spans four queue pages.
        await publish(worker, inbox, CONTINUE.ljust(8192))
        player = await pending
        assert player.where() == "games"
        player.close()

        for name, destination in (("Restricted", "games"), ("Unknown", "not-configured")):
            pending = login(node, name)
            inbox, _ = await receive(reader, "login", name, default="lobby")
            await publish(worker, inbox, CONTINUE)
            inbox, _ = await receive(reader, "initial_server", name, default="lobby")
            await publish(worker, inbox, json.dumps({"action": "server", "server": destination}).encode())
            player = await pending
            assert player.kicked and name not in games.players
            player.close()

        pending = login(node, "Visitor")
        inbox, connection = await receive(reader, "login", "Visitor", default="lobby")
        # No publish grant, untrusted principal, and reusing a private
        # decision address as a user-supplied reply are three distinct cases.
        forged = b'{"action":"deny","reason":"forged"}'
        failure(await send_one(other, frame(5, string(inbox), string(""), forged)), 1)
        failure(await send_one(viewer, frame(5, string("game.echo"), string(inbox), forged)), 1)
        await publish(viewer, inbox, forged)
        await publish(worker, inbox, CONTINUE)
        await publish(worker, inbox, forged)
        route, _ = await receive(reader, "initial_server", "Visitor", default="lobby", connection=connection)
        assert route != inbox
        await publish(worker, route, b'{"action":"server","server":"games"}')
        player = await pending
        assert player.kicked is None and player.where() == "games"

        # Private verdicts cannot leak to a wildcard inbox subscriber.
        await publish(worker, "_INBOX.public", b"sentinel")
        assert unpack_message(await read_frame(observer)) == (b"_INBOX.public", b"", b"sentinel")
        player.command("server lobby")
        move, _ = await receive(reader, "before_transfer", "Visitor", server="games", target="lobby",
                                connection=connection, reason="command")
        await asyncio.to_thread(player.echo, b"old world still usable")
        await publish(worker, move, b'{"action":"deny","reason":{"text":"Wait","color":"red"}}')
        text = await asyncio.to_thread(player.message)
        assert b"Wait" in text and b"red" in text and player.where() == "games", text
        player.command("server lobby")
        move, _ = await receive(reader, "before_transfer", "Visitor", server="games", target="lobby",
                                reason="command")
        await publish(worker, move, b'{"action":"server","server":"lobby"}')
        assert b"could not check" in await asyncio.to_thread(player.message)
        assert player.where() == "games" and lobby.players == []

        kicked_by(games, player)
        kick, _ = await receive(reader, "kick", "Visitor", server="games", connection=connection,
                                reason="You were kicked from games: World closed")
        await publish(worker, kick, b'{"action":"server","server":"lobby"}')
        move, _ = await receive(reader, "before_transfer", "Visitor", server="games", target="lobby",
                                reason="kick")
        await publish(worker, move, CONTINUE)
        await asyncio.to_thread(player.moved)
        notice = io.BytesIO(await asyncio.to_thread(player.message))
        assert plain(component(notice, player.protocol)) == "You were kicked from games: World closed"
        assert player.where() == "lobby"
        kicked_by(lobby, player)
        kick, _ = await receive(reader, "kick", "Visitor", server="lobby",
                                reason="You were kicked from lobby: World closed")
        await publish(worker, kick, b'{"action":"deny","reason":["Try ",{"text":"later"}]}')
        packet, reason = await asyncio.to_thread(player.client.receive)
        assert packet == player.ids["disconnect"] and b"Try " in reason and b"later" in reason, (packet, reason)
        player.close()
        handle.write_eof()
        watch.write_eof()
        values = metrics(node)
        assert values['rift_decision_no_responders_total{hook="login"}'] == 1
        assert values['rift_decision_invalid_total{hook="before_transfer"}'] == 1
        assert all(values[f'rift_decision_in_flight{{hook="{hook}"}}'] == 0 for hook in HOOKS)


async def failure_modes(node, lobby, games):
    def config(fields):
        return source(node, lobby, games, f'login={{subject="game.login", {fields}}}')

    def reload(fields, ok=True):
        node.config.write_text(config(fields))
        node.command("reload", ok=ok)

    node.start(config('on_no_responders="allow"'))
    nobody = await login(node, "Without")
    assert nobody.where() == "lobby"
    nobody.close()
    async with node.client() as worker:
        reader, handle = await subscribe(worker, "game.login")
        reload('timeout_ms=600, max_in_flight=1, deny_message={text="Unavailable",color="red"}')
        pending = login(node, "Slow")
        late, _ = await receive(reader, "login", "Slow", default="lobby")
        reload('timeout_ms=3000, max_in_flight=1, deny_message="Busy"')
        second = await login(node, "Overflow")
        assert b"Busy" in second.kicked, second.kicked
        second.close()
        timeout = await pending
        assert b"Unavailable" in timeout.kicked and b"red" in timeout.kicked
        timeout.close()

        # A disconnected game client releases the single slot immediately,
        # without requiring the responder to cancel or acknowledge.
        with Client(node.game, 2, PROTOCOL, "Play.EXAMPLE") as dropped:
            dropped.send(0, login_start("Dropped", offline("Dropped"), PROTOCOL))
            stale, _ = await receive(reader, "login", "Dropped", default="lobby")
            dropped.socket.shutdown(socket.SHUT_RDWR)
        await eventually(lambda: metrics(node)['rift_decision_in_flight{hook="login"}'], lambda n: n == 0, 1)
        pending = login(node, "Dropped")
        inbox, _ = await receive(reader, "login", "Dropped", default="lobby")
        assert len({late, stale, inbox}) == 3
        await publish(worker, stale, CONTINUE)
        await publish(worker, late, CONTINUE)
        await publish(worker, inbox, b'{"action":"deny","reason":"Replacement"}')
        fresh = await pending
        assert b"Replacement" in fresh.kicked
        fresh.close()

        # Failed validation keeps the active policy. An invalid reply always
        # fails closed, even if a genuine deadline would permit admission.
        reload('on_timeout="allow"')
        reload('on_timeout="typo"', ok=False)
        for i, bad in enumerate([
            b'', b'not-json', b'[]', b'{"action":"yes"}', b'{"action":"continue","why":"x"}',
            b'{"action":"continue","action":"deny"}', b'{"action":"deny","reason":""}',
            b'{"action":"deny","reason":null}', b'{"action":"deny","reason":{"text":null}}',
            b'{"action":"deny","reason":{}}', b'{"action":"deny","reason":{"text":"why","color":"orange"}}',
            b'{"action":"server","server":"games"}', b'{"action":"deny","reason":"' + b'x' * 1025 + b'"}',
            b'{"action":"continue"}' + b' ' * 8192,
        ]):
            name = f"Invalid{i}"
            pending = login(node, name)
            inbox, _ = await receive(reader, "login", name, default="lobby")
            await publish(worker, inbox, bad)
            denied = await pending
            assert denied.kicked and b"could not check" in denied.kicked, (i, denied.kicked)
            denied.close()

        reload('timeout_ms=80, on_timeout="allow"')
        pending = login(node, "Permitted")
        await receive(reader, "login", "Permitted", default="lobby")
        player = await pending
        assert player.where() == "lobby"
        player.close()
        stats = metrics(node)
        assert stats['rift_decision_timeouts_total{hook="login"}'] == 2, stats
        assert stats['rift_decision_overloads_total{hook="login"}'] == 1
        node.config.write_text(source(node, lobby, games, ""))
        node.command("reload")
        player = await login(node, "Disabled")
        assert player.where() == "lobby"
        player.close()
        handle.write_eof()


async def component_priority(node, lobby, games):
    fixture = Path(__file__).resolve().parents[1] / "components/tests/guard.wasm"
    shutil.copy(fixture, node.root / "guard.wasm")
    node.start(source(node, lobby, games, 'login={subject="game.login"}',
                      'components={guard={path="guard.wasm",config_json="{}"}},'))
    async with node.client() as worker:
        reader, handle = await subscribe(worker, "game.login")
        refused = await login(node, "Blocked")
        assert b"Guard denied" in refused.kicked
        refused.close()
        pending = login(node, "Steve")
        inbox, _ = await receive(reader, "login", "Steve", default="lobby")
        await publish(worker, inbox, b'{"action":"deny","reason":"Remote refused"}')
        refused = await pending
        assert b"Remote refused" in refused.kicked
        refused.close()
        handle.write_eof()


async def concurrent(node, lobby, games):
    """Keep more requests open than the script mailbox can hold."""
    rules = '''login={subject="game.login",timeout_ms=10000},
               before_transfer={subject="game.move",timeout_ms=10000}'''
    extra = '''on_login=function(p) assert(p.name) end,
               commands={alive=function() return "still serving" end},'''
    node.start(source(node, lobby, games, rules, extra))
    async with node.client() as worker:
        reader, handle = await subscribe(worker, "game.*")
        allowed = login(node, "Operator")
        inbox, _ = await receive(reader, "login", "Operator", default="lobby")
        await publish(worker, inbox, CONTINUE)
        player = await allowed
        assert player.where() == "lobby"
        with ExitStack() as stack:
            queue = []
            for i in range(96):
                client = stack.enter_context(Client(node.game, 2, PROTOCOL, "Play.EXAMPLE"))
                name = f"Pending{i:03}"
                client.send(0, login_start(name, offline(name), PROTOCOL))
                inbox, _ = await receive(reader, "login", name, default="lobby")
                queue.append((name, client, inbox))
            assert metrics(node)['rift_decision_in_flight{hook="login"}'] == len(queue)
            player.command("alive")
            assert b"still serving" in await asyncio.wait_for(asyncio.to_thread(player.message), 2)
            for name, client, inbox in reversed(queue):
                await publish(worker, inbox, json.dumps({"action": "deny", "reason": name}).encode())
                packet, reason = await asyncio.to_thread(client.receive)
                assert packet == 0 and name.encode() in reason
        player.command("server games")
        assert unpack_message(await read_frame(reader))[0] == b"game.move"
        player.close()
        await eventually(lambda: metrics(node)['rift_decision_in_flight{hook="before_transfer"}'], lambda n: n == 0, 2)
        assert node.command("bus")["queue_bytes"] == 0
        handle.write_eof()


async def federation(nodes, lobby, games):
    left, right = nodes
    left.start(source(left, lobby, games, 'login={subject="game.login", responder="plugin"}', peer=right))
    right.start(source(right, lobby, games, "", peer=left))
    async with right.client() as worker, right.client("RIFT_TEST_VIEW") as viewer:
        reader, handle = await subscribe(worker, "game.*", "shared")
        await eventually(lambda: left.command("bus publish game.ready ready"), lambda s: s["delivered"] == 1)
        assert unpack_message(await read_frame(reader))[2] == b"ready"
        pending = login(left, "Remote")
        inbox, _ = await receive(reader, "login", "Remote", default="lobby")
        await publish(viewer, inbox, CONTINUE)
        await publish(worker, inbox, b'{"action":"deny","reason":"From another proxy"}')
        player = await pending
        assert b"From another proxy" in player.kicked
        player.close()
        handle.write_eof()


def main():
    binary = binary_argument()
    for test in (lifecycle, failure_modes, component_priority, concurrent, federation):
        names = ["alpha", "bravo"] if test is federation else ["solo"]
        with ExitStack() as stack:
            lobby, games = Backend("lobby", -1), Backend("games", -1)
            for backend in (lobby, games):
                stack.callback(backend.close)
            nodes = stack.enter_context(network(binary, names))
            try:
                asyncio.run(asyncio.wait_for(test(nodes if test is federation else nodes[0], lobby, games), 45))
            except Exception:
                for node in nodes:
                    if node.log.exists():
                        print(node.log.read_text())
                raise
            assert not lobby.errors and not games.errors, (lobby.errors, games.errors)
        print(f"ok remote decisions {test.__name__}")


if __name__ == "__main__":
    main()
