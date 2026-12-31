package io.github.jotrorox.rift.permissions.client;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.messaging.Message;
import io.github.jotrorox.rift.permissions.CompiledSubject;
import java.util.LinkedHashMap;
import java.util.UUID;
import java.util.concurrent.TimeUnit;

/**
 * The proxy broadcasts snapshots for other backends too. Keep at most a minute of bounded wire
 * data, decode only requested players and never expose an unsolicited grant to a game thread.
 */
final class PreLoginSnapshots {
    private static final long LIFETIME = TimeUnit.MINUTES.toNanos(1);
    private static final int MAX_BYTES = 8 * 1024 * 1024;
    private static final int MAX_PLAYERS = 1024;
    private record Push(Message message, long connection, long received) {}
    private final LinkedHashMap<UUID, Push> pending = new LinkedHashMap<>();
    private int bytes;

    synchronized void offer(UUID id, Message message, long connection, long now) {
        forget(id);
        pending.put(id, new Push(message, connection, now));
        bytes += message.payload().length;
        prune(now);
    }

    synchronized void prune(long now) {
        while (!pending.isEmpty() && (pending.size() > MAX_PLAYERS || bytes > MAX_BYTES
                || now - pending.firstEntry().getValue().received >= LIFETIME)) {
            forget(pending.firstEntry().getKey());
        }
    }

    synchronized void forget(UUID id) {
        Push previous = pending.remove(id);
        if (previous != null) bytes -= previous.message.payload().length;
    }

    synchronized void clear() {
        pending.clear();
        bytes = 0;
    }

    CompiledSubject take(UUID id, long connection, Json.Obj watch, long now) {
        Push push;
        synchronized (this) {
            push = pending.get(id);
            forget(id);
        }
        if (push == null || push.connection != connection || now - push.received >= LIFETIME) return null;
        try {
            Json.Obj payload = Json.object(Json.parse(push.message.text()));
            if (!watch.equals(payload.get("watch"))) return null;
            CompiledSubject subject = Codec.readCompiledSubject(payload);
            if (subject.uuid().equals(id) && subject.revision() == Json.number(watch.get("revision"))) {
                return subject;
            }
        } catch (IllegalArgumentException ignored) {
            // A malformed publication is a cache miss. Fetch from the current broker instead.
        }
        return null;
    }
}
