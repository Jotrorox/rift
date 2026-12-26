package io.github.jotrorox.rift.permissions.client;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.messaging.ConnectionListener;
import io.github.jotrorox.rift.messaging.MessagingClient;
import io.github.jotrorox.rift.permissions.CommandReply;
import io.github.jotrorox.rift.permissions.CompiledGroup;
import io.github.jotrorox.rift.permissions.CompiledSubject;
import io.github.jotrorox.rift.permissions.ContextCalculator;
import io.github.jotrorox.rift.permissions.ContextSet;
import io.github.jotrorox.rift.permissions.Contexts;
import io.github.jotrorox.rift.permissions.GroupInfo;
import io.github.jotrorox.rift.permissions.MetaView;
import io.github.jotrorox.rift.permissions.Resolver;
import io.github.jotrorox.rift.permissions.RiftPermissions;
import io.github.jotrorox.rift.permissions.Subscription;
import io.github.jotrorox.rift.permissions.Trace;
import io.github.jotrorox.rift.permissions.Tristate;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CompletionException;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.Executors;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicLong;
import java.util.function.Consumer;
import java.util.function.Function;
import java.util.logging.Level;
import java.util.logging.Logger;

/**
 * A single worker batches reads of the proxy's committed revision. Game threads only inspect
 * immutable snapshots and never wait for network I/O. The caller owns and closes the bus.
 */
public final class PermissionsClient implements RiftPermissions, AutoCloseable, Contexts {
    private static final String SUBJECT = "rift.perms.subject.get";
    private static final int BATCH = 16;
    private static final long TEMPORARY = TimeUnit.MINUTES.toNanos(1);

    private record Version(long connection, long started, long revision, long expires) {}
    private record Snapshot(Version version, CompiledSubject subject) {}

    private static final class Player {
        final UUID id;
        volatile long forgetAfter;
        volatile Snapshot snapshot;
        volatile Version refused;
        CompletableFuture<CompiledSubject> waiting;

        Player(UUID id, boolean online) {
            this.id = id;
            this.forgetAfter = online ? 0 : System.nanoTime() + TEMPORARY;
        }

        // A waiter belongs only to the next load. Retaining a completed future would
        // hand a caller an old snapshot during a revision change or reconnect.
        synchronized CompletableFuture<CompiledSubject> replace(Snapshot next, Version rejected) {
            snapshot = next;
            refused = rejected;
            var result = waiting;
            waiting = null;
            return result;
        }

        void forget() {
            var pending = replace(null, null);
            if (pending != null) {
                pending.cancel(false);
            }
        }
    }

    private final MessagingClient bus;
    private final String server;
    private final String group;
    private final boolean listGroups;
    private final boolean keepOffline;
    private final Duration timeout;
    private final Logger log;
    private final Platform platform;
    private final ScheduledExecutorService worker = Executors.newSingleThreadScheduledExecutor(
            Thread.ofVirtual().name("rift-permissions").factory());
    private final Map<UUID, Player> players = new ConcurrentHashMap<>();
    private final List<Consumer<UUID>> listeners = new CopyOnWriteArrayList<>();
    private final List<ContextCalculator<?>> calculators = new CopyOnWriteArrayList<>();
    private final AtomicBoolean pending = new AtomicBoolean();
    private final AtomicLong connection = new AtomicLong();
    private volatile boolean closed;
    private volatile Version version;
    private volatile long freshUntil;
    private volatile List<GroupInfo> groups = List.of();
    private final ConnectionListener connections = new ConnectionListener() {
        @Override public void disconnected(Throwable cause) { connection.incrementAndGet(); requestRefresh(); }
        @Override public void connected() { requestRefresh(); }
    };

    private PermissionsClient(Builder b) {
        bus = Objects.requireNonNull(b.bus, "messaging");
        server = Objects.requireNonNull(b.server, "server");
        group = b.group;
        timeout = b.timeout;
        listGroups = b.listGroups;
        keepOffline = b.keepOffline;
        log = b.log;
        scope(ContextSet.empty()); // validate backend context before registering listeners
        platform = b.platform == null ? null : b.platform.apply(this);
        bus.addListener(connections);
        worker.scheduleWithFixedDelay(this::synchronize, 0, 1, TimeUnit.SECONDS);
    }

    public static Builder builder() { return new Builder(); }
    public Optional<String> group() { return Optional.ofNullable(group); }
    public Platform platform() { return platform; }
    @Override public Contexts contexts() { return this; }
    @Override public long revision() { Version v = version; return v == null ? 0 : v.revision; }
    @Override public List<GroupInfo> groups() { return groups; }
    @Override public boolean isAvailable() {
        Version v = version;
        return !closed && bus.isConnected() && v != null && v.connection == connection.get()
                && freshUntil - System.nanoTime() > 0;
    }

    @Override
    public Subscription onUpdate(Consumer<UUID> listener) {
        listeners.add(Objects.requireNonNull(listener));
        return () -> listeners.remove(listener);
    }

    private void changed(UUID id) {
        for (Consumer<UUID> listener : listeners) {
            try {
                listener.accept(id);
            } catch (RuntimeException error) {
                log.log(Level.WARNING, "Rift permission listener failed", error);
            }
        }
    }

    private CompletableFuture<Json> request(String subject, Map<String, Json> fields) {
        if (closed) {
            return CompletableFuture.failedFuture(new IllegalStateException("Rift permission client closed"));
        }
        byte[] body = new Json.Obj(fields).toString().getBytes(StandardCharsets.UTF_8);
        return bus.request(subject, body, timeout).orTimeout(timeout.toMillis(), TimeUnit.MILLISECONDS)
                .thenApply(reply -> Codec.response(reply.text()));
    }

    /**
     * Replace the proxy's custom contexts for this backend's player. Only the supplied keys
     * leave the backend. Recompute the values before every renewal. The lease lasts 12 seconds.
     * An empty selection clears it immediately.
     */
    public CompletableFuture<Boolean> reportContexts(UUID id, ContextSet active, Set<String> keys) {
        Map<String, Json> values = new LinkedHashMap<>();
        for (String key : keys) {
            String name = ContextSet.customKey(key);
            List<String> selected = active.values(name);
            if (!selected.isEmpty()) {
                values.put(name, new Json.Arr(selected.stream().<Json>map(Json.Str::new).toList()));
            }
        }
        return request("rift.perms.context", Map.of(
                "uuid", new Json.Str(id.toString()), "contexts", new Json.Obj(values))).thenApply(Json::bool);
    }

    @Override
    public CompletableFuture<Optional<CompiledGroup>> fetchGroup(String name) {
        return request("rift.perms.group.get", Map.of("name", new Json.Str(Objects.requireNonNull(name))))
                .thenApply(item -> item instanceof Json.Null ? Optional.empty()
                        : Optional.of(Codec.compiledRules(Json.object(item))));
    }

    @Override
    public CompletableFuture<CommandReply> command(UUID actor, String line) {
        Map<String, Json> fields = new LinkedHashMap<>();
        if (actor != null) {
            fields.put("actor", new Json.Str(actor.toString()));
        }
        fields.put("line", new Json.Str(Objects.requireNonNull(line)));
        return request("rift.perms.command", fields).thenApply(Codec::command).thenApply(reply -> {
            if (reply.accepted()) {
                requestRefresh();
            }
            return reply;
        });
    }

    private void requestRefresh() {
        if (!closed && pending.compareAndSet(false, true)) {
            try {
                worker.schedule(() -> {
                    pending.set(false);
                    synchronize();
                }, 2, TimeUnit.MILLISECONDS);
            } catch (RejectedExecutionException ignored) {
                // A concurrent close stopped this worker.
            }
        }
    }

    private void synchronize() {
        if (closed) {
            return;
        }
        long now = System.nanoTime();
        for (Player p : players.values()) {
            if (p.forgetAfter != 0 && p.forgetAfter - now <= 0) {
                Player retained = players.computeIfPresent(p.id,
                        (id, current) -> current.forgetAfter != 0 && current.forgetAfter - now <= 0 ? null : current);
                if (retained == null) {
                    p.forget();
                }
            }
        }
        try {
            long session = connection.get();
            if (!bus.isConnected()) {
                unavailable();
                return;
            }
            Json.Obj watch = Json.object(request("rift.perms.revision", Map.of("watch", new Json.Bool(true))).join());
            Version next = new Version(session, Json.number(watch.get("started")),
                    Json.number(watch.get("revision")), Json.number(watch.get("expires")));
            if (!next.equals(version) && listGroups) {
                try {
                    groups = Codec.list(request("rift.perms.groups.get", Map.of()).join(), Codec::group);
                } catch (CompletionException failure) {
                    groups = List.of();
                    log.warning("Rift group weights unavailable. Check the rift.perms.groups.get grant.");
                }
            }
            if (closed || session != connection.get()) {
                return;
            }
            boolean reconnect = version == null;
            version = next;
            freshUntil = System.nanoTime() + timeout.toNanos() + TimeUnit.SECONDS.toNanos(2);
            List<Player> work = new ArrayList<>();
            for (Player p : players.values()) {
                Snapshot snap = p.snapshot;
                if (reconnect || !next.equals(p.refused) && (snap == null || !next.equals(snap.version))) {
                    work.add(p);
                }
            }
            for (int i = 0; i < work.size() && !closed; i += BATCH) {
                fetch(work.subList(i, Math.min(i + BATCH, work.size())), next);
            }
        } catch (RuntimeException failure) {
            if (!closed && version != null) {
                Throwable cause = failure.getCause() == null ? failure : failure.getCause();
                log.warning("Could not synchronize Rift permissions (" + cause + ")");
            }
            unavailable();
        }
    }

    private void unavailable() {
        if (version != null) {
            version = null;
            groups = List.of();
            for (Player p : players.values()) {
                if (!keepOffline) {
                    p.snapshot = null;
                }
                changed(p.id);
            }
        }
    }

    private void fetch(List<Player> batch, Version next) {
        List<Json> ids = batch.stream().<Json>map(p -> new Json.Str(p.id.toString())).toList();
        List<CompiledSubject> subjects;
        try {
            Json payload = request(SUBJECT, Map.of("uuids", new Json.Arr(ids))).join();
            subjects = Codec.list(payload, Codec::readCompiledSubject);
        } catch (CompletionException failure) {
            // The broker may have a small payload budget. Do not retry transport failures.
            if (!(failure.getCause() instanceof Codec.Refused)) {
                throw failure;
            }
            if (batch.size() > 1) {
                int middle = batch.size() / 2;
                fetch(batch.subList(0, middle), next);
                fetch(batch.subList(middle, batch.size()), next);
            } else {
                // One subject can exceed max_payload_bytes. Fail only that player.
                Player p = batch.getFirst();
                if (players.get(p.id) == p) {
                    var waiting = p.replace(null, next);
                    if (waiting != null) {
                        waiting.completeExceptionally(failure.getCause());
                    }
                    log.warning("Rift refused the permission snapshot for " + p.id + ". Check max_payload_bytes.");
                    changed(p.id);
                }
            }
            return;
        }
        if (subjects.size() != batch.size()) {
            throw new IllegalArgumentException("Incomplete permission batch");
        }
        for (int i = 0; i < batch.size(); i++) {
            CompiledSubject subject = subjects.get(i);
            if (!subject.uuid().equals(batch.get(i).id)) {
                throw new IllegalArgumentException("Unexpected permission subject");
            }
            if (subject.revision() != next.revision) {
                requestRefresh(); // a write committed between the watch and this batch
                return;
            }
        }
        if (closed || next.connection != connection.get()) {
            return;
        }
        for (int i = 0; i < batch.size(); i++) {
            Player p = batch.get(i);
            if (players.get(p.id) == p) {
                CompiledSubject subject = subjects.get(i);
                var waiting = p.replace(new Snapshot(next, subject), null);
                if (waiting != null) {
                    waiting.complete(subject);
                }
                changed(p.id);
            }
        }
    }

    @Override public CompletableFuture<CompiledSubject> load(UUID uuid) { return track(uuid, false); }
    @Override public CompletableFuture<CompiledSubject> playerJoined(UUID uuid) { return track(uuid, true); }

    private CompletableFuture<CompiledSubject> track(UUID uuid, boolean online) {
        if (closed) {
            return CompletableFuture.failedFuture(new IllegalStateException("Rift permission client closed"));
        }
        Player p = players.compute(uuid, (id, current) -> {
            if (current == null) {
                return new Player(id, online);
            }
            if (online || current.forgetAfter != 0) {
                current.forgetAfter = online ? 0 : System.nanoTime() + TEMPORARY;
            }
            return current;
        });
        CompletableFuture<CompiledSubject> result;
        synchronized (p) {
            if (closed || players.get(uuid) != p) {
                players.remove(uuid, p);
                return CompletableFuture.failedFuture(new IllegalStateException("Rift stopped tracking this player"));
            }
            Optional<CompiledSubject> known = compiled(uuid);
            if (known.isPresent()) {
                return CompletableFuture.completedFuture(known.get());
            }
            if (p.waiting == null) {
                p.waiting = new CompletableFuture<>();
            }
            p.refused = null;
            result = p.waiting.copy();
        }
        requestRefresh();
        return result.orTimeout(timeout.toMillis(), TimeUnit.MILLISECONDS);
    }

    @Override
    public void playerLeft(UUID id) {
        Player p = players.remove(id);
        if (p != null) {
            p.forget();
        }
    }

    @Override
    public Optional<CompiledSubject> compiled(UUID uuid) {
        Player p = players.get(uuid);
        Snapshot snap = p == null ? null : p.snapshot;
        if (closed || snap == null || (isAvailable() ? !snap.version.equals(version) : !keepOffline)) {
            return Optional.empty();
        }
        return Optional.of(snap.subject);
    }

    private ContextSet scope(ContextSet active) {
        ContextSet.Builder builder = active.toBuilder().set(ContextSet.SERVER, server).remove(ContextSet.GROUP);
        if (group != null) {
            builder.set(ContextSet.GROUP, group);
        }
        return builder.build();
    }

    private static long now() { return Instant.now().getEpochSecond(); }

    @Override
    public Tristate check(UUID id, String node, ContextSet active) {
        return compiled(id).map(subject -> Resolver.check(subject, node, scope(active), now()))
                .orElse(Tristate.FALSE);
    }

    @Override
    public Trace trace(UUID id, String node, ContextSet active) {
        return compiled(id).map(subject -> Resolver.trace(subject, node, scope(active), now()))
                .orElseGet(() -> new Trace(node, Tristate.FALSE, null, List.of()));
    }

    @Override
    public MetaView meta(UUID id, ContextSet active) {
        return compiled(id).map(subject -> Resolver.meta(subject, scope(active), now()))
                .orElseGet(() -> new MetaView(null, null, Map.of(), DEFAULT_GROUP));
    }

    @Override
    public List<String> groupsOf(UUID id, ContextSet active) {
        return compiled(id).map(subject -> Resolver.groups(subject, scope(active), now())).orElse(List.of());
    }

    @Override
    public boolean inGroup(UUID id, String name, ContextSet active) {
        return compiled(id).map(subject -> Resolver.inGroup(subject, name, scope(active), now())).orElse(false);
    }

    @Override public UUID uuid(Object player) { return platform == null ? (UUID) player : platform.uuid(player); }
    @Override public ContextSet of(Object player) {
        return platform == null ? scope(applyCalculators(player, ContextSet.builder()).build()) : platform.contexts(player);
    }

    @Override
    public Subscription register(ContextCalculator<?> calculator) {
        calculators.add(Objects.requireNonNull(calculator));
        return () -> calculators.remove(calculator);
    }

    @SuppressWarnings("unchecked")
    public ContextSet.Builder applyCalculators(Object player, ContextSet.Builder contexts) {
        for (ContextCalculator<?> calculator : calculators) {
            try {
                ContextSet.Builder extra = ContextSet.builder();
                ((ContextCalculator<Object>) calculator).calculate(player, extra);
                for (ContextSet.Pair pair : extra.build()) {
                    if (!ContextSet.RESERVED.contains(pair.key())) {
                        contexts.add(pair.key(), pair.value());
                    }
                }
            } catch (RuntimeException failure) {
                log.log(Level.WARNING, "Rift context calculator failed", failure);
            }
        }
        return contexts;
    }

    @Override
    public void close() {
        closed = true;
        bus.removeListener(connections);
        worker.shutdownNow();
        players.keySet().forEach(this::playerLeft);
        listeners.clear();
        calculators.clear();
    }

    public static final class Builder {
        private MessagingClient bus;
        private String server;
        private String group;
        private boolean listGroups;
        private boolean keepOffline;
        private Duration timeout = Duration.ofSeconds(5);
        private Logger log = Logger.getLogger(PermissionsClient.class.getName());
        private Function<PermissionsClient, Platform> platform;

        private Builder() {}

        public Builder messaging(MessagingClient bus) { this.bus = bus; return this; }
        public Builder server(String server) { this.server = server; return this; }
        public Builder group(String group) { this.group = group; return this; }
        public Builder groupDirectory(boolean enabled) { listGroups = enabled; return this; }
        public Builder lastSnapshot(boolean enabled) { keepOffline = enabled; return this; }
        public Builder platform(Function<PermissionsClient, Platform> factory) { platform = factory; return this; }
        public Builder logger(Logger log) { this.log = Objects.requireNonNull(log); return this; }
        public Builder requestTimeout(Duration timeout) {
            if (timeout.toMillis() < 1 || timeout.toMillis() > 120_000) {
                throw new IllegalArgumentException("Timeout must be between 1 ms and 120 s");
            }
            this.timeout = timeout;
            return this;
        }
        public PermissionsClient build() { return new PermissionsClient(this); }
    }
}
