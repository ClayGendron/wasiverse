/* js.wasm's entry points: one script per instance, as node and bun run one.
 *
 *   wizer.initialize   called once by the build, which keeps the memory it leaves as the program:
 *                      the C constructors have run, and the runtime holds the bootstrap. The
 *                      program does not export it.
 *   _start             one run: the working directory the host names is entered, the call's own
 *                      arguments, environment, clock, and random numbers are taken, and the
 *                      script runs.
 *
 * This file takes the place of wasi-libc's own start file, whose _start runs the constructors
 * again over the memory that holds their results. */
#include "quickjs.h"
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <wasi/api.h>

/* main.c */
int wasiverse_js_make(JSRuntime **rt_out, JSContext **ctx_out);
void wasiverse_js_forget_host(void);
int wasiverse_js_resume(JSRuntime *rt, JSContext *ctx, int fresh);
void wasiverse_js_clear_unused_stack(void);
int wasiverse_js_drain(JSRuntime *rt, JSContext *ctx);
int wasiverse_js_take_rejections(JSContext *ctx, int report);
int32_t wasiverse_js_exit_code(JSContext *ctx);
int wasiverse_js_emit_exit(JSContext *ctx, int status);
void wasiverse_js_print_exception(JSContext *ctx);
/* guests/common/start_dir.c */
void wasiverse_enter_start_dir(void);
/* The linker's calls of every C constructor, and the C library's at an end. */
void __wasm_call_ctors(void);
void __wasm_call_dtors(void);

static JSRuntime *rt;
static JSContext *ctx;

/* The constructors and the runtime, unless the build did them. Returns 0, or 1 (printed). */
static int make(void) {
    if (rt != NULL) return 0;
    __wasm_call_ctors();
    return wasiverse_js_make(&rt, &ctx);
}

__attribute__((export_name("wizer.initialize"))) void wasiverse_js_prepare(void);
__attribute__((export_name("wizer.initialize"))) void wasiverse_js_prepare(void) {
    if (make() != 0) abort();
    fflush(stderr);
    wasiverse_js_clear_unused_stack();
}

/* The run's status. */
static int run(void) {
    if (make() != 0) return 1;
    wasiverse_js_forget_host();
    wasiverse_enter_start_dir();
    if (wasiverse_js_resume(rt, ctx, 1) != 0) return 1;
    JSValue global = JS_GetGlobalObject(ctx);
    JSValue main_fn = JS_GetPropertyStr(ctx, global, "__wasiverse_main");
    JS_FreeValue(ctx, global);
    int status = 0;
    JSValue res = JS_Call(ctx, main_fn, JS_UNDEFINED, 0, NULL);
    JS_FreeValue(ctx, main_fn);
    if (JS_IsException(res)) {
        wasiverse_js_print_exception(ctx);
        status = 1;
    } else {
        int32_t code = 0;
        if (JS_IsNumber(res) && JS_ToInt32(ctx, &code, res) == 0) status = code;
        JS_FreeValue(ctx, res);
        if (wasiverse_js_drain(rt, ctx) != 0) status = 1;
        if (wasiverse_js_take_rejections(ctx, 1) > 0 && status == 0) status = 1;
        int32_t set = wasiverse_js_exit_code(ctx); /* process.exitCode */
        if (set != 0) status = set;
    }
    if (wasiverse_js_emit_exit(ctx, status) != 0 && status == 0) status = 1;
    return status;
}

/* The heap is not taken apart at the end: the instance is discarded whole. */
void _start(void);
__attribute__((export_name("_start"))) void _start(void) {
    int status = run();
    __wasm_call_dtors();
    if (status != 0) __wasi_proc_exit((__wasi_exitcode_t)status);
}
