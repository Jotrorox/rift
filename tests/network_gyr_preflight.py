#!/usr/bin/env python3
"""Exercise full-duplex relay and old-world traffic during replacement."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
import socket
import struct
import threading
import zlib

from minecraft import PROTOCOLS, ROOT, string, varint
from bungeecord_wire import PluginClient, eventually
from network_wire import Backend, join_game, nbt_text, network


@contextmanager
def pair(binary, threshold):
    with ExitStack() as stack:
        lobby = Backend("lobby", 11, threshold=threshold)
        games = Backend("games", 22, threshold=0 if threshold != 0 else -1)
        stack.callback(lobby.close)
        stack.callback(games.close)
        port = stack.enter_context(network(binary, {"lobby": lobby, "games": games},
                                           hubs=(), on_kick="disconnect"))
        # If a blocked write fails an assertion, release both peer sockets
        # before asking the proxy process to drain its players.
        stack.callback(lobby.fail_connections)
        stack.callback(games.fail_connections)
        client = stack.enter_context(PluginClient(port, chat=False))
        client.read_timeout = 4
        client.joined("lobby")
        yield client, lobby.connections[0], games


def current_packets(binary, threshold):
    """The candidate cannot finish login until the client sees the old frames."""
    with pair(binary, threshold) as (client, record, games):
        source = record["peer"]
        received = threading.Event()
        ready = []
        frames = [string("rift:old") + bytes([i]) * (i * 43 + 1) for i in range(40)]

        def wait_for_delivery():
            for frame in frames:
                source.send(0x18, frame)
            # Leave headroom under this fixture's 1.5 s login deadline. A
            # proxy which waits for Login Success before relaying will fail.
            ready.append(received.wait(1.2))

        games.on_login = wait_for_delivery
        client.command("server games")
        try:
            for index, frame in enumerate(frames):
                event = client.next_packet()
                assert event == ("payload", frame), (index, event)
        finally:
            received.set()
        client.joined("games")
        client.probe("games")
        assert ready == [True], "current backend stalled during preflight"
        assert client.joins == [11, 22] and client.transitions == 1


def current_kick(binary, threshold, queued=False):
    with pair(binary, threshold) as (client, record, games):
        source = record["peer"]
        reason = nbt_text("The current backend closed this session")
        previous = string("rift:old") + bytes(range(256)) * 2

        def kick_before_success():
            if queued:
                source.send(0x18, previous)
            source.send(0x20, reason)

        games.on_login = kick_before_success
        client.command("server games")
        if queued:
            assert client.next_packet() == ("payload", previous)
        event = client.next_packet()
        assert event == ("disconnect", reason), ("old kick lost to Login Success", event)
        assert not client.transitions and client.joins == [11]


def cancelled_candidate(binary):
    """A departing player closes a stalled destination before login times out."""
    with pair(binary, 256) as (client, _, games):
        opened = threading.Event()
        release = threading.Event()

        def pause_login():
            opened.set()
            release.wait(4)

        games.on_login = pause_login
        games.login_fail = True
        client.command("server games")
        try:
            assert opened.wait(2), "candidate never reached login"
            client.socket.shutdown(socket.SHUT_RDWR)
            pending = games.connections[0]["socket"]
            pending.settimeout(1)  # The configured login timeout is 1.5 s.
            try:
                assert pending.recv(1) == b"", "candidate received unexpected traffic"
            except ConnectionResetError:
                pass
        finally:
            release.set()


def backend_reconfiguration(binary, respawn=False):
    """A backend's own Start Configuration preempts a pending transfer."""
    with pair(binary, 256) as (client, record, games):
        source = record["peer"]
        start = client.packets["start_configuration"]
        ack = client.packets["configuration_ack"]
        delivered = threading.Event()

        def reconfigure():
            source.send(start)
            delivered.wait(1)

        games.on_login = reconfigure
        client.command("server games")
        # Delay the acknowledgement so a ready candidate races with the
        # changed clientbound phase. A second Start would corrupt the stream.
        try:
            assert client.receive() == (start, b"")
        finally:
            delivered.set()
        eventually(lambda: games.connections[0]["socket"].fileno() < 0,
                   "pending transfer cancelled on reconfiguration", timeout=1)
        client.send(ack)
        client.phase = "configuration"
        eventually(lambda: (ack, b"") in record["packets"], "original backend acknowledgement")
        source.send(3)
        assert client.next_packet() == ("packet", (3, b""))
        eventually(lambda: (3, b"") in record["packets"], "original backend finish")
        if respawn:
            spawn = b"\0" + string("minecraft:overworld") + struct.pack(">q", 11)
            source.send(0x50, spawn + bytes([1, 255, 0, 1, 0, 0, 63, 0]))
        else:
            source.send(0x30, join_game(11))
        source.send(0x18, string("rift:joined") + string("lobby"))
        client.joined("lobby")
        client.probe("lobby")
        assert client.joins == ([11] if respawn else [11, 11])
        # Once the old exchange has finished, a new switch may proceed.
        games.on_login = None
        client.command("server games")
        client.joined("games")
        client.probe("games")


def terminal_bundle(binary, threshold, graceful):
    with pair(binary, threshold) as (client, record, _):
        source = record["peer"]
        source.send(0)
        assert client.next_packet() == ("packet", (0, b""))
        if graceful:
            source.send(0x20, nbt_text("End of bundle"))
        else:
            source.socket.shutdown(socket.SHUT_WR)
        closed = client.next_packet()
        assert closed == ("packet", (0, b"")), ("disconnect inside an open bundle", closed)
        kind, reason = client.next_packet()
        assert kind == "disconnect" and reason, (kind, reason)
        if graceful:
            assert reason == nbt_text("End of bundle")


def duplex(binary, threshold, switch):
    """Saturate both directions and check every payload, including ordering.

    With a compressed frontend and a plain destination a single frontend
    read contains many batches of backend output. A relay that only looks
    for replies after exhausting its input can deadlock with an echo server.
    """
    with pair(binary, threshold) as (client, _, games):
        if switch:
            client.command("server games")
            client.joined("games")
        server = games.name if switch else "lobby"
        request = string("rift:probe")
        response = request + string(server)
        size = 32000
        count = 256
        chunk = b"x" * size

        def send():
            for index in range(count):
                client.send(0x15, request + struct.pack(">I", index) + chunk)

        with ThreadPoolExecutor(max_workers=1) as pool:
            sender = pool.submit(send)
            for index in range(count):
                packet, body = client.receive()
                assert packet == 0x18 and body == response + struct.pack(">I", index) + chunk, (
                    threshold, server, index, packet, len(body))
            sender.result()
        client.probe(server)


def independent_sessions(binary):
    """A long burst of translated terrain must not monopolize the relay."""
    import translate_matrix as matrix
    with ExitStack() as stack:
        listener = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
        config = matrix.network({777: listener.getsockname()[1]})
        port, _ = stack.enter_context(matrix.proxy(binary, config))
        _, _, old, world = stack.enter_context(matrix.session(port, listener, 335, 777, True))
        _, _, other, second = stack.enter_context(matrix.session(port, listener, 776, 777, True))
        column, _ = matrix.column(777)
        packet = varint(PROTOCOLS[777]["chunk"]) + column
        assert world.threshold is not None and len(packet) >= world.threshold
        frame = varint(len(packet)) + zlib.compress(packet)
        count = 768
        burst = (varint(len(frame)) + frame) * count
        started = threading.Event()

        def drain():
            first = None
            for _ in range(count):
                pid, data = old.receive()
                assert pid == PROTOCOLS[335]["chunk"]
                if first is None:
                    first = data
                    started.set()
                assert data == first

        # Send all the terrain in one write. Inject the other player's
        # message only after the first translated column reaches the client.
        with ThreadPoolExecutor(max_workers=1) as pool:
            receiver = pool.submit(drain)
            world.socket.sendall(burst)
            assert started.wait(matrix.TIMEOUT)
            marker = string("rift:matrix") + b"echo"
            second.send(PROTOCOLS[777]["payload"], marker)
            matrix.expect(other, PROTOCOLS[776]["payload"], marker)
            completed = receiver.done()
            receiver.result()
            assert not completed, "another player had to wait for the entire terrain burst"


def shared_terrain(binary):
    """Equal compressed columns can share inflation, never per-player conversion."""
    import translate_matrix as matrix

    def lights(v, value):
        sky = varint(2048) + bytes([value]) * 2048
        return matrix.mask(v, 255) + matrix.mask(v, 0) * 3 + varint(8) + sky * 8 + b"\0"

    body, world = matrix.column(777)
    suffix = matrix.light(777, world)
    assert body.endswith(suffix)
    prefix = body[:-len(suffix)]
    source = PROTOCOLS[777]["chunk"]

    def send(pair, value):
        v, _, front, peer = pair
        peer.send(source, prefix + lights(777, value))
        converted = matrix.expect(front, PROTOCOLS[v]["chunk"])
        assert converted.endswith(lights(v, value))

    with ExitStack() as stack:
        listener = stack.enter_context(socket.create_server(("127.0.0.1", 0)))
        config = matrix.network({777: listener.getsockname()[1]})
        port, log = stack.enter_context(matrix.proxy(binary, config))
        monitor = matrix.metrics_port(log)

        def verify(columns, hits):
            current = matrix.metrics(monitor)
            assert current["rift_terrain_cached_columns"] == columns, current
            assert current["rift_terrain_cache_hits_total"] == hits, current

        with matrix.session(port, listener, 776, 777, True) as first:
            send(first, 0)
            verify(0, 0)
            with matrix.session(port, listener, 775, 777, True) as second:
                # Same coordinates and byte count, different light values.
                for value in range(65):
                    send(first, value)
                    send(second, value)
                verify(64, 65)
                send(second, 0)  # The first column was evicted.
                verify(64, 65)
                send(first, 0)
                verify(64, 66)

                # An otherwise identical stream with an incorrect checksum
                # must still go through zlib and close just that connection.
                packet = varint(source) + prefix + lights(777, 0)
                frame = bytearray(varint(len(packet)) + zlib.compress(packet))
                frame[-1] ^= 1
                second[3].socket.sendall(varint(len(frame)) + frame)
                try:
                    pid, _ = second[2].receive()
                except EOFError:
                    pass
                else:
                    assert pid == PROTOCOLS[775]["disconnect"], pid
            send(first, 0)
            verify(0, 66)
        matrix.verify_drained(monitor, 2)


def check(binary):
    for threshold in (-1, 0, 256):
        current_packets(binary, threshold)
        current_kick(binary, threshold)
        current_kick(binary, threshold, queued=True)
        terminal_bundle(binary, threshold, True)
        terminal_bundle(binary, threshold, False)
    cancelled_candidate(binary)
    backend_reconfiguration(binary)
    backend_reconfiguration(binary, respawn=True)
    duplex(binary, -1, False)
    duplex(binary, -1, True)
    duplex(binary, 0, True)
    independent_sessions(binary)
    shared_terrain(binary)
    print("PASS: fair preflight delivery, cancellation, backend reconfiguration, terminal kicks, "
          "bundle closure on kick or EOF, full-duplex streaming, independent players and shared terrain")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "rift")
    check(parser.parse_args().binary.resolve())
