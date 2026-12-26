package io.github.jotrorox.rift.permissions;

/** In replicated stores acceptance can precede commitment. Revision is the last committed revision. */
public record CommandReply(boolean accepted, long revision, String text) {}
