#!/usr/bin/env python3
"""Loopback Java 1.19.4 through 1.20.4 peers for Rift's configuration boundary."""

import argparse
import io
from pathlib import Path
import struct
import threading
import time

from minecraft import (
    Client, PROTOCOLS, client_settings, empty_chat_update, login_start, read_varint, string, varint,
)
from proxy import Backend, offline
from translate_wild import codec as wild_codec, nbt_value
from translate_wire import join, network


OLD, NEW = 763, 764
# The adjacent protocols on either side exercise two translation stages.
WILD, ARMORED = 762, 765
CREATIVE_ID = {OLD: 0x2B, NEW: 0x2E, ARMORED: 0x2F}
CONFIG_IDS = {NEW: (6, 7, 8), ARMORED: (7, 8, 9)}  # Pack, features, tags.
KEEP = bytes.fromhex("deadbeef05060708")
PING = b"PING"
FEATURES = b"\x01" + string("minecraft:vanilla")
TAG_KEY = string("minecraft:game_event") + b"\x01" + string("test:heard")
CONFIG_PLUGIN = string("test:config") + b"custom-handoff"
CLIENT_PLUGIN = string("test:hello") + b"hello" * 100
BRAND = string("minecraft:brand") + string("Independent")
SERVER_BRAND = string("minecraft:brand") + string("Legacy")
# Old plugins could append extra data after the brand. Modern clients
# require the string to consume the entire payload.
LEGACY_BRAND = SERVER_BRAND + b"extra"
# A 763 peer cannot consent to a configuration-only resource pack.
PACK = string("https://example.invalid/fixture.zip") + string("") + b"\0\0"
RESET = string("test:reset")
STOP = string("test:stop")
READY = string("test:ready")
RECEIPT = string("test:received")
CREATIVE = b"\0\x24"
KICK = string('{"text":"This world is closed.","color":"red"}')
WORLD = string("minecraft:overworld")
GLOBAL = string("minecraft:the_nether") + struct.pack(">q", 456)
BATCH_RATE = struct.pack(">f", 64)


def tags(protocol):
    # Equip and teleport shifted one place after merging two game events.
    return b"\x01" + TAG_KEY + (b"\x02\x16\x2c" if protocol == OLD else b"\x02\x15\x2b")


def key(value):
    return struct.pack(">H", len(value)) + value.encode()


def announcement(protocol, player):
    text = player + " joined"
    if protocol >= ARMORED:
        return b"\x0a\x08" + key("text") + key(text) + b"\0\0"
    return string('{"text":"' + text + '"}') + b"\0"


def compound(protocol):
    return b"\x0a\0\0" if protocol == OLD else b"\x0a"


def vanilla_codec(protocol):
    # Use all six vanilla registries and their original numeric IDs.
    data = wild_codec(OLD)
    if protocol == OLD:
        return data
    data = b"\x0a" + data[3:]
    registries = nbt_value(io.BytesIO(data[1:]), 10)
    patterns = registries["minecraft:trim_pattern"]["value"]
    assert len(registries) == 6 and len(patterns) == 16
    for row in patterns:
        asset = b"\x08" + key("asset_id") + key(row["element"]["asset_id"])
        assert data.count(asset + b"\0") == 1
        data = data.replace(asset + b"\0", asset + b"\x01" + key("decal") + b"\0\0")
    return data


def codec(protocol, entity):
    if protocol == WILD:
        return wild_codec(WILD)
    if entity == 9:
        return vanilla_codec(protocol)
    # Deliberately use a datapack trim name and independent registry bytes
    # per world, large enough to cross several retained-memory pages.
    # A canned vanilla codec or stale handoff would fail.
    custom = (bytes(range(256)) + bytes([entity])) * 79
    return (compound(protocol) + b"\x0a" + key("minecraft:trim_pattern")
            + b"\x08" + key("type") + key("minecraft:trim_pattern")
            + b"\x09" + key("value") + b"\x0a" + struct.pack(">i", 1)
            + b"\x03" + key("id") + bytes(4)
            + b"\x08" + key("name") + key("test:trim_" + str(entity))
            + b"\x0a" + key("element")
            + b"\x08" + key("asset_id") + key("test:pattern")
            + b"\x07" + key("test:custom") + struct.pack(">i", len(custom)) + custom
            + (b"\x01" + key("decal") + b"\0" if protocol >= NEW else b"")
            + bytes(4))


def world(protocol, entity, cooldown=200):
    head = struct.pack(">i?", entity, True)
    modes = b"\x01\xff"
    worlds = b"\x01" + WORLD
    limits = varint(250) + b"\x08\x04\x00\x01"
    location = WORLD + WORLD + struct.pack(">q", -123456789)
    modes_info = b"\x00\x01"
    tail = b"\x01" + GLOBAL + (varint(cooldown) if protocol >= OLD else b"")
    if protocol <= OLD:
        return (head + modes + worlds + codec(protocol, entity) + location + limits + modes_info + tail,
                location + modes + modes_info + b"\x00" + tail)
    return head + worlds + limits + b"\0" + location + modes + modes_info + tail, None


def item(protocol):
    return (b"\x01\x05\x01" + compound(protocol) + b"\x08" + key("test")
            + key("stack" * 100) + b"\0")


def chunk(protocol):
    # A singleton palette crosses a VarInt size boundary. Older vanilla
    # leaves one padding byte for this zero-long block container.
    section = (bytes(3) + varint(16300 if protocol == OLD else 16441)
               + b"\0\0\x01\0" + (b"\0" if protocol == OLD else b""))
    return (struct.pack(">ii", 2, -5) + compound(protocol) + b"\0"
            + varint(len(section)) + section + b"\x01\0\0\x05\x01"
            + compound(protocol) + bytes(7))


def preamble(protocol):
    ids = {
        OLD: (0x0C, 0x34, 0x4D, 0x6D),
        NEW: (0x0B, 0x36, 0x4F, 0x6F),
        ARMORED: (0x0B, 0x36, 0x51, 0x73),
    }[protocol]
    return zip(ids, (b"\x02\0", struct.pack(">Bff", 0, 0.05, 0.1), b"\x02", b"\0"))


def expect(peer, code, body=b""):
    actual, data = peer.receive()
    # Legacy transfers use a keep-alive barrier to drain the old world.
    if code == 0x28 and actual == 0x23:
        assert len(data) == 8
        peer.send(0x12, data)
        actual, data = peer.receive()
    if code == 0x28 and actual == 0x65:
        assert data == string('{"text":""}') * 2  # Clear old tab header/footer.
        expect(peer, 0x0E, b"\x01")  # Reset title.
        actual, data = peer.receive()
    assert (actual, data) == (code, body), (hex(actual), data[:100], hex(code), body[:100])


class Server(Backend):
    def __init__(self, protocol, name, entity, early=False, omit_tags=False):
        self.version = protocol
        self.entity = entity
        self.early = early
        self.omit_tags = omit_tags
        self.logins = []
        self.prejoin = []
        self.announcements = ()
        self.brands = []
        super().__init__(name, threshold=96)

    def start(self, peer):
        packet, data = peer.receive()
        stream = io.BytesIO(data)
        assert packet == 0 and read_varint(stream) == self.version
        stream.read(read_varint(stream) + 2)
        assert read_varint(stream) == 2 and not stream.read()
        packet, data = peer.receive()
        stream = io.BytesIO(data)
        user = stream.read(read_varint(stream)).decode()
        ident = offline(user)
        assert packet == 0 and data == login_start(user, ident, self.version), data
        self.logins.append(user)
        peer.send(3, varint(self.threshold))
        peer.threshold = self.threshold
        peer.send(2, ident.bytes + string(user) + b"\0")
        if self.version >= NEW:
            expect(peer, 3)

    def configure(self, peer, entity, again):
        pack, features, update_tags = CONFIG_IDS[self.version]
        if again:
            peer.send(PROTOCOLS[self.version]["start_configuration"])
            expect(peer, 0x0B)
        peer.send(3, KEEP)
        peer.send(4, PING)
        peer.send(5, codec(self.version, entity))
        peer.send(0, CONFIG_PLUGIN)
        peer.send(features, FEATURES)
        peer.send(update_tags, tags(self.version))
        waiting = {3: KEEP, 4: PING}
        # Gate reconfiguration and staged transfers on remembered preferences
        # as well as the first login. The current client remains in play.
        if self.early:
            waiting[0] = client_settings(OLD)
            waiting[1] = BRAND
        if self.early and not again and len(self.logins) == 1:
            identity = bytes(range(16)) if self.version == ARMORED else b""
            peer.send(pack, identity + PACK)
            waiting[5] = identity + varint(1)  # Declined.
        while waiting:
            pid, body = peer.receive()
            if pid == 0:
                self.prejoin.append(body)
            if pid == 1 and body == BRAND:
                self.brands.append(body)
            if pid in waiting:
                assert body == waiting.pop(pid), (pid, body)
            else:
                assert pid in (0, 1), (pid, body)
        peer.send(2)
        while True:
            pid, body = peer.receive()
            if pid == 2:
                assert not body
                return
            if pid == 1 and body == BRAND:
                self.brands.append(body)
            assert pid in (0, 1), (pid, body)

    def session(self, sock):
        with Client.__new__(Client) as peer:
            peer.socket, peer.reader = sock, sock.makefile("rb")
            peer.threshold = None
            peer.compressed_packets = peer.sent_compressed_packets = 0
            peer.deadline = time.monotonic() + 30
            self.start(peer)
            self.serve(peer)

    def serve(self, peer):
        protocol = self.version
        packet = PROTOCOLS[protocol]
        entity = self.entity
        while True:
            if protocol >= NEW:
                self.configure(peer, entity, entity != self.entity)
            for name in self.announcements:
                peer.send(packet["system_chat"], announcement(protocol, name))
            opening = [(packet["join"], world(protocol, entity)[0])]
            if protocol == OLD and not self.omit_tags:
                # Exercise a single server flush. Sending these small frames
                # individually can hold the brand and tags behind a delayed
                # TCP acknowledgement past the proxy's lookahead window.
                opening.extend([(0x17, LEGACY_BRAND), *preamble(OLD),
                                (0x6B, FEATURES), (0x6E, tags(OLD))])
            peer.send_batch(opening)
            if self.omit_tags:
                # A legacy server can wait for settings with only a partial
                # play frame in flight. Configuration must finish anyway.
                difficulty = b"\0\x0C\x02\0"  # Uncompressed, threshold enabled.
                peer.socket.sendall(varint(len(difficulty)) + difficulty[:1])
                expect(peer, packet["settings"], client_settings(NEW))
                peer.socket.sendall(difficulty[1:])
            peer.send(0x14 if protocol == OLD else 0x15, b"\x00\x01\x00\x09" + item(protocol))
            if protocol >= NEW:
                peer.send(0x0D)
            peer.send(packet["chunk"], chunk(protocol))
            if protocol >= NEW:
                peer.send(0x0C, b"\x01")
            peer.send(0x1E if protocol == OLD else 0x1F,
                      struct.pack(">ii", *((2, -5) if protocol == OLD else (-5, 2))))
            peer.send(packet["payload"], READY + bytes([entity]))
            acknowledged = protocol == OLD
            while True:
                pid, body = peer.receive()
                if pid == packet["settings"]:
                    self.settings.append(body)
                    continue
                if pid == packet["server_payload"]:
                    if body == BRAND:
                        self.brands.append(body)
                    if body == STOP:
                        # Refuse a new configuration on an existing socket.
                        if protocol == OLD:
                            # The refusal belongs to this opening, before
                            # the proxy offers a registry to the client.
                            peer.send_batch([
                                (packet["join"], world(protocol, entity + 1)[0]),
                                (packet["disconnect"], KICK),
                            ])
                        else:
                            peer.send(packet["start_configuration"])
                            expect(peer, packet["configuration_ack"])
                            peer.send(1, kick(protocol))
                        peer.receive()
                        return
                    if body == RESET:
                        entity += 1
                        break
                    if body == CLIENT_PLUGIN:
                        self.prejoin.append(body)
                    continue
                if pid == packet["batch_reply"]:
                    assert not acknowledged and body == BATCH_RATE
                    acknowledged = True
                    continue
                if pid == CREATIVE_ID[protocol]:
                    assert body == CREATIVE + item(protocol)
                    assert acknowledged, "missing chunk-batch flow control"
                    peer.send(packet["payload"], RECEIPT + bytes([entity]))
                    continue
                raise AssertionError((protocol, hex(pid), body[:80]))


class InvalidRegistry(Server):
    def serve(self, peer):
        # Truncate after several pages of valid data, both in the old
        # inline representation and in the new configuration packet.
        if self.version == OLD:
            peer.send(PROTOCOLS[OLD]["system_chat"], announcement(OLD, "Rejected"))
            data = world(OLD, self.entity)[0]
            peer.send(0x28, data[:data.index(codec(OLD, self.entity)) + 12000])
        else:
            peer.send(5, codec(self.version, self.entity)[:-1])
            peer.send(2)
        while True:
            pid, _ = peer.receive()
            assert pid in (0, 1, 8, 13), "proxy acknowledged a malformed registry"


def configuration(client, protocol, server, entity, initial):
    _, features, update_tags = CONFIG_IDS[protocol]
    if not initial:
        expect(client, PROTOCOLS[protocol]["start_configuration"])
        client.send(0x0B)
    if initial:
        client.send(0, client_settings(protocol))
        client.send(1, BRAND)
        client.send(1, CLIENT_PLUGIN)
    expected = {5: codec(protocol, entity), features: FEATURES, update_tags: tags(protocol)}
    if server.omit_tags:
        del expected[update_tags]
    waiting_for_defaults = server.omit_tags
    if not server.omit_tags:
        expected[0] = CONFIG_PLUGIN if server.version >= NEW else SERVER_BRAND
    while True:
        pid, body = client.receive()
        if pid == 2:
            assert not body and not expected and not waiting_for_defaults, (body, expected.keys())
            client.send(2)
            return
        if pid in (3, 4):
            assert body == (KEEP if pid == 3 else PING)
            client.send(pid, body)
            continue
        if pid == 6 and protocol == ARMORED and not initial:
            assert body == b"\0"  # Pop the previous world's resource packs.
            continue
        if pid == update_tags and waiting_for_defaults:
            assert len(body) > 16000
            assert string("minecraft:mineable/shovel") in body
            assert string("minecraft:camel_sand_step_sound_blocks") in body
            waiting_for_defaults = False
            continue
        assert pid in expected and body == expected.pop(pid), (pid, body[:100], expected.keys())


def play(client, protocol, server, entity, initial=False):
    packet = PROTOCOLS[protocol]
    if protocol >= NEW:
        configuration(client, protocol, server, entity, initial)
    expected, reset = world(protocol, entity)
    expect(client, packet["join"], expected)
    if protocol == ARMORED and server.version == OLD:
        expect(client, 0x20, b"\x0D" + bytes(4))  # Close terrain loading screen.
    if protocol == OLD and not initial:
        expect(client, packet["respawn"], reset)
        for name in server.announcements:
            expect(client, packet["system_chat"], announcement(protocol, name))
    if server.omit_tags:
        expect(client, 0x0B, b"\x02\0")
    if server.version == OLD and not server.omit_tags:
        if protocol == OLD:
            expect(client, packet["payload"], LEGACY_BRAND)
        for pid, payload in preamble(protocol):
            expect(client, pid, payload)
        if protocol >= NEW:
            for name in server.announcements:
                expect(client, packet["system_chat"], announcement(protocol, name))
    if protocol == OLD:
        expect(client, 0x6B, FEATURES)
        if server.version >= NEW:
            expect(client, packet["payload"], CONFIG_PLUGIN)
        expect(client, 0x6E, tags(OLD))
    expect(client, 0x14 if protocol == OLD else 0x15, b"\x00\x01\x00\x09" + item(protocol))
    if protocol >= NEW:
        expect(client, 0x0D)
    expect(client, packet["chunk"], chunk(protocol))
    if protocol >= NEW:
        expect(client, 0x0C, b"\x01")
        client.send(7, BATCH_RATE)
    expect(client, 0x1E if protocol == OLD else 0x1F,
           struct.pack(">ii", *((2, -5) if protocol == OLD else (-5, 2))))
    expect(client, packet["payload"], READY + bytes([entity]))
    if protocol >= NEW and server.version == OLD:
        client.send(0x1D if protocol == NEW else 0x1E, KEEP)
        expect(client, 0x34, KEEP)
    client.send(CREATIVE_ID[protocol], CREATIVE + item(protocol))
    expect(client, packet["payload"], RECEIPT + bytes([entity]))


def exercise(binary, protocol, target):
    lobby = Server(target, "lobby", 9, early=protocol == OLD)
    games = Server(protocol, "games", 29)
    broken = InvalidRegistry(target, "broken", 49)
    with network(binary, lobby, games, broken) as port:
        with Client(port, 2, protocol) as client:
            client.read_timeout = 7
            join(client, protocol, "Rifter")
            if protocol == OLD:
                client.send(PROTOCOLS[protocol]["server_payload"], BRAND)
                client.send(8, client_settings(OLD))
            play(client, protocol, lobby, 9, initial=True)
            if protocol == OLD:
                assert client_settings(OLD) in lobby.prejoin
            else:
                assert client_settings(protocol) in lobby.settings and CLIENT_PLUGIN in lobby.prejoin
            # A second Join from the same server changes the trim registry.
            client.send(PROTOCOLS[protocol]["server_payload"], RESET)
            play(client, protocol, lobby, 10)
            # The candidate cannot replace the active world until
            # its full registry has been validated.
            client.send(4, string("server broken") + bytes(16) + empty_chat_update(protocol))
            pid, body = client.receive()
            assert pid == PROTOCOLS[protocol]["system_chat"] and body, (pid, body[:100])
            assert broken.logins == ["Rifter"]
            client.send(CREATIVE_ID[protocol], CREATIVE + item(protocol))
            expect(client, PROTOCOLS[protocol]["payload"], RECEIPT + bytes([10]))
            # Cross the phase boundary on a local transfer in each direction.
            for destination in (games, lobby):
                # Another player's broadcast may win the race with Join.
                # Both messages belong to the destination after its Join.
                if protocol == OLD or destination.version == OLD:
                    destination.announcements = ("Alex", "Sam")
                client.send(4, string("server " + destination.name) + bytes(16) + empty_chat_update(protocol))
                play(client, protocol, destination, destination.entity)
            assert client.compressed_packets >= 4
            assert len(lobby.brands) >= 2 and games.brands, (lobby.brands, games.brands)
            ids = PROTOCOLS[protocol]
            client.send(ids["server_payload"], STOP)
            if protocol >= NEW:
                expect(client, ids["start_configuration"])
                client.send(ids["configuration_ack"])
            expect(client, 1 if protocol >= NEW else ids["disconnect"], kick(protocol))
    assert lobby.logins == ["Rifter", "Rifter"] and games.logins == ["Rifter"]


class RegistryChain(Server):
    def serve(self, peer):
        if self.version == NEW:
            self.configure(peer, self.entity, False)
        ids = PROTOCOLS[self.version]
        peer.send(ids["join"], world(self.version, self.entity)[0])
        if self.version == WILD:
            peer.send(0x1E, bytes(8))  # End the configuration lookahead.
        peer.send(ids["payload"], READY)
        while True:
            pid, body = peer.receive()
            if pid == ids["settings"]:
                continue
            assert (pid, body) == (ids["server_payload"], CLIENT_PLUGIN)
            peer.send(ids["payload"], RECEIPT)


def via_wild(binary, protocol, target):
    # 762 and 764 disagree about trim patterns, biome IDs and the phase
    # carrying those registries. Verify the 763 intermediate codec by
    # checking the final wire representation and a play round trip.
    server = RegistryChain(target, "lobby", 9)
    with network(binary, server) as port:
        with Client(port, 2, protocol) as client:
            client.read_timeout = 7
            join(client, protocol, "Rifter")
            ids = PROTOCOLS[protocol]
            if protocol == NEW:
                client.send(0, client_settings(protocol))
                pid, registry = client.receive()
                assert pid == 5 and registry[0] == 10
                data = nbt_value(io.BytesIO(registry[1:]), 10)
                patterns = data["minecraft:trim_pattern"]["value"]
                assert len(patterns) == 16 and all("decal" in row["element"] for row in patterns)
                expect(client, 7, FEATURES)
                pid, body = client.receive()
                assert pid == 8 and string("minecraft:mineable/shovel") in body
                expect(client, 2)
                client.send(2)
                # The old backend did not supply a portal cooldown.
                expect(client, ids["join"], world(NEW, 9, cooldown=0)[0])
                expect(client, 0x1F, bytes(8))
            else:
                client.send(ids["settings"], client_settings(protocol))
                pid, body = client.receive()
                assert pid == ids["join"]
                before, after = world(WILD, 9)[0].split(wild_codec(WILD))
                stream = io.BytesIO(body)
                assert stream.read(len(before)) == before
                assert stream.read(3) == b"\x0a\0\0"
                data = nbt_value(stream, 10)
                assert stream.read() == after
                patterns = data["minecraft:trim_pattern"]["value"]
                assert len(patterns) == 11 and all("decal" not in row["element"] for row in patterns)
                flags = b"\x02" + string("minecraft:vanilla") + string("minecraft:update_1_20")
                expect(client, 0x6B, flags)
                expect(client, ids["payload"], CONFIG_PLUGIN)
                pid, body = client.receive()
                assert pid == 0x6E and TAG_KEY + b"\x02\x17\x2f" in body
            assert len(data) == 6 and "minecraft:worldgen/biome" in data
            expect(client, ids["payload"], READY)
            client.send(ids["server_payload"], CLIENT_PLUGIN)
            expect(client, ids["payload"], RECEIPT)


def kick(protocol):
    if protocol < ARMORED:
        return KICK
    return (b"\x0a\x08" + key("text") + key("This world is closed.")
            + b"\x08" + key("color") + key("red") + b"\0")


def initial_controls(peer, protocol):
    # A legacy server can wait for both replies before it supplies its
    # registry. In 761 all four packet IDs differ from the 763 boundary.
    keep, ping, keep_reply, pong = {
        761: (0x1F, 0x2E, 0x11, 0x1F),
        OLD: (0x23, 0x32, 0x12, 0x20),
    }[protocol]
    peer.send(keep, KEEP)
    peer.send(ping, PING)
    expected = {keep_reply: KEEP, pong: PING}
    while expected:
        pid, body = peer.receive()
        assert pid in expected and body == expected.pop(pid), (pid, body, expected)


class EarlyControls(Server):
    def serve(self, peer):
        initial_controls(peer, self.version)
        # These arrive in the same read-ahead window, but now belong
        # to the player's play connection, after their settings.
        peer.send_batch([
            (0x28, world(OLD, self.entity)[0]),
            (0x23, KEEP[::-1]),
            (0x32, PING[::-1]),
        ])
        expect(peer, 8, client_settings(OLD))
        expect(peer, 0x0D, BRAND)
        expect(peer, 0x0D, CLIENT_PLUGIN)
        expect(peer, 0x12, KEEP[::-1])
        expect(peer, 0x20, PING[::-1])
        peer.send(0x17, READY)
        expect(peer, CREATIVE_ID[OLD], CREATIVE + item(OLD))
        peer.send(0x17, RECEIPT)


def pre_join_controls(binary):
    server = EarlyControls(OLD, "lobby", 9, omit_tags=True)
    with network(binary, server) as port:
        for protocol in (NEW, ARMORED):
            with Client(port, 2, protocol) as client:
                client.read_timeout = 7
                join(client, protocol, f"Visitor{protocol}")
                configuration(client, protocol, server, 9, initial=True)
                expect(client, 0x29, world(protocol, 9)[0])
                if protocol == ARMORED:
                    expect(client, 0x20, b"\x0D" + bytes(4))
                expect(client, 0x24, KEEP[::-1])
                client.send(PROTOCOLS[protocol]["keepalive_reply"], KEEP[::-1])
                expect(client, 0x33, PING[::-1])
                client.send(0x23 if protocol == NEW else 0x24, PING[::-1])
                expect(client, 0x18, READY)
                client.send(CREATIVE_ID[protocol], CREATIVE + item(protocol))
                expect(client, 0x18, RECEIPT)


class EarlyDisconnect(Server):
    def serve(self, peer):
        # Both backends already sent Login Success. Neither sends a Join.
        if self.version == 761:
            initial_controls(peer, self.version)
        code = PROTOCOLS[self.version]["disconnect"] if self.version <= OLD else 1
        peer.send(code, kick(self.version))
        while True:
            pid, _ = peer.receive()
            assert pid in (0, 1, 8, 13), "unexpected response to Disconnect"


def early_disconnect(binary, protocol, target):
    server = EarlyDisconnect(target, "closed", 9)
    with network(binary, server) as port:
        with Client(port, 2, protocol) as client:
            client.read_timeout = 7
            join(client, protocol, "Visitor")
            # A modern player is still configuring. A 763 player went
            # straight to play. Preserve the server's whole chat component.
            expect(client, 1 if protocol >= NEW else 0x1A, kick(protocol))
    assert server.logins == ["Visitor"]


class SharedRegistry(Server):
    def __init__(self):
        self.both_configured = threading.Event()
        self.resume_join = threading.Event()
        super().__init__(NEW, "shared", 9)

    def configure(self, peer, entity, again):
        super().configure(peer, entity, again)
        if not again and len(self.logins) == 2:
            # Rift has acknowledged the second registry but this player
            # has yet to receive their inline 763 copy.
            self.both_configured.set()
            assert self.resume_join.wait(7), "second Join was never released"


def registry_isolation(binary):
    server = SharedRegistry()
    with network(binary, server) as port:
        with Client(port, 2, OLD) as first:
            first.read_timeout = 7
            join(first, OLD, "First")
            first.send(8, client_settings(OLD))
            play(first, OLD, server, 9, initial=True)
            with Client(port, 2, OLD) as second:
                second.read_timeout = 7
                join(second, OLD, "Second")
                second.send(8, client_settings(OLD))
                try:
                    assert server.both_configured.wait(7), "second configuration stalled"
                    first.send(PROTOCOLS[OLD]["server_payload"], RESET)
                    play(first, OLD, server, 10)
                finally:
                    server.resume_join.set()
                # Exact bytes include all six vanilla registries. The first
                # player's replacement must remain local to that connection.
                play(second, OLD, server, 9, initial=True)
                first.send(CREATIVE_ID[OLD], CREATIVE + item(OLD))
                expect(first, PROTOCOLS[OLD]["payload"], RECEIPT + bytes([10]))
    assert server.logins == ["First", "Second"]


class LateTags(Server):
    def serve(self, peer):
        for entity in (9, 10):
            peer.send(0x28, world(OLD, entity)[0])
            if entity == 9:
                expect(peer, 8, client_settings(OLD))
                expect(peer, 0x0D, BRAND)
                expect(peer, 0x0D, CLIENT_PLUGIN)
            # The client sends this only after receiving Join in play.
            # This forces the late path without relying on a sleep.
            expect(peer, 0x0D, READY)
            peer.send(0x17, LEGACY_BRAND)
            peer.send(0x6B, FEATURES)
            peer.send(0x6E, tags(OLD))
            expect(peer, 0x0D, RESET)
        # A refusal after the second Join has finished belongs in play.
        peer.send_batch([(0x17, RECEIPT), (0x1A, KICK)])
        peer.receive()


def late_tags(binary):
    server = LateTags(OLD, "late", 9, omit_tags=True)
    with network(binary, server) as port:
        for protocol in (NEW, ARMORED):
            with Client(port, 2, protocol) as client:
                client.read_timeout = 7
                join(client, protocol, f"Late{protocol}")
                ids = PROTOCOLS[protocol]
                for entity in (9, 10):
                    configuration(client, protocol, server, entity, initial=entity == 9)
                    expect(client, ids["join"], world(protocol, entity)[0])
                    if protocol == ARMORED:
                        expect(client, 0x20, b"\x0D" + bytes(4))
                    client.send(ids["server_payload"], READY)
                    expect(client, ids["payload"], SERVER_BRAND)
                    expect(client, 0x70 if protocol == NEW else 0x74, tags(protocol))
                    client.send(ids["server_payload"], RESET)
                expect(client, ids["payload"], RECEIPT)
                expect(client, ids["disconnect"], kick(protocol))


def missing_tags(binary):
    # A minimal legacy server sends only a partial play packet and then
    # waits for the client that is still in configuration.
    server = Server(OLD, "minimal", 31, omit_tags=True)
    with network(binary, server) as port:
        with Client(port, 2, NEW) as client:
            client.read_timeout = 7
            join(client, NEW, "Traveler")
            play(client, NEW, server, 31, initial=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=Path("./rift"))
    binary = parser.parse_args().binary.resolve()
    for protocol, backend in ((OLD, NEW), (NEW, OLD), (OLD, ARMORED), (ARMORED, OLD)):
        exercise(binary, protocol, backend)
        print(f"PASS: {protocol} client to {backend}, configuration, re-entry and mixed transfers")
    for protocol, backend in ((WILD, NEW), (NEW, WILD)):
        via_wild(binary, protocol, backend)
        print(f"PASS: {protocol} client to {backend}, two-stage registry and plugin conversion")
    pre_join_controls(binary)
    print("PASS: keep-alive and ping ownership before and after the first Join")
    for protocol, backend in ((OLD, NEW), (NEW, OLD), (OLD, ARMORED), (ARMORED, OLD), (NEW, 761)):
        early_disconnect(binary, protocol, backend)
        print(f"PASS: {protocol} client to {backend}, disconnect before first Join")
    registry_isolation(binary)
    print("PASS: shared registry preserved during another client's reconfiguration")
    missing_tags(binary)
    print("PASS: missing 763 feature flags and tags use 764 configuration defaults")
    late_tags(binary)
    print("PASS: late 763 brand and custom tags after login and re-entry on 764 and 765")
