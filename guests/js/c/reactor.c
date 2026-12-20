/* js-reactor.wasm's entry points: the JavaScript program kept alive across the turns of a session.
 *
 *   _initialize   the C constructors, once. An instance whose memory was copied from a snapshot
 *                 holds their results already, and its _initialize does nothing.
 *   turn          one turn: code from host_alloc'd memory, evaluated as a global script with
 *                 top-level await. A turn's let, const, class, and function declarations are
 *                 seen by the next. Its last value, when not undefined, is printed as console.log
 *                 prints it. Pending jobs and timers then run to the end, inside the turn; one
 *                 that throws is printed and the rest still run. No job or timer outlives it.
 *   shutdown      the session's end: the process's 'exit' handlers, once.
 *   checkpoint    called twice around the host's read of the session's memory between turns:
 *                 checkpoint(1) leaves the instance ready to be copied, checkpoint(0) puts the live
 *                 instance back. An instance the copy starts resumes at its first turn.
 *
 * A turn returns its status, 0 to 255: 1 for an error nothing caught or a rejection nothing
 * handled, else process.exitCode. process.exit(n) ends the turn with 256 plus n, and the host
 * then closes the session; no job or timer of the turn runs after it. A top-level await that
 * nothing will settle ends the turn with 256 plus 13, as Node ends a script, so no later turn can
 * resume it. -1 refuses the call and runs no JavaScript.
 *
 * The first turn enters the working directory the host names and makes the runtime; the runtime
 * reads its arguments and environment there. The same program built as a command, js.wasm, runs
 * one script per instance; this module never runs main. */
#include "quickjs.h"
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wasi/api.h>
#include <wasi/libc-environ.h>
#include <wasi/libc.h>

/* main.c */
int wasiverse_js_start(JSRuntime **rt_out, JSContext **ctx_out, int argc, char **argv);
int wasiverse_js_take_rejections(JSContext *ctx, int report);
int32_t wasiverse_js_exit_code(JSContext *ctx);
int wasiverse_js_emit_exit(JSContext *ctx, int status);
void wasiverse_js_print_value_error(JSContext *ctx, JSValueConst exc);
void wasiverse_js_print_exception(JSContext *ctx);
extern int wasiverse_js_exit_requested;
/* fs_io.c */
extern __wasi_timestamp_t wasiverse_js_monotonic_offset;
/* guests/common/start_dir.c */
int wasiverse_start_dir_status(void);
/* wasi-libc's working directory, whose meaning is that of its chdir.c and getcwd.c. */
extern char *__wasilibc_cwd;
/* The linker's call of every C constructor. */
void __wasm_call_ctors(void);

#define QUIT 256

static JSRuntime *rt;
static JSContext *ctx;
static int ctors_ran;   /* in memory, so a copy of it says the constructors ran */
static int entered_dir; /* the working directory was entered in this instance */
static int turned;      /* a turn has returned */
static int in_turn;
static int shut;
static int exit_status;  /* the status process.exit gave */
static int quit_status;  /* the status the session quit with, for the 'exit' handlers */
static int checkpointing; /* between checkpoint(1) and checkpoint(0), and in every copy */
static int resuming;      /* a copy's first turn has yet to reset what the copy must not keep */
static __wasi_timestamp_t monotonic_floor;

/* The entry the linker names for a reactor; this file defines it in place of wasi-libc's start
 * file, whose _initialize traps when it runs a second time over the same memory. */
void _initialize(void);
__attribute__((export_name("_initialize"))) void _initialize(void)
{
    if (ctors_ran)
        return;
    ctors_ran = 1;
    __wasm_call_ctors();
}

/* The instance's arguments from WASI, kept for the life of the instance. */
static char **wasi_argv(int *argc)
{
    __wasi_size_t n = 0, size = 0;
    *argc = 0;
    if (__wasi_args_sizes_get(&n, &size) != 0)
        return NULL;
    char **argv = (char **)calloc(n + 1, sizeof(char *));
    char *buf = (char *)malloc(size ? size : 1);
    if (argv == NULL || buf == NULL || __wasi_args_get((uint8_t **)argv, (uint8_t *)buf) != 0) {
        free(argv);
        free(buf);
        return NULL;
    }
    *argc = (int)n;
    return argv;
}

static JSValue js_session_exit(JSContext *c, JSValueConst this_val, int argc, JSValueConst *argv)
{
    (void)this_val;
    int32_t code = 0;
    if (argc >= 1)
        JS_ToInt32(c, &code, argv[0]);
    wasiverse_js_exit_requested = 1;
    exit_status = code & 0xff;
    /* An error no catch or finally can stop, which unwinds the turn to this file. */
    JSValue err = JS_NewError(c);
    JS_SetPropertyStr(c, err, "message", JS_NewString(c, "process.exit"));
    JS_SetUncatchableError(c, err);
    return JS_Throw(c, err);
}

static JSValue js_eval_turn(JSContext *c, JSValueConst this_val, int argc, JSValueConst *argv)
{
    (void)this_val;
    if (argc < 2)
        return JS_ThrowTypeError(c, "__eval_turn expects (code, filename)");
    size_t len = 0;
    const char *code = JS_ToCStringLen(c, &len, argv[0]);
    const char *fname = JS_ToCString(c, argv[1]);
    JSValue res = JS_EXCEPTION;
    if (code && fname)
        res = JS_Eval(c, code, len, fname,
                      JS_EVAL_TYPE_GLOBAL | JS_EVAL_FLAG_ASYNC | JS_EVAL_FLAG_BACKTRACE_BARRIER);
    if (code)
        JS_FreeCString(c, code);
    if (fname)
        JS_FreeCString(c, fname);
    return res;
}

static JSValue js_print_error(JSContext *c, JSValueConst this_val, int argc, JSValueConst *argv)
{
    (void)this_val;
    if (argc >= 1)
        wasiverse_js_print_value_error(c, argv[0]);
    return JS_UNDEFINED;
}

/* Once process.exit has been called in a turn, no more JavaScript of the turn runs: the engine
 * asks this between instructions and stops the code at once. */
static int interrupt_after_exit(JSContext *c, void *opaque)
{
    (void)c;
    (void)opaque;
    return wasiverse_js_exit_requested;
}

static int start_runtime(void)
{
    int argc = 0;
    char **argv = wasi_argv(&argc);
    if (wasiverse_js_start(&rt, &ctx, argc, argv) != 0)
        return -1;
    JS_SetInterruptHandler(rt, interrupt_after_exit, NULL);
    JSValue global = JS_GetGlobalObject(ctx);
    JS_SetPropertyStr(ctx, global, "__proc_exit", JS_NewCFunction(ctx, js_session_exit, "__proc_exit", 1));
    JS_SetPropertyStr(ctx, global, "__eval_turn", JS_NewCFunction(ctx, js_eval_turn, "__eval_turn", 2));
    JS_SetPropertyStr(ctx, global, "__print_error", JS_NewCFunction(ctx, js_print_error, "__print_error", 1));
    JS_SetPropertyStr(ctx, global, "__wasiverse_session", JS_TRUE);
    JS_FreeValue(ctx, global);
    return 0;
}

/* Calls the bootstrap's function `name` with one argument. Returns its result, or JS_EXCEPTION. */
static JSValue call_global(const char *name, JSValue arg)
{
    JSValue global = JS_GetGlobalObject(ctx);
    JSValue fn = JS_GetPropertyStr(ctx, global, name);
    JS_FreeValue(ctx, global);
    JSValue res = JS_IsFunction(ctx, fn) ? JS_Call(ctx, fn, JS_UNDEFINED, 1, &arg)
                                         : JS_ThrowReferenceError(ctx, "%s is missing", name);
    JS_FreeValue(ctx, fn);
    return res;
}

/* An exception from the turn's own code: a session's exit, or an error printed as a run prints
 * it. Returns the turn's status. */
static int failed(void)
{
    if (wasiverse_js_exit_requested) {
        JS_FreeValue(ctx, JS_GetException(ctx));
        return QUIT + exit_status;
    }
    wasiverse_js_print_exception(ctx);
    return 1;
}

/* An exception a job or a timer threw: printed, unless it is the turn's exit. Returns 1 for an
 * error that was printed. */
static int job_failed(JSContext *c)
{
    JSValue exc = JS_GetException(c);
    int printed = !wasiverse_js_exit_requested;
    if (printed)
        wasiverse_js_print_value_error(c, exc);
    JS_FreeValue(c, exc);
    return printed;
}

/* Runs every pending job, then each timer in the order it falls due, until none is left or the
 * turn called process.exit. A job or a timer that throws is printed and the rest still run, as
 * Node's prompt goes on. Returns how many threw. */
static int session_drain(void)
{
    int errors = 0;
    JSValue global = JS_GetGlobalObject(ctx);
    JSValue step = JS_GetPropertyStr(ctx, global, "__step_timers");
    JS_FreeValue(ctx, global);
    while (!wasiverse_js_exit_requested) {
        JSContext *pctx = NULL;
        int ran = JS_ExecutePendingJob(rt, &pctx);
        if (ran < 0) {
            errors += job_failed(pctx != NULL ? pctx : ctx);
            continue;
        }
        if (ran > 0)
            continue;
        if (!JS_IsFunction(ctx, step))
            break;
        JSValue more = JS_Call(ctx, step, JS_UNDEFINED, 0, NULL);
        if (JS_IsException(more)) {
            errors += job_failed(ctx);
            continue;
        }
        int again = JS_ToBool(ctx, more);
        JS_FreeValue(ctx, more);
        if (!again)
            break;
    }
    JS_FreeValue(ctx, step);
    return errors;
}

/* The number the bootstrap's function `name` returns, or -1 when it throws or is missing. */
static int32_t global_count(const char *name)
{
    JSValue global = JS_GetGlobalObject(ctx);
    JSValue fn = JS_GetPropertyStr(ctx, global, name);
    JS_FreeValue(ctx, global);
    JSValue res = JS_IsFunction(ctx, fn) ? JS_Call(ctx, fn, JS_UNDEFINED, 0, NULL) : JS_EXCEPTION;
    JS_FreeValue(ctx, fn);
    int32_t n = -1;
    if (JS_IsException(res)) {
        JS_FreeValue(ctx, JS_GetException(ctx));
        return -1;
    }
    if (JS_ToInt32(ctx, &n, res) != 0)
        n = -1;
    JS_FreeValue(ctx, res);
    return n;
}

/* The turn's code, run: its status, or QUIT plus the status that ends the session. */
static int run_turn(const char *code, size_t len)
{
    JSValue source = JS_NewStringLen(ctx, code, len);
    if (JS_IsException(source))
        return failed();
    JSValue state = call_global("__wasiverse_turn_begin", source);
    JS_FreeValue(ctx, source);
    if (JS_IsException(state))
        return failed();
    int errors = session_drain();
    if (wasiverse_js_exit_requested) {
        JS_FreeValue(ctx, state);
        wasiverse_js_take_rejections(ctx, 0);
        return QUIT + exit_status;
    }
    JSValue end = call_global("__wasiverse_turn_end", state);
    JS_FreeValue(ctx, state);
    if (JS_IsException(end))
        return failed();
    int32_t status = 0;
    if (JS_IsNumber(end))
        JS_ToInt32(ctx, &status, end);
    JS_FreeValue(ctx, end);
    if (status >= QUIT) {
        wasiverse_js_take_rejections(ctx, 0);
        return status;
    }
    if (errors != 0 && status == 0)
        status = 1;
    if (wasiverse_js_take_rejections(ctx, 1) > 0 && status == 0)
        status = 1;
    int32_t code_set = wasiverse_js_exit_code(ctx);
    if (code_set != 0)
        status = code_set;
    return status & 0xff;
}

/* What an instance started from a snapshot must not keep from the instance the snapshot was
 * taken in, before its first turn reads anything: the clock lifted to the snapshot's last
 * reading, the preopened folders and the environment read from this instance, and the working
 * directory entered again. The program's own state, its arguments, random numbers, and clock
 * origin, is reset once the directory is entered (__wasiverse_resume). */
static void resume_if_restored(void)
{
    if (!checkpointing)
        return;
    checkpointing = 0;
    __wasi_timestamp_t now = 0;
    if (__wasi_clock_time_get(__WASI_CLOCKID_MONOTONIC, 1, &now) != __WASI_ERRNO_SUCCESS)
        now = monotonic_floor;
    wasiverse_js_monotonic_offset = monotonic_floor > now ? monotonic_floor - now : 0;
    __wasilibc_reset_preopens();
    __wasilibc_deinitialize_environ();
    __wasilibc_initialize_environ();
    if (strcmp(__wasilibc_cwd, "/") != 0) {
        char *root = strdup("/");
        if (root != NULL) {
            free(__wasilibc_cwd);
            __wasilibc_cwd = root;
        }
    }
    entered_dir = 0;
    resuming = 1;
}

static int resume_program(void)
{
    int argc = 0;
    char **argv = wasi_argv(&argc);
    JSValue list = JS_NewArray(ctx);
    for (int i = 0; i < argc; i++)
        JS_SetPropertyUint32(ctx, list, (uint32_t)i, JS_NewString(ctx, argv[i] ? argv[i] : ""));
    JSValue done = call_global("__wasiverse_resume", list);
    JS_FreeValue(ctx, list);
    if (JS_IsException(done)) {
        wasiverse_js_print_exception(ctx);
        return -1;
    }
    JS_FreeValue(ctx, done);
    return 0;
}

__attribute__((export_name("turn"))) int32_t wasiverse_js_turn(int32_t ptr, int32_t len);
__attribute__((export_name("turn"))) int32_t wasiverse_js_turn(int32_t ptr, int32_t len)
{
    char *code = (char *)(uintptr_t)(uint32_t)ptr;
    if (in_turn || shut || len < 0) {
        free(code);
        return -1;
    }
    resume_if_restored();
    in_turn = 1;
    int status = 0;
    if (!entered_dir) {
        entered_dir = 1;
        if (wasiverse_start_dir_status() != 0) {
            status = QUIT + 125;
            goto done;
        }
    }
    if (rt == NULL && start_runtime() != 0) {
        status = QUIT + 1;
        goto done;
    }
    if (resuming) {
        resuming = 0;
        if (resume_program() != 0) {
            status = QUIT + 1;
            goto done;
        }
    }
    if (code == NULL && len > 0) {
        JS_ThrowOutOfMemory(ctx);
        status = failed();
        goto done;
    }
    status = run_turn(code != NULL ? code : "", (size_t)len);
done:
    free(code);
    if (status >= QUIT)
        quit_status = status - QUIT;
    turned = 1;
    in_turn = 0;
    fflush(stdout);
    fflush(stderr);
    return status;
}

/* The session's end: the process's 'exit' handlers with the status the session quit with, or 0.
 * A session closed before any turn ends too: a snapshot's copy is resumed as its first turn would
 * resume it, its working directory entered, so the handlers its code registered run in this
 * session's own state. Returns 0, or 1 when a handler threw; 0 with no runtime yet, which has
 * nothing to end; -1 when no handler ran: during a turn, a second time, and when a copy's working
 * directory or resume failed. */
__attribute__((export_name("shutdown"))) int32_t wasiverse_js_shutdown(void);
__attribute__((export_name("shutdown"))) int32_t wasiverse_js_shutdown(void)
{
    if (in_turn || shut)
        return -1;
    resume_if_restored();
    shut = 1;
    int rc = 0;
    if (resuming) {
        resuming = 0;
        entered_dir = 1;
        if (wasiverse_start_dir_status() != 0 || resume_program() != 0) {
            fflush(stdout);
            fflush(stderr);
            return -1;
        }
    }
    if (ctx != NULL) {
        wasiverse_js_exit_requested = 0;
        rc = wasiverse_js_emit_exit(ctx, quit_status);
    }
    fflush(stdout);
    fflush(stderr);
    return rc;
}

extern unsigned char __stack_low;

/* Zero the stack below the current frame: dead bytes from earlier calls would otherwise land in
 * the snapshot. */
__attribute__((noinline)) static void clear_unused_stack(void)
{
    volatile unsigned char here = 0;
    unsigned char *low = &__stack_low;
    unsigned char *top = (unsigned char *)&here - 256;
    if (top > low)
        memset(low, 0, (size_t)(top - low));
}

/* checkpoint(1) records the clock's reading as the floor a copy's clock starts from, zeroes the
 * dead stack, and marks the instance, a mark its copies keep; checkpoint(0) clears the mark in
 * the live instance, which goes on unchanged. Returns 0, or -1 for a refusal, which changes
 * nothing: checkpoint(1) before a turn returned, during a turn, after the shutdown, while
 * marked, and while a job or a timer is pending, which every copy would otherwise run;
 * checkpoint(0) unless marked; any other argument. */
__attribute__((export_name("checkpoint"))) int32_t wasiverse_js_checkpoint(int32_t enter);
__attribute__((export_name("checkpoint"))) int32_t wasiverse_js_checkpoint(int32_t enter)
{
    if (enter == 1) {
        if (!turned || in_turn || shut || checkpointing || resuming || rt == NULL)
            return -1;
        if (JS_IsJobPending(rt) || global_count("__wasiverse_pending_timers") != 0)
            return -1;
        __wasi_timestamp_t now = 0;
        if (__wasi_clock_time_get(__WASI_CLOCKID_MONOTONIC, 1, &now) != __WASI_ERRNO_SUCCESS)
            return -1;
        monotonic_floor = now + wasiverse_js_monotonic_offset;
        checkpointing = 1;
        clear_unused_stack();
        return 0;
    }
    if (enter == 0 && checkpointing) {
        checkpointing = 0;
        return 0;
    }
    return -1;
}
