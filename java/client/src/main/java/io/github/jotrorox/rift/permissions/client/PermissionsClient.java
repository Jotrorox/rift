package io.github.jotrorox.rift.permissions.client;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.messaging.MessagingException;
import io.github.jotrorox.rift.permissions.Actor;
import io.github.jotrorox.rift.permissions.Applied;
import io.github.jotrorox.rift.permissions.Change;
import io.github.jotrorox.rift.permissions.ErrorCode;
import io.github.jotrorox.rift.permissions.EventBus;
import io.github.jotrorox.rift.permissions.Preview;
import io.github.jotrorox.rift.permissions.PermissionException;
import io.github.jotrorox.rift.permissions.PermissionTimeoutException;
import io.github.jotrorox.rift.permissions.SubjectUpdatedEvent;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.util.concurrent.TimeoutException;
import io.github.jotrorox.rift.messaging.ConnectionListener;
import io.github.jotrorox.rift.messaging.MessagingClient;
import io.github.jotrorox.rift.permissions.CommandReply;
import io.github.jotrorox.rift.permissions.CompiledGroup;
import io.github.jotrorox.rift.permissions.CompiledSubject;
import io.github.jotrorox.rift.permissions.ContextCalculator;
import io.github.jotrorox.rift.permissions.ContextSet;
import io.github.jotrorox.rift.permissions.Contexts;
import io.github.jotrorox.rift.permissions.GroupInfo;
import io.github.jotrorox.rift.permissions.GroupsUpdatedEvent;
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
import java.util.HashSet;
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

    private record Version(long connection, long started, long revision, long expires, long resync) {}
    private record Snapshot(Version version, CompiledSubject subject) {}
    private record Local(CompiledSubject subject, long until) {}

    private static final class Player {
        final UUID id;
        volatile long forgetAfter;
        volatile Snapshot snapshot;
        volatile Local local;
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
    private final OfflineStore offline;
    private final PermissionEvents events;
    private final List<CompletableFuture<io.github.jotrorox.rift.messaging.Subscription>> subscriptions;
    private volatile List<Protocol.RegisteredPermission> registrations;
    private CompletableFuture<Integer> pendingRegistration = CompletableFuture.completedFuture(0);
    private volatile long registrationSession = -1;
    private Version announced;
    private final Duration timeout;
    private final Logger log;
    private final Platform platform;
    private final ScheduledExecutorService worker = Executors.newSingleThreadScheduledExecutor(
            Thread.ofVirtual().name("rift-permissions").factory());
    private final Map<UUID, Player> players = new ConcurrentHashMap<>();
    private final PreLoginSnapshots preLogin = new PreLoginSnapshots();
    private final List<Consumer<UUID>> listeners = new CopyOnWriteArrayList<>();
    private final List<ContextCalculator<?>> calculators = new CopyOnWriteArrayList<>();
    private final AtomicBoolean pending = new AtomicBoolean();
    private final AtomicLong connection = new AtomicLong();
    private volatile boolean closed;
    private volatile Version version;
    private volatile long freshUntil;
    private volatile List<GroupInfo> groups = List.of();
    private boolean retryGroups;
    private boolean groupWarning;
    private final ConnectionListener connections = new ConnectionListener() {
        private final Set<String> failures = new HashSet<>();

        // The client retries for as long as it runs. Report each cause once.
        @Override public void connectFailed(Throwable cause) {
            if (!closed && failures.add(cause.toString())) log.warning("Cannot connect to Rift, retrying. " + cause);
        }
        @Override public void disconnected(Throwable cause) {
            connection.incrementAndGet();
            preLogin.clear();
            requestRefresh();
        }
        @Override public void connected() {
            if (!failures.isEmpty()) log.info("Connected to Rift.");
            failures.clear();
            requestRefresh();
        }
    };

    private PermissionsClient(Builder b) {
        bus = Objects.requireNonNull(b.bus, "messaging");
        server = Objects.requireNonNull(b.server, "server");
        group = b.group;
        timeout = b.timeout;
        listGroups = b.listGroups;
        log = b.log;
        registrations = b.registrations;
        try {
            offline = OfflineStore.load(b.policy, log);
        } catch (IOException error) {
            throw new UncheckedIOException("Invalid permission offline policy", error);
        }
        events = new PermissionEvents(log);
        scope(ContextSet.empty()); // validate backend context before registering listeners
        platform = b.platform == null ? null : b.platform.apply(this);
        // Subscriptions reduce latency. The revision watch still detects missed publications and
        // keeps read-only principals working with only revision and subject.get grants.
        subscriptions = List.of(
                bus.subscribe(Protocol.UPDATE, null, message -> {
                    requestRefresh();
                    try {
                        events.emit(Codec.readChangeEvent(Json.parse(message.text())));
                    } catch (IllegalArgumentException error) {
                        log.log(Level.WARNING, "Invalid permission change event", error);
                    }
                }),
                bus.subscribe(Protocol.UPDATE_ALL, null, message -> {
                    long session = connection.get();
                    Protocol.parseUpdateSubject(message.subject()).ifPresent(id -> {
                        if (!closed && !players.containsKey(id)) {
                            preLogin.offer(id, message, session, System.nanoTime());
                        }
                    });
                    requestRefresh();
                }));
        bus.addListener(connections);
        worker.scheduleWithFixedDelay(this::synchronize, 0, 1, TimeUnit.SECONDS);
    }

    public static Builder builder() { return new Builder(); }
    public String server() { return server; }
    public Optional<String> group() { return Optional.ofNullable(group); }

    /** Whether emergency rules currently answer for this player. */
    public boolean isFallback(UUID uuid) {
        return !isAvailable() && offline.hasFallback() && compiled(uuid).isPresent();
    }
    public Platform platform() { return platform; }
    @Override public Contexts contexts() { return this; }
    @Override public long revision() { Version v = version; return v == null ? offline.revision() : v.revision; }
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

    @Override public EventBus events() { return events; }

    @Override public CompletableFuture<Applied> apply(Change change) { return apply(null, change, null); }

    @Override
    public CompletableFuture<Applied> apply(Actor.Player actor, Change change, String reason) {
        return edit(actor, change, reason, false).thenApply(Codec::readApplied).thenApply(applied -> {
            if (applied.ops() > 0) requestRefresh();
            return applied;
        });
    }

    @Override
    public CompletableFuture<Preview> preview(Actor.Player actor, Change change) {
        return edit(actor, change, null, true).thenApply(Codec::readPreview);
    }

    private CompletableFuture<Json> edit(Actor.Player actor, Change change, String reason, boolean dryRun) {
        var request = new Protocol.ApplyRequest(change, actor == null ? null : actor.uuid(), reason);
        var fields = new LinkedHashMap<>(Json.object(Codec.toJson(request)).members());
        if (dryRun) fields.put("dry_run", new Json.Bool(true));
        return request(Protocol.APPLY, fields);
    }

    /** Replace the registry for this backend, including removing stale plugin declarations. */
    public synchronized CompletableFuture<Integer> registerPermissions(List<Protocol.RegisteredPermission> permissions) {
        var copy = List.copyOf(permissions);
        if (copy.size() > 4096 || copy.stream().map(Protocol.RegisteredPermission::node).distinct().count() != copy.size()) {
            return CompletableFuture.failedFuture(new IllegalArgumentException("Expected up to 4096 distinct nodes"));
        }
        // A full registry can exceed a single frame. Serialize replacements so that
        // another call cannot interleave with the append requests of this one.
        long session = connection.get();
        var result = pendingRegistration.handle((count, error) -> 0);
        for (int i = 0; i < Math.max(1, copy.size()); i += 256) {
            var batch = copy.subList(i, Math.min(i + 256, copy.size()));
            boolean append = i != 0;
            result = result.thenCompose(total -> {
                var fields = new LinkedHashMap<>(Json.object(Codec.toRegisterJson(batch)).members());
                if (append) fields.put("append", new Json.Bool(true));
                return request(Protocol.REGISTER, fields)
                        .thenApply(reply -> total + Math.toIntExact(Json.number(Json.object(reply).get("registered"))));
            });
        }
        pendingRegistration = result.thenApply(total -> {
            registrations = copy;
            registrationSession = session;
            return total;
        });
        return pendingRegistration.copy();
    }

    private synchronized void restoreRegistrations(long session) {
        // A caller can submit a replacement while the handshake is finishing.
        // Wait for that write before choosing what to restore on this connection.
        if (registrations == null || registrationSession == session || !pendingRegistration.isDone()) return;
        registrationSession = session;
        registerPermissions(registrations).exceptionally(error -> {
            if (!closed && connection.get() == session) {
                log.warning("Could not register plugin permissions. " + error);
            }
            return null;
        });
    }

    /** Fetch the typed group directory, optionally with permission nodes for selected groups. */
    public CompletableFuture<Protocol.GroupsReply> fetchGroups(Protocol.GroupsGetRequest query) {
        return request(Protocol.GROUPS_GET, Json.object(Codec.toJson(query)).members()).thenApply(Codec::readGroupsReply);
    }

    public CompletableFuture<Protocol.HelloReply> hello() {
        var hello = new Protocol.HelloRequest(server, revision(), "rift-java/" + Protocol.VERSION);
        return request(Protocol.HELLO, Json.object(Codec.toJson(hello)).members()).thenApply(Codec::readHelloReply);
    }

    /** Ask all replicas to reload. Requires the control grant. */
    public CompletableFuture<Protocol.ResyncRequest> resync() {
        return request("rift.perms.sync", Map.of()).thenApply(Codec::readResyncRequest);
    }

    private CompletableFuture<Json> request(String subject, Map<String, Json> fields) {
        if (closed) {
            return CompletableFuture.failedFuture(new IllegalStateException("Rift permission client closed"));
        }
        byte[] body = new Json.Obj(fields).toString().getBytes(StandardCharsets.UTF_8);
        return bus.request(subject, body, timeout).orTimeout(timeout.toMillis(), TimeUnit.MILLISECONDS)
                .handle((reply, failure) -> {
                    if (failure == null) return Codec.response(reply.text());
                    Throwable cause = failure instanceof CompletionException ? failure.getCause() : failure;
                    if (cause instanceof TimeoutException) throw new PermissionTimeoutException(subject + " timed out");
                    ErrorCode code = cause instanceof MessagingException e && e.code() == MessagingException.PERMISSION
                            ? ErrorCode.FORBIDDEN : ErrorCode.UNAVAILABLE;
                    throw new PermissionException(code, subject + " failed", cause);
                });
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
        return command(Codec.toJson(new Protocol.CommandRequest(actor, line)));
    }

    @Override
    public CompletableFuture<CommandReply> command(UUID actor, List<String> args) {
        return command(Codec.toJson(new Protocol.CommandArgsRequest(actor, args)));
    }

    private CompletableFuture<CommandReply> command(Json command) {
        return request(Protocol.COMMAND, Json.object(command).members()).thenApply(Codec::readCommandReply).thenApply(reply -> {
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
        preLogin.prune(now);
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
                    Json.number(watch.get("revision")), Json.number(watch.get("expires")),
                    watch.get("resync") == null ? 0 : Json.number(watch.get("resync")));
            boolean refreshGroups = listGroups && (retryGroups || !next.equals(version));
            Protocol.GroupsReply directory = null;
            if (refreshGroups) {
                retryGroups = false;
                try {
                    directory = fetchGroups(new Protocol.GroupsGetRequest(null, false)).join();
                } catch (CompletionException failure) {
                    retryGroups = failure.getCause() instanceof PermissionException e && e.code() == ErrorCode.UNAVAILABLE;
                    if (!groupWarning) {
                        log.warning("Rift group directory unavailable. Check the rift.perms.groups.get grant.");
                        groupWarning = true;
                    }
                }
            }
            if (closed || session != connection.get()) {
                return;
            }
            boolean reconnect = version == null;
            offline.advance(next.revision, announced != null && !next.equals(announced));
            offline.prune(players.keySet(), now);
            version = next;
            freshUntil = System.nanoTime() + timeout.toNanos() + TimeUnit.SECONDS.toNanos(2);
            if (refreshGroups) {
                if (directory != null && directory.revision() == next.revision) {
                    groupWarning = false;
                    groups = directory.groups();
                    events.emit(new GroupsUpdatedEvent(next.revision));
                } else {
                    groups = List.of();
                    if (directory != null) {
                        retryGroups = true;
                        requestRefresh();
                    }
                }
            }
            List<Player> work = new ArrayList<>();
            for (Player p : players.values()) {
                Snapshot snap = p.snapshot;
                if (reconnect || !next.equals(p.refused) && (snap == null || !next.equals(snap.version))) {
                    CompiledSubject pushed = preLogin.take(p.id, session, watch, System.nanoTime());
                    if (pushed == null) work.add(p);
                    else install(p, next, pushed);
                }
            }
            for (int i = 0; i < work.size() && !closed; i += BATCH) {
                fetch(work.subList(i, Math.min(i + BATCH, work.size())), next);
            }
            if (!next.equals(announced) && isAvailable()) {
                announced = next;
                hello().exceptionally(error -> {
                    log.fine(() -> "Permission backend announcement unavailable. " + error);
                    return null;
                });
            }
            if (isAvailable()) restoreRegistrations(session);
        } catch (RuntimeException failure) {
            if (!closed && version != null) {
                Throwable cause = failure.getCause() == null ? failure : failure.getCause();
                log.warning("Could not synchronize Rift permissions (" + cause + ")");
            }
            unavailable();
        } finally {
            offline.flush(log);
        }
    }

    private void unavailable() {
        preLogin.clear();
        if (version != null) {
            version = null;
            groups = List.of();
            for (Player p : players.values()) {
                p.snapshot = null;
                changed(p.id);
                compiled(p.id).ifPresent(local -> events.emit(new SubjectUpdatedEvent(p.id, local.revision())));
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
                    offline.forget(p.id);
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
        for (int i = 0; i < batch.size(); i++) {
            install(batch.get(i), next, subjects.get(i));
        }
    }

    private void install(Player p, Version next, CompiledSubject subject) {
        if (closed || next.connection != connection.get() || !bus.isConnected() || players.get(p.id) != p) return;
        offline.remember(subject);
        var waiting = p.replace(new Snapshot(next, subject), null);
        if (waiting != null) waiting.complete(subject);
        changed(p.id);
        events.emit(new SubjectUpdatedEvent(p.id, subject.revision()));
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
                if (!isAvailable()) requestRefresh();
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
        preLogin.forget(id);
        Player p = players.remove(id);
        if (p != null) {
            p.forget();
        }
    }

    @Override
    public Optional<CompiledSubject> compiled(UUID uuid) {
        Player p = players.get(uuid);
        if (closed || p == null) return Optional.empty();
        if (!isAvailable()) {
            if (p.refused != null) return Optional.empty();
            long time = now();
            if (!offline.hasFallback()) return Optional.ofNullable(offline.get(uuid, time));
            Local cached = p.local;
            if (cached == null || cached.until <= time) {
                cached = new Local(offline.fallback(uuid, time), offline.nextExpiry(time));
                p.local = cached;
            }
            return Optional.of(cached.subject);
        }
        Snapshot snap = p.snapshot;
        return snap != null && snap.version.equals(version) ? Optional.of(snap.subject) : Optional.empty();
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
        subscriptions.forEach(future -> {
            if (!future.cancel(false)) future.thenAccept(io.github.jotrorox.rift.messaging.Subscription::close);
        });
        events.close();
        preLogin.clear();
        offline.flush(log);
        players.keySet().forEach(this::playerLeft);
        listeners.clear();
        calculators.clear();
    }

    public static final class Builder {
        private MessagingClient bus;
        private String server;
        private String group;
        private boolean listGroups;
        private OfflinePolicy policy = OfflinePolicy.deny();
        private List<Protocol.RegisteredPermission> registrations;
        private Duration timeout = Duration.ofSeconds(5);
        private Logger log = Logger.getLogger(PermissionsClient.class.getName());
        private Function<PermissionsClient, Platform> platform;

        private Builder() {}

        public Builder messaging(MessagingClient bus) { this.bus = bus; return this; }
        public Builder server(String server) { this.server = server; return this; }
        public Builder group(String group) { this.group = group == null || group.isBlank() ? null : group; return this; }
        /** Read the identity assigned to this server by the managed instance supervisor. */
        public Builder fromEnvironment() { return fromEnvironment(System::getenv); }
        public Builder fromEnvironment(Function<String, String> variables) {
            String name = variables.apply("RIFT_SERVER_NAME");
            if (name == null || name.isBlank()) throw new IllegalStateException("RIFT_SERVER_NAME is missing");
            return server(name).group(variables.apply("RIFT_SERVER_GROUP"));
        }
        public Builder groupDirectory(boolean enabled) { listGroups = enabled; return this; }
        public Builder offlinePolicy(OfflinePolicy policy) { this.policy = Objects.requireNonNull(policy); return this; }
        /** Replay these declarations on each fresh connection. */
        public Builder permissions(List<Protocol.RegisteredPermission> permissions) {
            registrations = List.copyOf(permissions);
            return this;
        }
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
