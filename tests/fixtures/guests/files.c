// Exercise the real WASI preopens, environment and captured standard streams.
#include "rift.h"
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>

static int count;

static void save(void) {
    FILE *generation = fopen("/data/generation", "wb");
    if (!generation || fprintf(generation, "%d", count) < 0 || fclose(generation)) abort();
    FILE *f = fopen("/data/visits/count", "wb");
    if (!f || fprintf(f, "%d", count) < 0 || fclose(f)) abort();
}

bool exports_rift_plugin_handler_init(rift_string_t *config, rift_registration_t *reg, rift_string_t *err) {
    (void)err;
    bool invalid_name = rift_string_eq(config, "true");
    rift_string_free(config);
    rift_string_t path;
    rift_plugin_meta_data_dir(&path);
    if (!rift_string_eq(&path, "/data")) abort();
    rift_string_free(&path);
    if (!rift_plugin_meta_config_dir(&path) || !rift_string_eq(&path, "/config")) abort();
    rift_string_free(&path);
    const char *label = getenv("RIFT_FIXTURE_LABEL");
    if (!label || strcmp(label, "isolated") || getenv("RIFT_FIXTURE_PRIVATE")) abort();
    FILE *settings = fopen("/config/name", "rb");
    if (!settings || fgetc(settings) != 'A' || fclose(settings)) abort();
    if (fopen("/config/name", "wb") || fopen("/config/forbidden", "wb")) abort();
    FILE *previous = fopen("/data/visits/count", "rb");
    if (previous) {
        if (fscanf(previous, "%d", &count) != 1 || fclose(previous)) abort();
    } else if (mkdir("/data/visits", 0700)) abort();
    ++count;
    save();
    if (invalid_name) {
        FILE *invalid = fopen("/data/invalid.", "wb");
        if (!invalid || fclose(invalid)) abort();
    }
    puts("guest standard output");
    fflush(stdout);
    fprintf(stderr, "guest standard error\n");
    rift_registration_init(reg);
    rift_registration_add_command(reg, "visit", NULL, RIFT_PLUGIN_TYPES_SUGGEST_KIND_NONE);
    rift_registration_add_hook(reg, RIFT_PLUGIN_TYPES_HOOK_COMMAND);
    return true;
}

void exports_rift_plugin_handler_command(rift_context_t *ctx, rift_decision_t *ret) {
    ++count;
    save();
    rift_decision_message_fmt(ret, "visit %d", count);
    rift_context_free(ctx);
}
