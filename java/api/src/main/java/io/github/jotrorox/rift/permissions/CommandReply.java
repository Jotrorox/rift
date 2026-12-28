package io.github.jotrorox.rift.permissions;

/**
 * In replicated stores acceptance can precede commitment. Revision is the last committed revision.
 * The proxy supplies an Adventure JSON component for argument-list commands. Plain-text replies
 * have a null component.
 */
public record CommandReply(boolean accepted, long revision, String text, String component) {
    public CommandReply(boolean accepted, long revision, String text) {
        this(accepted, revision, text, null);
    }
}
