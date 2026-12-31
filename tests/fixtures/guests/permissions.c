// Exercise the generated WIT imports directly, including error and no-op results.
#include "rift.h"

static const char *player = "4fb287f3-0cff-4fcb-a247-b788d3486f1c";

bool exports_rift_plugin_handler_init(rift_string_t *config, rift_registration_t *reg, rift_string_t *err) {
    rift_string_free(config);
    rift_string_t id = rift_str(player), key = rift_str("probe.init"), rejection = {0};
    bool grant = true;
    if (rift_plugin_permissions_set(&id, &key, &grant, &rejection) || !rejection.len) {
        *err = rift_string_dup("permission edits must be rejected during initialization");
        return false;
    }
    rift_string_free(&rejection);
    rift_registration_init(reg);
    rift_command_spec_t *cmd = rift_registration_add_command(reg, "permprobe", NULL, RIFT_PLUGIN_TYPES_SUGGEST_KIND_NONE);
    rift_command_set_console(cmd, true);
    rift_registration_add_hook(reg, RIFT_PLUGIN_TYPES_HOOK_COMMAND);
    return true;
}

static void probe(const rift_string_t *arg, rift_decision_t *ret) {
    rift_string_t id = rift_str(player), node = rift_str("probe.use"), group = rift_str("builder");
    rift_string_t key = rift_str("badge"), text = {0}, err = {0};
    uint64_t expiry = 4294967400ULL;
    bool ok, changed = true;

    if (rift_string_eq(arg, "membership-size")) {
        rift_string_list_t names;
        rift_plugin_permissions_groups(&id, &names);
        size_t bytes = 0;
        for (size_t i = 0; i < names.len; ++i) bytes += names.ptr[i].len;
        rift_decision_message_fmt(ret, "groups %zu bytes %zu", names.len, bytes);
        rift_string_list_free(&names);
        return;
    }
    if (rift_string_eq(arg, "groups")) {
        rift_string_list_t names;
        rift_plugin_permissions_groups(&id, &names);
        char list[512] = {0};
        size_t used = 0;
        for (size_t i = 0; i < names.len; ++i) {
            if (used + names.ptr[i].len + 2 > sizeof list) break;
            if (i) list[used++] = ',';
            memcpy(list + used, names.ptr[i].ptr, names.ptr[i].len);
            used += names.ptr[i].len;
        }
        rift_decision_message(ret, rift_text_plain(list));
        rift_string_list_free(&names);
        return;
    }
    if (rift_string_eq(arg, "directory")) {
        rift_plugin_permissions_list_groups(&text);
        if (text.len > 1800) {
            uint32_t sum = 0;
            for (size_t i = 0; i < text.len; ++i) sum += (i + 1) * text.ptr[i];
            rift_decision_message_fmt(ret, "bytes %zu sum %u", text.len, sum);
        } else rift_decision_message(ret, rift_text_plain_string(&text));
        rift_string_free(&text);
        return;
    }
    if (rift_string_eq(arg, "has")) {
        rift_decision_message(ret, rift_text_plain(rift_plugin_permissions_has(&id, &node) ? "yes" : "no"));
        return;
    }
    if (rift_string_eq(arg, "read")) {
        if (rift_plugin_permissions_meta(&id, &key, &text)) {
            rift_decision_message(ret, rift_text_plain_string(&text));
            rift_string_free(&text);
        } else rift_decision_message(ret, rift_text_plain("absent"));
        return;
    }
    if (rift_string_eq(arg, "join") || rift_string_eq(arg, "extend") || rift_string_eq(arg, "expired")
        || rift_string_eq(arg, "permanent") || rift_string_eq(arg, "unknown")) {
        if (rift_string_eq(arg, "expired")) expiry = 1;
        if (rift_string_eq(arg, "extend")) expiry += 99;
        if (rift_string_eq(arg, "unknown")) group = rift_str("unknown-group");
        ok = rift_plugin_permissions_add_group(&id, &group, rift_string_eq(arg, "permanent") ? NULL : &expiry, &changed, &err);
    } else if (rift_string_eq(arg, "leave")) {
        ok = rift_plugin_permissions_remove_group(&id, &group, &changed, &err);
    } else if (rift_string_eq(arg, "meta") || rift_string_eq(arg, "empty") || rift_string_eq(arg, "clear")
               || rift_string_eq(arg, "scoped") || rift_string_eq(arg, "remove-scoped") || rift_string_eq(arg, "badctx")) {
        bool clear = rift_string_eq(arg, "clear") || rift_string_eq(arg, "remove-scoped");
        bool scoped = rift_string_eq(arg, "scoped") || rift_string_eq(arg, "remove-scoped") || rift_string_eq(arg, "badctx");
        text = rift_str(rift_string_eq(arg, "empty") ? "" : "a \"quoted\" \\ value");
        rift_string_t context = rift_str(rift_string_eq(arg, "badctx") ? "{\"server\":4}"
            : "{\"server\":\"LOBBY\",\"region\":[\"west\",\"eu\"]}");
        ok = rift_plugin_permissions_set_meta(&id, &key, clear ? NULL : &text, scoped ? &context : NULL,
                                              scoped && !clear ? &expiry : NULL, &changed, &err);
    } else if (rift_string_eq(arg, "grant") || rift_string_eq(arg, "deny") || rift_string_eq(arg, "unset")
               || rift_string_eq(arg, "locked") || rift_string_eq(arg, "invalid") || rift_string_eq(arg, "badnode")) {
        bool allow = !rift_string_eq(arg, "deny");
        if (rift_string_eq(arg, "locked")) node = rift_str("probe.locked");
        if (rift_string_eq(arg, "invalid")) id = rift_str("Alex");
        if (rift_string_eq(arg, "badnode")) node = rift_str("bad node false");
        ok = rift_plugin_permissions_set(&id, &node, rift_string_eq(arg, "unset") ? NULL : &allow, &err);
    } else {
        rift_decision_message(ret, rift_text_plain("unknown probe"));
        return;
    }
    if (ok) rift_decision_message(ret, rift_text_plain(changed ? "changed" : "unchanged"));
    else {
        rift_decision_message_fmt(ret, "error %.*s", (int)err.len, (const char *)err.ptr);
        rift_string_free(&err);
    }
}

void exports_rift_plugin_handler_command(rift_context_t *ctx, rift_decision_t *ret) {
    if (ctx->console) probe(&ctx->args, ret);
    else rift_decision_continue(ret);
    rift_context_free(ctx);
}
