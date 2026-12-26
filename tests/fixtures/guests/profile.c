// Check both player-info paths inside a real component. Include a large
// signed value, a Unicode unsigned property and a present empty signature.
#include "rift.h"

bool exports_rift_plugin_handler_init(rift_string_t *config, rift_registration_t *reg, rift_string_t *err) {
    (void)err;
    rift_string_free(config);
    rift_registration_init(reg);
    rift_registration_add_command(reg, "profile", NULL, RIFT_PLUGIN_TYPES_SUGGEST_KIND_NONE);
    rift_registration_add_hook(reg, RIFT_PLUGIN_TYPES_HOOK_COMMAND);
    return true;
}

static bool check_profile(const rift_player_info_t *player) {
    if (!rift_string_eq(&player->name, "Signed")) return player->properties.len == 0;
    if (player->properties.len != 3) return false;
    const rift_plugin_types_profile_property_t *p = player->properties.ptr;
    if (!rift_string_eq(&p[0].name, "textures") || p[0].value.len != 4097 ||
        !p[0].signature.is_some || !rift_string_eq(&p[0].signature.val, "fixture-signature")) return false;
    for (size_t i = 0; i < p[0].value.len; ++i) {
        if (p[0].value.ptr[i] != 'x') return false;
    }
    return rift_string_eq(&p[1].name, "custom") &&
        rift_string_eq(&p[1].value, "café") && !p[1].signature.is_some &&
        rift_string_eq(&p[2].name, "empty") && p[2].value.len == 0 &&
        p[2].signature.is_some && p[2].signature.val.len == 0;
}

void exports_rift_plugin_handler_command(rift_context_t *ctx, rift_decision_t *ret) {
    rift_string_t err;
    rift_plugin_players_option_player_info_t found;
    rift_plugin_players_list_player_info_t all;
    const char *result = "profile lookup failed";
    if (rift_plugin_players_get(&ctx->uuid, &found, &err)) {
        const bool ok = found.is_some && check_profile(&found.val);
        rift_plugin_players_option_player_info_free(&found);
        if (ok) {
            result = "profile list failed";
            if (rift_plugin_players_list(NULL, &all, &err)) {
                bool valid = all.len == (rift_string_eq(&ctx->args, "pair") ? 2 : 1);
                for (size_t i = 0; i < all.len; ++i) valid = valid && check_profile(&all.ptr[i]);
                if (valid) result = "profile ok";
                rift_plugin_players_list_player_info_free(&all);
            } else {
                rift_string_free(&err);
            }
        }
    } else {
        rift_string_free(&err);
    }
    rift_decision_message(ret, rift_text_plain(result));
    rift_context_free(ctx);
}
