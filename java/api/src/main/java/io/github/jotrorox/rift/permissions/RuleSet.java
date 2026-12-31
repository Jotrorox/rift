package io.github.jotrorox.rift.permissions;

import io.github.jotrorox.rift.permissions.CompiledSubject.Decoration;
import io.github.jotrorox.rift.permissions.CompiledSubject.Entry;
import io.github.jotrorox.rift.permissions.CompiledSubject.MetaEntry;
import java.util.List;

/** Ranked rules compiled for one player or one group. */
public sealed interface RuleSet permits CompiledSubject, CompiledGroup {
    long revision();
    String primaryGroup();
    List<Entry> entries();
    List<Decoration> prefix();
    List<Decoration> suffix();
    List<MetaEntry> meta();
}
