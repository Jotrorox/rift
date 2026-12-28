// Exercise limits in the guest so host-side validation alone cannot pass.
#include "rift.h"

static uint64_t active_timer;
static bool fired;
static uint8_t setting;

static bool receive_settings(rift_string_t *config, rift_string_t *err) {
    if (config->len != 65536 || config->ptr[0] != '"' || config->ptr[65535] != '"' ||
        config->ptr[1] != config->ptr[65534]) {
        *err = rift_string_dup("truncated settings");
        rift_string_free(config);
        return false;
    }
    setting = config->ptr[1];
    rift_string_free(config);
    return true;
}

static bool load(rift_string_t *config, rift_string_t *err) {
    if (!receive_settings(config, err)) return false;
    // 1024 pages grow the module by 64 MiB in addition to its initial size.
    // A small cap must stop this and a larger one must cross the former cap.
    size_t before = __builtin_wasm_memory_size(0);
    if (!before || __builtin_wasm_memory_grow(0, 65536) != (size_t)-1) abort();
    // Even when a large linear memory is allowed, the separate work
    // budget must reject a single 320 MiB growth before allocating it.
    if (setting == 'f') {
        (void)__builtin_wasm_memory_grow(0, 5120);
        abort();
    }
    size_t previous = __builtin_wasm_memory_grow(0, 1024);
    if ((setting == 's' && previous != (size_t)-1) ||
        (setting != 's' && (previous != before || __builtin_wasm_memory_size(0) != before + 1024))) {
        *err = rift_string_dup("unexpected linear memory growth");
        return false;
    }
    return true;
}

bool exports_rift_plugin_handler_work_init(rift_string_t *config, rift_string_t *err) {
    return load(config, err);
}

bool exports_rift_plugin_handler_init(rift_string_t *config, rift_registration_t *reg, rift_string_t *err) {
    if (!load(config, err)) return false;
    rift_registration_init(reg);
    rift_registration_add_hook(reg, RIFT_PLUGIN_TYPES_HOOK_TIMER);
    rift_registration_add_hook(reg, RIFT_PLUGIN_TYPES_HOOK_MESSAGE);
    rift_registration_add_hook(reg, RIFT_PLUGIN_TYPES_HOOK_HTTP);
    uint64_t last = 0;
    for (size_t k = 0; k < 1024; ++k)
        last = rift_plugin_timers_after(300000);
    uint64_t excess = rift_plugin_timers_after(1);
    if (rift_plugin_timers_cancel(excess) || !rift_plugin_timers_cancel(last) ||
        rift_plugin_timers_cancel(last)) abort();
    active_timer = rift_plugin_timers_after(10);
    char topic[] = "wasm.000";
    for (int k = 0; k < 256; ++k) {
        topic[5] = '0' + k / 100;
        topic[6] = '0' + k / 10 % 10;
        topic[7] = '0' + k % 10;
        rift_string_t subject = rift_str(topic);
        if (!rift_plugin_bus_subscribe(&subject, NULL, &last, err)) return false;
    }
    rift_string_t denied = {0}, subject = rift_str("wasm.full");
    if (rift_plugin_bus_subscribe(&subject, NULL, &excess, &denied) || !denied.len) abort();
    rift_string_free(&denied);
    if (!rift_plugin_bus_unsubscribe(last) || rift_plugin_bus_unsubscribe(last)) abort();
    if (!rift_plugin_bus_subscribe(&subject, NULL, &excess, err)) return false;
    return excess != last && !rift_plugin_bus_unsubscribe(last);
}

void exports_rift_plugin_handler_timer(uint64_t handle) {
    if (handle != active_timer) abort();
    fired = true;
}

bool exports_rift_plugin_handler_reload(rift_string_t *config, rift_string_t *err) {
    return receive_settings(config, err);
}

bool exports_rift_plugin_handler_http(exports_rift_plugin_handler_http_request_t *request,
                                      exports_rift_plugin_handler_http_response_t *response) {
    rift_plugin_types_http_request_free(request);
    char marker[] = {(char)setting, 0};
    response->status = 200;
    response->content_type = rift_string_dup("text/plain");
    response->body = rift_string_dup(fired ? marker : "waiting");
    return true;
}
