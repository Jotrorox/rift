package io.github.jotrorox.rift.permissions;

import java.util.List;

/**
 * Proposed effects of a change, evaluated against the current revision. On a
 * large change the proxy may return fewer effects than the total count.
 */
public record Preview(long revision, int count, List<PermissionChangeEvent.Op> ops, boolean opsTruncated) {
    public Preview {
        ops = List.copyOf(ops);
        if (count < ops.size() || (!opsTruncated && count != ops.size())) {
            throw new IllegalArgumentException("Invalid change preview count");
        }
    }
}
