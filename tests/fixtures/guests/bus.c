// Standalone WASI component for tests/component_bus.py.
#include "rift.h"

static const uint8_t bytes[] = {0, 0x52, 0xff, 0x54};
static uint8_t oversized[65536];
static char long_subject[1026];

bool exports_rift_plugin_handler_work_init(rift_string_t *config, rift_string_t *err) {
    rift_string_free(config);
    rift_bytes_t response;
    rift_string_t failure = {0};
    if (rift_bus_request("game.echo", bytes, sizeof bytes, 60000, &response, &failure))
        abort();
    if (!rift_string_eq(&failure, "bus calls require an active component")) {
        *err = failure;
        return false;
    }
    rift_string_free(&failure);
    return true;
}

bool exports_rift_plugin_handler_init(rift_string_t *config, rift_registration_t *reg, rift_string_t *err) {
    rift_string_free(config);
    rift_string_t failure = {0};
    rift_bytes_t response;
    uint64_t id;
    // Validation loads the guest too. Neither import may publish in init.
    if (rift_bus_request("game.echo", bytes, sizeof bytes, 10, &response, &failure))
        abort();
    rift_string_free(&failure);
    if (rift_bus_stream_publish("game.job", bytes, sizeof bytes, &id, &failure))
        abort();
    rift_string_free(&failure);
    rift_string_t subject = rift_str("game.self");
    if (!rift_plugin_bus_subscribe(&subject, NULL, &id, err)) return false;
    rift_registration_init(reg);
    rift_registration_add_command(reg, "buscheck", NULL, RIFT_PLUGIN_TYPES_SUGGEST_KIND_NONE);
    rift_registration_add_hook(reg, RIFT_PLUGIN_TYPES_HOOK_COMMAND);
    rift_registration_add_hook(reg, RIFT_PLUGIN_TYPES_HOOK_MESSAGE);
    return true;
}

void exports_rift_plugin_handler_command(rift_context_t *ctx, rift_decision_t *ret) {
    const rift_string_t *arg = &ctx->args;
    const char *stream = rift_string_eq(arg, "put") ? "game.job" :
                         rift_string_eq(arg, "missing") ? "other.job" :
                         rift_string_eq(arg, "ambiguous") ? "game.both" :
                         rift_string_eq(arg, "limit") ? "game.small" : NULL;
    rift_string_t error = {0};
    if (stream) {
        uint64_t seq;
        if (rift_bus_stream_publish(stream, bytes, sizeof bytes, &seq, &error))
            rift_decision_message_fmt(ret, "stored %llu", (unsigned long long)seq);
    } else if (rift_string_eq(arg, "oversized")) {
        rift_bytes_t response;
        if (rift_bus_request("game.echo", oversized, sizeof oversized, 100, &response, &error))
            abort();
    } else if (rift_string_eq(arg, "long") || rift_string_eq(arg, "overlong")) {
        size_t length = rift_string_eq(arg, "long") ? 1024 : 1025;
        memset(long_subject, 'x', length);
        long_subject[length] = 0;
        rift_bytes_t response;
        if (rift_bus_request(long_subject, bytes, sizeof bytes, 100, &response, &error))
            abort();
    } else if (rift_string_eq(arg, "network")) {
        const char request[] = "{\"player\":\"Tester\"}";
        rift_bytes_t reply;
        if (rift_bus_request("rift.network.player", request, sizeof request - 1, 150, &reply, &error)) {
            rift_decision_message(ret, rift_text_plain_n((const char *)reply.ptr, reply.len));
            rift_bytes_free(&reply);
        }
    } else if (rift_string_eq(arg, "report")) {
        const char data[] = "{\"server\":\"lobby\",\"state\":\"ROUND\",\"draining\":true}";
        rift_bytes_t body = rift_bytes_view(data, sizeof data - 1);
        rift_string_t subject = rift_str("rift.server.state");
        uint32_t delivered = 0;
        if (rift_plugin_bus_publish(&subject, &body, NULL, &delivered, &error))
            rift_decision_message_fmt(ret, "reported %u", delivered);
    } else {
        const char *subject = rift_string_eq(arg, "invalid") ? "game.*" :
                              rift_string_eq(arg, "absent") ? "game.none" :
                              rift_string_eq(arg, "self") ? "game.self" :
                              rift_string_eq(arg, "reserved") ? "rift.control.reload" : "game.echo";
        uint32_t ms = rift_string_eq(arg, "deadline") ? 50 : rift_string_eq(arg, "zero") ? 0 :
                      rift_string_eq(arg, "maximum") ? 60000 : rift_string_eq(arg, "too-long") ? 60001 : 5000;
        rift_bytes_t reply;
        if (rift_bus_request(subject, bytes, sizeof bytes, ms, &reply, &error)) {
            const uint8_t expected[] = {0xff, 0, 'O', 'K'};
            bool exact = rift_string_eq(arg, "empty") ? reply.len == 0 :
                         reply.len == sizeof expected && !memcmp(reply.ptr, expected, sizeof expected);
            rift_decision_message(ret, rift_text_plain(exact ? "reply OK" : "wrong reply"));
            rift_bytes_free(&reply);
        }
    }
    if (error.len) {
        rift_decision_message(ret, rift_text_plain_n((const char *)error.ptr, error.len));
        rift_string_free(&error);
    }
    rift_context_free(ctx);
}
