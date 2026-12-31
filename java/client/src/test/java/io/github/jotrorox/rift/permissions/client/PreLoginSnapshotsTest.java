package io.github.jotrorox.rift.permissions.client;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.messaging.Message;
import java.nio.charset.StandardCharsets;
import java.util.UUID;
import java.util.concurrent.TimeUnit;
import org.junit.jupiter.api.Test;

class PreLoginSnapshotsTest {
    private static final UUID ID = new UUID(0, 123);
    private static final String WATCH = """
            {"revision":7,"expires":500,"started":12,"resync":3,"peer":"east"}
            """;
    private static final Json.Obj LIVE = Json.object(Json.parse(WATCH));
    private static final Message PUSH = push("""
            {"revision":7,"uuid":"%s","watch":%s,"primary_group":"builder",
             "entries":[],"prefix":[],"suffix":[],"meta":[]}
            """.formatted(ID, WATCH));

    private static Message push(String payload) {
        return new Message("rift.perms.update." + ID, null, payload.getBytes(StandardCharsets.UTF_8));
    }

    @Test
    void consumeOnceAndRequireAnExactPlayerConnectionAndWatch() {
        var cache = new PreLoginSnapshots();
        cache.offer(ID, PUSH, 1, 0);
        cache.offer(ID, PUSH, 1, 1);
        assertEquals("builder", cache.take(ID, 1, LIVE, 2).primaryGroup());
        assertNull(cache.take(ID, 1, LIVE, 3));
        cache.offer(ID, PUSH, 1, 4);
        assertNull(cache.take(ID, 2, LIVE, 5));
        UUID other = new UUID(0, 456);
        cache.offer(other, PUSH, 1, 6);
        assertNull(cache.take(other, 1, LIVE, 7));
        for (String value : new String[] {"7", "500", "12", "3", "east"}) {
            cache.offer(ID, PUSH, 1, 8);
            assertNull(cache.take(ID, 1, Json.object(Json.parse(WATCH.replace(value, "9"))), 9));
        }
        cache.offer(ID, push("{"), 1, 10);
        assertNull(cache.take(ID, 1, LIVE, 11));
        cache.offer(ID, PUSH, 1, 12);
        cache.clear();
        assertNull(cache.take(ID, 1, LIVE, 13));
    }

    @Test
    void evictByTimeCountAndBytes() {
        var cache = new PreLoginSnapshots();
        cache.offer(ID, PUSH, 1, 0);
        assertNull(cache.take(ID, 1, LIVE, TimeUnit.MINUTES.toNanos(1)));
        cache.offer(ID, PUSH, 1, 0);
        for (int i = 0; i < 1024; i++) cache.offer(new UUID(1, i), PUSH, 1, 0);
        assertNull(cache.take(ID, 1, LIVE, 0));
        cache.offer(ID, PUSH, 1, 0);
        cache.offer(new UUID(1, 3), new Message("big", null, new byte[8 * 1024 * 1024]), 1, 0);
        assertNull(cache.take(ID, 1, LIVE, 0));
    }
}
