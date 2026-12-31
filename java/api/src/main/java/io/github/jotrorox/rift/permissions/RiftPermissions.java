package io.github.jotrorox.rift.permissions;

import java.util.List;
import java.util.Optional;
import java.util.UUID;
import java.util.concurrent.CompletableFuture;

/** Local permission checks against the last synchronized compiled subjects. */
public interface RiftPermissions {
    /** The group every user inherits implicitly; it always exists. */
    String DEFAULT_GROUP = "default";

    /**
     * @return the installed service
     * @throws IllegalStateException when no implementation is installed
     */
    static RiftPermissions get() {
        return RiftPermissionsProvider.get();
    }

    /** @return the last store revision this server has seen */
    long revision();

    /**
     * @param uuid the player
     * @param node the permission, lowercased before matching
     * @param contexts the active contexts
     * @return the answer; {@link Tristate#UNDEFINED} when nothing matches or the node is invalid.
     *     An unavailable snapshot returns {@link Tristate#FALSE}
     */
    Tristate check(UUID uuid, String node, ContextSet contexts);

    /**
     * @param player a platform player
     * @param node the permission
     * @return the answer in the player's current contexts
     */
    default Tristate check(Object player, String node) {
        return check(contexts().uuid(player), node, contexts().of(player));
    }

    /**
     * @param uuid the player
     * @param node the permission
     * @param contexts the active contexts
     * @return the answer with the winning entry and the reason every other match lost
     */
    Trace trace(UUID uuid, String node, ContextSet contexts);

    /**
     * @param uuid the player
     * @param contexts the active contexts
     * @return prefix, suffix, meta and primary group; empty values when the player is unknown here
     */
    MetaView meta(UUID uuid, ContextSet contexts);

    /**
     * @param player a platform player
     * @return the meta view in the player's current contexts
     */
    default MetaView meta(Object player) {
        return meta(contexts().uuid(player), contexts().of(player));
    }

    /**
     * @param uuid the player
     * @param contexts the active contexts
     * @return the groups the player is in, directly or inherited, in rank order
     */
    List<String> groupsOf(UUID uuid, ContextSet contexts);

    /**
     * @param uuid the player
     * @param group a group name
     * @param contexts the active contexts
     * @return whether the player is in {@code group}, directly or inherited
     */
    boolean inGroup(UUID uuid, String group, ContextSet contexts);

    /**
     * @param uuid the player
     * @return the snapshot held for the player, if any
     */
    Optional<CompiledSubject> compiled(UUID uuid);

    /**
     * Fetch a player's snapshot from the proxy, for players who are not online here.
     *
     * @param uuid the player
     * @return the snapshot, which every UUID has
     */
    CompletableFuture<CompiledSubject> load(UUID uuid);

    /** Fetch a group's ranked rules, or empty when the group does not exist. */
    CompletableFuture<Optional<CompiledGroup>> fetchGroup(String name);

    /** Group weights are available when the client enables the group directory. */
    List<GroupInfo> groups();

    /**
     * Run on the event thread after a new group table is available through {@link #groups()}.
     * Enable the group directory on the client to receive these callbacks.
     */
    default Subscription onGroups(Runnable listener) {
        java.util.Objects.requireNonNull(listener, "listener");
        return events().subscribe(GroupsUpdatedEvent.class, event -> listener.run());
    }

    /** Request a refresh on every revision and until the player leaves. */
    CompletableFuture<CompiledSubject> playerJoined(UUID uuid);

    /** Forget the player. A following login starts with a new snapshot. */
    void playerLeft(UUID uuid);

    /** The caller should keep callbacks short and schedule Bukkit work on the appropriate thread. */
    Subscription onUpdate(java.util.function.Consumer<UUID> listener);

    /**
     * Submit a permission command without the leading /perms. The actor must be a
     * player on this backend. A null actor requires a control principal.
     */
    CompletableFuture<CommandReply> command(UUID actor, String line);

    /** Forward the server's command arguments and request a rich reply when supported. */
    default CompletableFuture<CommandReply> command(UUID actor, List<String> args) {
        return command(actor, String.join(" ", args));
    }

    /** Whether the last synchronization with the proxy succeeded. */
    boolean isAvailable();

    /**
     * Apply a change as this server.
     *
     * @param change the change
     * @return the result, including whether replication is pending
     */
    CompletableFuture<Applied> apply(Change change);

    /**
     * Apply a change on behalf of a player, who must be online here and hold the matching
     * {@code rift.perms.*} node on the proxy.
     *
     * @param actor the player, or null to act as this server
     * @param change the change
     * @param reason free text for the audit log, or null
     * @return the result, including whether replication is pending
     */
    CompletableFuture<Applied> apply(Actor.Player actor, Change change, String reason);

    /**
     * @param uuid the player
     * @return a handle for writing the player's nodes
     */
    default UserHandle user(UUID uuid) {
        return new UserHandle(this, uuid);
    }

    /**
     * @param name the group
     * @return a handle for writing the group
     */
    default GroupHandle group(String name) {
        return new GroupHandle(this, name);
    }

    /**
     * @param name the track
     * @return a handle for writing and moving along the track
     */
    default TrackHandle track(String name) {
        return new TrackHandle(this, name);
    }

    /** @return change and update events */
    EventBus events();

    /** Validate and preview a change without committing it. */
    CompletableFuture<Preview> preview(Actor.Player actor, Change change);

    Contexts contexts();
}
