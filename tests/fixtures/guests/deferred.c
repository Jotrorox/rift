// Defer real admission, moderation and transfer decisions. Return a
// deliberately conflicting immediate result so accidental use is visible.
#include "rift.h"
#include <stdio.h>

static struct {
    uint64_t timer, ticket;
    rift_decision_t answer;
} requests[8];
static uint64_t expired;
static bool healthy = true;

static bool rejected(void) {
    uint64_t unused;
    rift_string_t err = {0};
    if (rift_plugin_background_defer(&unused, &err)) return false;
    bool ok = err.len > 0;
    rift_string_free(&err);
    return ok;
}

static uint64_t begin(void) {
    uint64_t ticket;
    if (!rift_background_defer(&ticket) || !ticket || !rejected()) abort();
    return ticket;
}

static void later(uint64_t ticket, uint32_t delay, rift_decision_t answer) {
    for (size_t i = 0; i < 8; ++i) {
        if (requests[i].timer) continue;
        requests[i].ticket = ticket;
        requests[i].answer = answer;
        requests[i].timer = rift_plugin_timers_after(delay);
        return;
    }
    abort();
}

bool exports_rift_plugin_handler_init(rift_string_t *config, rift_registration_t *reg, rift_string_t *err) {
    rift_string_free(config);
    if (!rejected()) {
        *err = rift_string_dup("init acquired a ticket");
        return false;
    }
    rift_registration_init(reg);
    rift_registration_add_command(reg, "deferred", NULL, RIFT_PLUGIN_TYPES_SUGGEST_KIND_DYNAMIC);
    // The full fixed list exceeds the 16-bit control frame even though it
    // normalizes to two entries after registration.
    const char *fixed[1024];
    for (size_t i = 0; i < 1023; ++i) fixed[i] = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    fixed[1023] = "Last";
    rift_registration_add_command_fixed(reg, "choices", NULL, fixed, 1024);
    rift_hook_t hooks[] = {
        RIFT_PLUGIN_TYPES_HOOK_LOGIN, RIFT_PLUGIN_TYPES_HOOK_INITIAL_SERVER, RIFT_PLUGIN_TYPES_HOOK_SUGGEST,
        RIFT_PLUGIN_TYPES_HOOK_COMMAND, RIFT_PLUGIN_TYPES_HOOK_TIMER,
        RIFT_PLUGIN_TYPES_HOOK_BEFORE_TRANSFER, RIFT_PLUGIN_TYPES_HOOK_KICK, RIFT_PLUGIN_TYPES_HOOK_CHAT,
    };
    for (size_t i = 0; i < sizeof hooks / sizeof *hooks; ++i) rift_registration_add_hook(reg, hooks[i]);
    return true;
}

void exports_rift_plugin_handler_timer(uint64_t timer) {
    if (!rejected()) abort();
    for (size_t i = 0; i < 8; ++i) {
        if (requests[i].timer != timer) continue;
        uint64_t id = requests[i].ticket;
        requests[i].timer = 0;
        if (!rift_background_resolve(id, &requests[i].answer)) abort();
        rift_decision_t duplicate;
        rift_decision_continue(&duplicate);
        if (rift_background_resolve(id, &duplicate)) healthy = false;
        return;
    }
    abort();
}

void exports_rift_plugin_handler_login(rift_context_t *ctx, rift_decision_t *ret) {
    uint64_t id = begin();
    rift_decision_t answer;
    // An inappropriate action fails without consuming the ticket.
    rift_decision_server(&answer, "games");
    if (rift_background_resolve(id, &answer)) abort();
    if (rift_string_eq(&ctx->name, "Blocked")) rift_decision_deny(&answer, rift_text_plain("Denied later"));
    else rift_decision_continue(&answer);
    later(id, 12, answer);
    rift_decision_deny(ret, rift_text_plain("Ignored"));
    rift_context_free(ctx);
}

void exports_rift_plugin_handler_initial_server(rift_context_t *ctx, rift_decision_t *ret) {
    rift_decision_t answer;
    if (rift_string_eq(&ctx->name, "Mapped")) rift_decision_server(&answer, "games");
    else rift_decision_continue(&answer);
    later(begin(), 8, answer);
    rift_decision_deny(ret, rift_text_plain("Ignored"));
    rift_context_free(ctx);
}

void exports_rift_plugin_handler_before_transfer(rift_context_t *ctx, rift_decision_t *ret) {
    rift_decision_t answer;
    rift_decision_continue(&answer);
    later(begin(), 8, answer);
    rift_decision_deny(ret, rift_text_plain("Ignored"));
    rift_context_free(ctx);
}

void exports_rift_plugin_handler_kick(rift_context_t *ctx, rift_decision_t *ret) {
    rift_decision_t answer;
    rift_decision_server(&answer, "lobby");
    later(begin(), 8, answer);
    rift_decision_deny(ret, rift_text_plain("Ignored"));
    rift_context_free(ctx);
}

void exports_rift_plugin_handler_chat(rift_chat_attempt_t *attempt, rift_decision_t *ret) {
    rift_decision_t answer;
    rift_decision_deny(&answer, rift_text_plain("Moderated later"));
    later(begin(), 8, answer);
    rift_decision_continue(ret);
    rift_chat_attempt_free(attempt);
}

void exports_rift_plugin_handler_command(rift_context_t *ctx, rift_decision_t *ret) {
    uint64_t id = begin();
    rift_decision_t answer;
    if (expired && rift_string_eq(&ctx->args, "now")) {
        rift_decision_message(&answer, rift_text_plain("Stale reply"));
        if (rift_background_resolve(expired, &answer)) healthy = false;
        expired = 0;
    }
    if (rift_string_eq(&ctx->args, "timeout") || rift_string_eq(&ctx->args, "retire")) {
        expired = id;
        rift_log(RIFT_INFO, "holding " RIFT_STR_FMT, RIFT_STR_ARG(ctx->args));
    } else if (rift_string_eq(&ctx->args, "now") || rift_string_eq(&ctx->args, "trap")) {
        rift_decision_message(&answer, rift_text_plain(healthy ? "Immediate" : "Duplicate accepted"));
        if (!rift_background_resolve(id, &answer)) abort();
        if (rift_string_eq(&ctx->args, "trap")) abort();
        rift_decision_continue(&answer);
        if (rift_background_resolve(id, &answer)) abort();
    } else {
        rift_decision_message_fmt(&answer, "Later " RIFT_STR_FMT, RIFT_STR_ARG(ctx->args));
        later(id, rift_string_eq(&ctx->args, "slow") ? 180 : 8, answer);
    }
    rift_decision_message(ret, rift_text_plain("Ignored"));
    rift_context_free(ctx);
}

void exports_rift_plugin_handler_suggest(rift_context_t *ctx, rift_suggestion_list_t *ret) {
    if (!rejected()) abort();
    *ret = (rift_suggestion_list_t){0};
    if (rift_string_eq(&ctx->word, "L")) {
        // The last 101 suggestions match. Their typed tooltips exceed the
        // size of a control frame and must survive the worker round trip.
        char title[1025], json[1100], word[32];
        memset(title, 'r', sizeof title - 1);
        title[sizeof title - 1] = 0;
        snprintf(json, sizeof json, "{\"text\":\"%s\",\"color\":\"gold\"}", title);
        rift_text_t tip = rift_text_json(json);
        for (size_t i = 0; i < 923; ++i) rift_suggestions_add(ret, "skip", NULL);
        for (size_t i = 0; i < 101; ++i) {
            snprintf(word, sizeof word, "late-%zu", i);
            rift_suggestions_add(ret, word, &tip);
        }
        rift_context_free(ctx);
        return;
    }
    rift_text_t skip = rift_text_plain("Filtered out");
    rift_text_t colored = rift_text_json("{\"text\":\"Answer now\",\"color\":\"green\"}");
    rift_text_t literal = rift_text_plain("mini:<red>Literal");
    rift_suggestions_add(ret, "skip", &skip);
    rift_suggestions_add(ret, "now", &colored);
    rift_suggestions_add(ret, "now", NULL);
    rift_suggestions_add(ret, "next", NULL);
    rift_suggestions_add(ret, "never", &literal);
    rift_context_free(ctx);
}
