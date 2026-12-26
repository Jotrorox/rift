package io.github.jotrorox.rift.permissions.client;

import static io.github.jotrorox.rift.messaging.Json.bool;
import static io.github.jotrorox.rift.messaging.Json.number;
import static io.github.jotrorox.rift.messaging.Json.object;
import static io.github.jotrorox.rift.messaging.Json.text;

import io.github.jotrorox.rift.messaging.Json;
import io.github.jotrorox.rift.permissions.CommandReply;
import io.github.jotrorox.rift.permissions.CompiledGroup;
import io.github.jotrorox.rift.permissions.CompiledSubject;
import io.github.jotrorox.rift.permissions.CompiledSubject.Decoration;
import io.github.jotrorox.rift.permissions.CompiledSubject.Entry;
import io.github.jotrorox.rift.permissions.CompiledSubject.EntryKind;
import io.github.jotrorox.rift.permissions.CompiledSubject.MetaEntry;
import io.github.jotrorox.rift.permissions.ContextSet;
import io.github.jotrorox.rift.permissions.GroupInfo;
import io.github.jotrorox.rift.permissions.MetaView;
import io.github.jotrorox.rift.permissions.Tristate;
import io.github.jotrorox.rift.permissions.Uuids;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.OptionalLong;
import java.util.function.Function;

/** Only trust a complete snapshot. A missing field must never turn a denial into an allowance. */
final class Codec {
    private Codec() {}

    static <T> List<T> list(Json item, Function<Json.Obj, T> read) {
        if (!(item instanceof Json.Arr array)) {
            throw new IllegalArgumentException("Expected an array");
        }
        List<T> values = new ArrayList<>(array.items().size());
        for (Json value : array.items()) {
            values.add(read.apply(object(value)));
        }
        return List.copyOf(values);
    }

    static Json response(String text) {
        Json.Obj reply = object(Json.parse(text));
        if (!bool(reply.get("ok"))) {
            throw new Refused(text(reply.get("error")));
        }
        return reply.get("data");
    }

    static final class Refused extends IllegalStateException {
        Refused(String message) { super(message); }
    }

    static ContextSet readContextSet(Json item) {
        ContextSet.Builder contexts = ContextSet.builder();
        object(item).members().forEach((key, value) -> {
            if (value instanceof Json.Arr multiple) {
                if (multiple.items().isEmpty()) {
                    throw new IllegalArgumentException("Empty context list");
                }
                multiple.items().forEach(v -> contexts.add(key, text(v)));
            } else {
                contexts.add(key, text(value));
            }
        });
        ContextSet set = contexts.build();
        if (!set.isSatisfiable()) {
            throw new IllegalArgumentException("Conflicting contexts");
        }
        return set;
    }

    private static OptionalLong expiry(Json.Obj item) {
        return item.get("exp") == null ? OptionalLong.empty() : OptionalLong.of(number(item.get("exp")));
    }

    private static int rank(Json.Obj item) {
        int value = Math.toIntExact(number(item.get("rank")));
        if (value < 0) {
            throw new IllegalArgumentException("Negative rank");
        }
        return value;
    }

    private static Entry entry(Json.Obj item) {
        EntryKind kind = switch (text(item.get("k"))) {
            case "perm" -> EntryKind.PERMISSION;
            case "group" -> EntryKind.GROUP;
            default -> throw new IllegalArgumentException("Unknown permission entry");
        };
        return new Entry(kind, text(item.get("key")), bool(item.get("v")),
                readContextSet(item.get("ctx")), rank(item), expiry(item));
    }

    private static Decoration decoration(Json.Obj item) {
        return new Decoration(Math.toIntExact(number(item.get("p"))), text(item.get("t")),
                readContextSet(item.get("ctx")), rank(item), expiry(item));
    }

    private static MetaEntry meta(Json.Obj item) {
        return new MetaEntry(text(item.get("key")), text(item.get("v")),
                readContextSet(item.get("ctx")), rank(item), expiry(item));
    }

    static CompiledSubject readCompiledSubject(Json item) {
        Json.Obj obj = object(item);
        CompiledGroup rules = compiledRules(obj);
        return new CompiledSubject(rules.revision(), Uuids.parse(text(obj.get("uuid"))), rules.primaryGroup(),
                rules.entries(), rules.prefix(), rules.suffix(), rules.meta());
    }

    static CompiledGroup compiledRules(Json.Obj obj) {
        return new CompiledGroup(number(obj.get("revision")), text(obj.get("primary_group")),
                list(obj.get("entries"), Codec::entry),
                list(obj.get("prefix"), Codec::decoration), list(obj.get("suffix"), Codec::decoration),
                list(obj.get("meta"), Codec::meta));
    }

    static GroupInfo group(Json.Obj obj) {
        return new GroupInfo(text(obj.get("name")), Math.toIntExact(number(obj.get("weight"))),
                text(obj.get("display_name")));
    }

    static CommandReply command(Json item) {
        Json.Obj obj = object(item);
        return new CommandReply(bool(obj.get("accepted")), number(obj.get("revision")), text(obj.get("text")));
    }

    static Tristate readTristate(Json item) {
        return item instanceof Json.Null ? Tristate.UNDEFINED : Tristate.of(bool(item));
    }

    static MetaView readMetaView(Json item) {
        Json.Obj obj = object(item);
        Map<String, String> meta = new LinkedHashMap<>();
        object(obj.get("meta")).members().forEach((k, v) -> meta.put(k, text(v)));
        return new MetaView(obj.get("prefix") instanceof Json.Null ? null : text(obj.get("prefix")),
                obj.get("suffix") instanceof Json.Null ? null : text(obj.get("suffix")),
                meta, text(obj.get("primary_group")));
    }
}
