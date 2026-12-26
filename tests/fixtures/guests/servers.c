// Test-only adapter. Each authenticated HTTP request invokes one WIT
// import and returns its success or error string to the test process.
#include "rift.h"

bool exports_rift_plugin_handler_init(rift_string_t *config, rift_registration_t *registration, rift_string_t *err) {
    rift_string_free(config);
    rift_string_t group = rift_str("arena"), result = {0}, denied = {0};
    if (rift_plugin_servers_create(&group, &result, &denied)) {
        rift_string_free(&result);
        *err = rift_string_dup("server creation succeeded before activation");
        return false;
    }
    rift_string_free(&denied);
    rift_registration_init(registration);
    rift_registration_add_hook(registration, RIFT_PLUGIN_TYPES_HOOK_HTTP);
    return true;
}

static bool matches(rift_string_t path, const char *name) {
    return path.len == strlen(name) && memcmp(path.ptr, name, path.len) == 0;
}

bool exports_rift_plugin_handler_http(exports_rift_plugin_handler_http_request_t *request,
                                      exports_rift_plugin_handler_http_response_t *response) {
    rift_string_t path = request->path, *input = &request->body, result = {0}, err = {0};
    bool ok;
    if (matches(path, "/create")) {
        ok = rift_plugin_servers_create(input, &result, &err);
    } else if (matches(path, "/remove")) {
        ok = rift_plugin_servers_remove(input, &result, &err);
    } else if (matches(path, "/start")) {
        ok = rift_plugin_servers_start(input, &result, &err);
    } else if (matches(path, "/stop")) {
        ok = rift_plugin_servers_stop(input, &result, &err);
    } else if (matches(path, "/download")) {
        ok = rift_plugin_servers_download(input, &result, &err);
    } else if (path.len > 9 && memcmp(path.ptr, "/control/", 9) == 0) {
        rift_string_t operation = {path.ptr + 9, path.len - 9};
        ok = rift_plugin_servers_control(&operation, input, &result, &err);
    } else {
        rift_plugin_types_http_request_free(request);
        return false;
    }
    rift_plugin_types_http_request_free(request);
    response->status = ok ? 200 : 409;
    response->content_type = rift_string_dup("text/plain");
    response->body = ok ? result : err;
    return true;
}
