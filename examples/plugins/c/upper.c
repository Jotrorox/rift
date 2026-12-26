// A worker transforms text for the player who submitted /upper.
#include "rift.h"

static struct {
    uint64_t handle;
    rift_string_t target;
} pending[8];

bool exports_rift_plugin_handler_init(rift_string_t *config, rift_registration_t *reg, rift_string_t *err) {
    (void)err;
    rift_string_free(config);
    rift_registration_init(reg);
    rift_registration_add_command(reg, "upper", NULL, RIFT_PLUGIN_TYPES_SUGGEST_KIND_NONE);
    rift_registration_add_hook(reg, RIFT_PLUGIN_TYPES_HOOK_COMMAND);
    return true;
}

void exports_rift_plugin_handler_command(rift_context_t *ctx, rift_decision_t *ret) {
    if (ctx->args.len == 0 || ctx->args.len > 240) {
        rift_decision_message(ret, rift_text_plain("Usage /upper <1-240 bytes of text>"));
    } else {
        size_t slot = 0;
        while (slot < 8 && pending[slot].target.len) ++slot;
        uint64_t handle;
        if (slot < 8 && rift_background_run(ctx->args.ptr, ctx->args.len, &handle)) {
            pending[slot].handle = handle;
            pending[slot].target = rift_string_clone(&ctx->uuid);
            rift_decision_continue(ret);
        } else {
            rift_decision_message(ret, rift_text_plain("Worker unavailable. Please try again."));
        }
    }
    rift_context_free(ctx);
}

// The worker has separate memory. Change only ASCII bytes, leaving UTF-8
// sequences intact, and transfer ownership of the input to the result.
bool exports_rift_plugin_handler_work(rift_bytes_t *input, rift_bytes_t *out, rift_string_t *err) {
    (void)err;
    for (size_t i = 0; i < input->len; ++i) {
        if (input->ptr[i] >= 'a' && input->ptr[i] <= 'z') input->ptr[i] -= 'a' - 'A';
    }
    *out = *input;
    return true;
}

void exports_rift_plugin_handler_job_done(uint64_t handle, rift_job_outcome_t *result) {
    for (size_t i = 0; i < 8; ++i) {
        if (!pending[i].target.len || pending[i].handle != handle) continue;
        rift_text_t text = result->is_err
            ? rift_text_plain("Worker failed.")
            : rift_text_plain_n((const char *)result->val.ok.ptr, result->val.ok.len);
        rift_message(&pending[i].target, text);
        rift_string_free(&pending[i].target);
        break;
    }
    rift_job_outcome_free(result);
}
