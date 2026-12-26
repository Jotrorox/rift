package io.github.jotrorox.rift.permissions;

/** A public group descriptor. Permission and inheritance rules stay in individual subjects. */
public record GroupInfo(String name, int weight, String displayName) {}
