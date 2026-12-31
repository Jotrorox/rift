package io.github.jotrorox.rift.permissions.client;

import io.github.jotrorox.rift.permissions.EventBus;
import io.github.jotrorox.rift.permissions.GroupsUpdatedEvent;
import io.github.jotrorox.rift.permissions.PermissionChangeEvent;
import io.github.jotrorox.rift.permissions.SubjectUpdatedEvent;
import io.github.jotrorox.rift.permissions.Subscription;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.Executors;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.function.Consumer;
import java.util.logging.Level;
import java.util.logging.Logger;

/** User callbacks must never stall the revision worker or a QUIC reader. */
final class PermissionEvents implements EventBus, AutoCloseable {
    private final Map<Class<?>, List<Consumer<Object>>> listeners = Map.of(
            PermissionChangeEvent.class, new CopyOnWriteArrayList<>(),
            GroupsUpdatedEvent.class, new CopyOnWriteArrayList<>(),
            SubjectUpdatedEvent.class, new CopyOnWriteArrayList<>());
    private final ExecutorService executor = Executors.newSingleThreadExecutor(
            Thread.ofVirtual().name("rift-permission-events").factory());
    private final Logger log;

    PermissionEvents(Logger log) {
        this.log = log;
    }

    @Override
    public <E> Subscription subscribe(Class<E> type, Consumer<? super E> listener) {
        Objects.requireNonNull(listener, "listener");
        List<Consumer<Object>> subscribers = listeners.get(type);
        if (subscribers == null) throw new IllegalArgumentException("Unknown permission event " + type);
        Consumer<Object> callback = event -> listener.accept(type.cast(event));
        subscribers.add(callback);
        return () -> subscribers.remove(callback);
    }

    void emit(Object event) {
        List<Consumer<Object>> subscribers = List.copyOf(listeners.get(event.getClass()));
        if (subscribers.isEmpty()) return;
        try {
            executor.execute(() -> {
                for (Consumer<Object> listener : subscribers) {
                    try {
                        listener.accept(event);
                    } catch (RuntimeException error) {
                        log.log(Level.WARNING, "Rift permission event listener failed", error);
                    }
                }
            });
        } catch (RejectedExecutionException ignored) {
            // The client closed while an update was being delivered.
        }
    }

    @Override
    public void close() {
        executor.shutdownNow();
        listeners.values().forEach(List::clear);
    }
}
