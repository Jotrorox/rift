package io.github.jotrorox.rift.permissions;

import io.github.jotrorox.rift.permissions.CompiledSubject.Decoration;
import io.github.jotrorox.rift.permissions.CompiledSubject.Entry;
import io.github.jotrorox.rift.permissions.CompiledSubject.MetaEntry;
import java.util.List;
import java.util.Objects;

/** A group's own rules (rank 0) followed by its inherited rules. */
public record CompiledGroup(long revision, String primaryGroup, List<Entry> entries,
        List<Decoration> prefix, List<Decoration> suffix, List<MetaEntry> meta) implements RuleSet {
    public CompiledGroup {
        Objects.requireNonNull(primaryGroup);
        entries = List.copyOf(entries);
        prefix = List.copyOf(prefix);
        suffix = List.copyOf(suffix);
        meta = List.copyOf(meta);
    }
}
