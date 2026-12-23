/* Wasiverse JS/TS sandbox host over QuickJS-ng 0.18.0 + OXC + SQLite 3.54.1. */
#include "quickjs.h"
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wasi/api.h>
#include <wasi/libc-environ.h>
#include <wasi/libc.h>

/* wasi-libc's working directory, whose meaning is that of its chdir.c and getcwd.c. */
extern char *__wasilibc_cwd;

extern void wasiverse_register_host_door(JSContext *ctx, JSValue global);
extern void wasiverse_register_sqlite(JSContext *ctx, JSValue global);
extern void wasiverse_register_wasi_io(JSContext *ctx, JSValue global);
extern void wasiverse_register_text(JSContext *ctx, JSValue global);

/* Rust staticlib exports (guests/js/src/lib.rs) */
extern void wasiverse_js_free(uint8_t *ptr, size_t len);
extern int32_t wasiverse_js_transpile_ts(const uint8_t *src, size_t src_len,
                                         const uint8_t *fname, size_t fname_len,
                                         uint8_t **out_ptr, size_t *out_len);
extern int32_t wasiverse_js_parse_toml(const uint8_t *src, size_t src_len,
                                       uint8_t **out_ptr, size_t *out_len);
extern int32_t wasiverse_js_parse_yaml(const uint8_t *src, size_t src_len,
                                       uint8_t **out_ptr, size_t *out_len);
extern int32_t wasiverse_js_zlib(int32_t mode, const uint8_t *data, size_t data_len,
                                 uint8_t **out_ptr, size_t *out_len);
extern int32_t wasiverse_js_hash(int32_t alg, const uint8_t *key, size_t key_len,
                                 const uint8_t *data, size_t data_len,
                                 uint8_t **out_ptr, size_t *out_len);
extern int32_t wasiverse_js_glob_match(const uint8_t *pat, size_t pat_len,
                                       const uint8_t *text, size_t text_len);
extern int32_t wasiverse_js_semver(int32_t op, const uint8_t *a, size_t a_len,
                                   const uint8_t *b, size_t b_len);

extern const uint8_t wasiverse_bootstrap_js[];
extern const size_t wasiverse_bootstrap_js_len;

static int extract_bytes(JSContext *ctx, JSValueConst val, const uint8_t **ptr, size_t *len,
                         const char **cstr_out) {
    *cstr_out = NULL;
    size_t offset = 0, byte_len = 0, bpe = 0;
    JSValue ab = JS_GetTypedArrayBuffer(ctx, val, &offset, &byte_len, &bpe);
    if (!JS_IsException(ab)) {
        size_t ab_size = 0;
        uint8_t *ab_ptr = JS_GetArrayBuffer(ctx, &ab_size, ab);
        JS_FreeValue(ctx, ab);
        if (!ab_ptr) return -1;
        *ptr = ab_ptr + offset;
        *len = byte_len;
        return 0;
    }
    JS_FreeValue(ctx, JS_GetException(ctx));
    const char *s = JS_ToCStringLen(ctx, len, val);
    if (!s) return -1;
    *ptr = (const uint8_t *)s;
    *cstr_out = s;
    return 0;
}

static JSValue js_oxc_transpile(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    if (argc < 1) return JS_ThrowTypeError(ctx, "source required");
    size_t slen = 0, flen = 0;
    const char *src = JS_ToCStringLen(ctx, &slen, argv[0]);
    if (!src) return JS_EXCEPTION;
    const char *fname = argc >= 2 ? JS_ToCStringLen(ctx, &flen, argv[1]) : NULL;
    const char *eff_name = fname ? fname : "input.ts";
    if (!fname) flen = strlen(eff_name);
    uint8_t *out_ptr = NULL;
    size_t out_len = 0;
    int32_t rc = wasiverse_js_transpile_ts((const uint8_t *)src, slen,
                                           (const uint8_t *)eff_name, flen,
                                           &out_ptr, &out_len);
    JS_FreeCString(ctx, src);
    if (fname) JS_FreeCString(ctx, fname);
    if (rc != 0) {
        JSValue err = JS_ThrowSyntaxError(ctx, "%.*s", (int)out_len,
                                          out_ptr ? (const char *)out_ptr : "transpile failed");
        if (out_ptr) wasiverse_js_free(out_ptr, out_len);
        return err;
    }
    JSValue s = JS_NewStringLen(ctx, out_ptr ? (const char *)out_ptr : "", out_len);
    if (out_ptr) wasiverse_js_free(out_ptr, out_len);
    return s;
}

static JSValue js_parse_toml(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    if (argc < 1) return JS_ThrowTypeError(ctx, "TOML input required");
    size_t slen = 0;
    const char *src = JS_ToCStringLen(ctx, &slen, argv[0]);
    if (!src) return JS_EXCEPTION;
    uint8_t *out_ptr = NULL;
    size_t out_len = 0;
    int32_t rc = wasiverse_js_parse_toml((const uint8_t *)src, slen, &out_ptr, &out_len);
    JS_FreeCString(ctx, src);
    if (rc != 0) {
        JSValue err = JS_ThrowSyntaxError(ctx, "%.*s", (int)out_len,
                                          out_ptr ? (const char *)out_ptr : "invalid TOML");
        if (out_ptr) wasiverse_js_free(out_ptr, out_len);
        return err;
    }
    JSValue s = JS_NewStringLen(ctx, out_ptr ? (const char *)out_ptr : "{}", out_len);
    if (out_ptr) wasiverse_js_free(out_ptr, out_len);
    return s;
}

static JSValue js_parse_yaml(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    if (argc < 1) return JS_ThrowTypeError(ctx, "YAML input required");
    size_t slen = 0;
    const char *src = JS_ToCStringLen(ctx, &slen, argv[0]);
    if (!src) return JS_EXCEPTION;
    uint8_t *out_ptr = NULL;
    size_t out_len = 0;
    int32_t rc = wasiverse_js_parse_yaml((const uint8_t *)src, slen, &out_ptr, &out_len);
    JS_FreeCString(ctx, src);
    if (rc != 0) {
        JSValue err = JS_ThrowSyntaxError(ctx, "%.*s", (int)out_len,
                                          out_ptr ? (const char *)out_ptr : "invalid YAML");
        if (out_ptr) wasiverse_js_free(out_ptr, out_len);
        return err;
    }
    JSValue s = JS_NewStringLen(ctx, out_ptr ? (const char *)out_ptr : "null", out_len);
    if (out_ptr) wasiverse_js_free(out_ptr, out_len);
    return s;
}

static JSValue js_zlib_op(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    int32_t mode = 0;
    if (argc < 2 || JS_ToInt32(ctx, &mode, argv[0]) != 0) {
        return JS_ThrowTypeError(ctx, "zlib expects (mode, data)");
    }
    const uint8_t *ptr = NULL;
    size_t len = 0;
    const char *cstr = NULL;
    if (extract_bytes(ctx, argv[1], &ptr, &len, &cstr) != 0) {
        return JS_ThrowTypeError(ctx, "invalid data buffer");
    }
    uint8_t *out_ptr = NULL;
    size_t out_len = 0;
    int32_t rc = wasiverse_js_zlib(mode, ptr, len, &out_ptr, &out_len);
    if (cstr) JS_FreeCString(ctx, cstr);
    if (rc != 0) {
        JSValue err = JS_ThrowPlainError(ctx, "%.*s", (int)out_len,
                                    out_ptr ? (const char *)out_ptr : "zlib error");
        if (out_ptr) wasiverse_js_free(out_ptr, out_len);
        return err;
    }
    JSValue arr = JS_NewUint8ArrayCopy(ctx, out_ptr ? out_ptr : (const uint8_t *)"", out_len);
    if (out_ptr) wasiverse_js_free(out_ptr, out_len);
    return arr;
}

static JSValue js_crypto_hash(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    int32_t alg = 0;
    if (argc < 3 || JS_ToInt32(ctx, &alg, argv[0]) != 0) {
        return JS_ThrowTypeError(ctx, "hash expects (alg, key, data)");
    }
    const uint8_t *kptr = (const uint8_t *)"";
    size_t klen = 0;
    const char *kcstr = NULL;
    if (!JS_IsNull(argv[1]) && !JS_IsUndefined(argv[1])) {
        if (extract_bytes(ctx, argv[1], &kptr, &klen, &kcstr) != 0) {
            return JS_ThrowTypeError(ctx, "invalid key buffer");
        }
    }
    const uint8_t *dptr = NULL;
    size_t dlen = 0;
    const char *dcstr = NULL;
    if (extract_bytes(ctx, argv[2], &dptr, &dlen, &dcstr) != 0) {
        if (kcstr) JS_FreeCString(ctx, kcstr);
        return JS_ThrowTypeError(ctx, "invalid data buffer");
    }
    uint8_t *out_ptr = NULL;
    size_t out_len = 0;
    int32_t rc = wasiverse_js_hash(alg, kptr, klen, dptr, dlen, &out_ptr, &out_len);
    if (kcstr) JS_FreeCString(ctx, kcstr);
    if (dcstr) JS_FreeCString(ctx, dcstr);
    if (rc != 0) {
        JSValue err = JS_ThrowPlainError(ctx, "crypto hash error");
        if (out_ptr) wasiverse_js_free(out_ptr, out_len);
        return err;
    }
    JSValue arr = JS_NewUint8ArrayCopy(ctx, out_ptr ? out_ptr : (const uint8_t *)"", out_len);
    if (out_ptr) wasiverse_js_free(out_ptr, out_len);
    return arr;
}

static JSValue js_glob_match(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    if (argc < 2) return JS_FALSE;
    size_t plen = 0, tlen = 0;
    const char *pat = JS_ToCStringLen(ctx, &plen, argv[0]);
    const char *txt = JS_ToCStringLen(ctx, &tlen, argv[1]);
    if (!pat || !txt) {
        if (pat) JS_FreeCString(ctx, pat);
        if (txt) JS_FreeCString(ctx, txt);
        return JS_EXCEPTION;
    }
    int32_t rc = wasiverse_js_glob_match((const uint8_t *)pat, plen, (const uint8_t *)txt, tlen);
    JS_FreeCString(ctx, pat);
    JS_FreeCString(ctx, txt);
    return JS_NewBool(ctx, rc != 0);
}

static JSValue js_semver(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    int32_t op = 0;
    if (argc < 3 || JS_ToInt32(ctx, &op, argv[0]) != 0) return JS_ThrowTypeError(ctx, "semver args");
    size_t alen = 0, blen = 0;
    const char *a = JS_ToCStringLen(ctx, &alen, argv[1]);
    const char *b = JS_ToCStringLen(ctx, &blen, argv[2]);
    if (!a || !b) {
        if (a) JS_FreeCString(ctx, a);
        if (b) JS_FreeCString(ctx, b);
        return JS_EXCEPTION;
    }
    int32_t rc = wasiverse_js_semver(op, (const uint8_t *)a, alen, (const uint8_t *)b, blen);
    JS_FreeCString(ctx, a);
    JS_FreeCString(ctx, b);
    return JS_NewInt32(ctx, rc);
}

/* The state Math.random draws from. A new seed replaces it in place, so a reference to Math.random
 * kept before a snapshot draws from the new seed too. */
static uint32_t random_state[4];

static uint32_t rotl32(uint32_t x, int k) { return (x << k) | (x >> (32 - k)); }

/* Math.random, one draw of xoshiro128** of 32 bits. */
static JSValue js_math_random(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)ctx;
    (void)this_val;
    (void)argc;
    (void)argv;
    uint32_t *s = random_state;
    uint32_t result = rotl32(s[1] * 5u, 7) * 9u;
    uint32_t t = s[1] << 9;
    s[2] ^= s[0];
    s[3] ^= s[1];
    s[1] ^= s[2];
    s[0] ^= s[3];
    s[2] ^= t;
    s[3] = rotl32(s[3], 11);
    return JS_NewFloat64(ctx, (double)result / 4294967296.0);
}

/* Seeds Math.random from the run's own source of random bytes, so a run with a seed of its own is
 * the same each time. A state of all zeros would stay there, so no word of the seed is zero. */
static JSValue js_seed_math_random(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    (void)argc;
    (void)argv;
    static const uint32_t IN_PLACE_OF_ZERO[4] = {0x9e3779b9u, 0x243f6a88u, 0xb7e15162u, 0x6a09e667u};
    uint32_t seed[4];
    __wasi_errno_t err = __wasi_random_get((uint8_t *)seed, sizeof seed);
    if (err != __WASI_ERRNO_SUCCESS)
        return JS_ThrowPlainError(ctx, "WASI random_get failed (%d)", (int)err);
    for (int i = 0; i < 4; i++) random_state[i] = seed[i] ? seed[i] : IN_PLACE_OF_ZERO[i];
    return JS_UNDEFINED;
}

/* Set while a module's text is compiled, and what it imports with it. What a static import asks
 * for and the program does not know is then an error of its syntax. */
static int compiling;

static JSValue compile_module(JSContext *ctx, const char *code, size_t len, const char *name) {
    int outer = compiling;
    compiling = 1;
    JSValue module = JS_Eval(ctx, code, len, name, JS_EVAL_TYPE_MODULE | JS_EVAL_FLAG_COMPILE_ONLY);
    compiling = outer;
    return module;
}

static JSValue js_eval_module(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    if (argc < 2) return JS_ThrowTypeError(ctx, "evalModule expects (code, filename)");
    size_t clen = 0;
    const char *code = JS_ToCStringLen(ctx, &clen, argv[0]);
    const char *fname = JS_ToCString(ctx, argv[1]);
    if (!code || !fname) {
        if (code) JS_FreeCString(ctx, code);
        if (fname) JS_FreeCString(ctx, fname);
        return JS_EXCEPTION;
    }
    JSValue res;
    if (argc >= 3 && JS_ToBool(ctx, argv[2]) == 0) {
        res = JS_Eval(ctx, code, clen, fname, JS_EVAL_TYPE_GLOBAL);
    } else {
        res = compile_module(ctx, code, clen, fname);
        if (!JS_IsException(res)) res = JS_EvalFunction(ctx, res);
    }
    JS_FreeCString(ctx, code);
    JS_FreeCString(ctx, fname);
    return res;
}

static char *wasiverse_module_normalize(JSContext *ctx, const char *base_name,
                                        const char *name, void *opaque) {
    (void)opaque;
    JSValue global = JS_GetGlobalObject(ctx);
    JSValue fn = JS_GetPropertyStr(ctx, global, "__resolve_module_specifier");
    JS_FreeValue(ctx, global);
    if (!JS_IsFunction(ctx, fn)) {
        JS_FreeValue(ctx, fn);
        return js_strdup(ctx, name);
    }
    JSValue args[2] = { JS_NewString(ctx, base_name ? base_name : ""), JS_NewString(ctx, name) };
    JSValue ret = JS_Call(ctx, fn, JS_UNDEFINED, 2, args);
    JS_FreeValue(ctx, args[0]);
    JS_FreeValue(ctx, args[1]);
    JS_FreeValue(ctx, fn);
    if (JS_IsException(ret)) return NULL;
    const char *s = JS_ToCString(ctx, ret);
    JS_FreeValue(ctx, ret);
    if (!s) return NULL;
    char *copy = js_strdup(ctx, s);
    JS_FreeCString(ctx, s);
    return copy;
}

/* A static import's fault is a SyntaxError of its module, and an import() call's a TypeError. */
static void throw_import_error(JSContext *ctx, const char *format, const char *named) {
    char message[256];
    snprintf(message, sizeof message, format, named);
    if (compiling)
        JS_ThrowSyntaxError(ctx, "%s", message);
    else
        JS_ThrowTypeError(ctx, "%s", message);
}

/* The attributes an import gives, checked as the code is parsed or the import() is called: the one
 * key is `type`, and its value names a kind of module this program reads. Any other is refused, so
 * a file is never read as something other than what the import asked for. */
static int wasiverse_module_check_attributes(JSContext *ctx, void *opaque, JSValueConst attributes) {
    (void)opaque;
    static const char *const TYPES[] = {"json", "text", "bytes"};
    JSPropertyEnum *keys = NULL;
    uint32_t count = 0;
    if (JS_GetOwnPropertyNames(ctx, &keys, &count, attributes, JS_GPN_ENUM_ONLY | JS_GPN_STRING_MASK))
        return -1;
    int ret = 0;
    for (uint32_t i = 0; i < count && ret == 0; i++) {
        const char *key = JS_AtomToCString(ctx, keys[i].atom);
        JSValue held = JS_GetProperty(ctx, attributes, keys[i].atom);
        const char *value = JS_IsException(held) ? NULL : JS_ToCString(ctx, held);
        JS_FreeValue(ctx, held);
        if (!key || !value) {
            ret = -1;
        } else if (strcmp(key, "type") != 0) {
            throw_import_error(ctx, "import attribute '%s' is not supported", key);
            ret = -1;
        } else {
            size_t t = 0;
            while (t < sizeof TYPES / sizeof *TYPES && strcmp(value, TYPES[t]) != 0) t++;
            if (t == sizeof TYPES / sizeof *TYPES) {
                throw_import_error(ctx, "import type '%s' is not supported: the types are json, text, and bytes",
                                   value);
                ret = -1;
            }
        }
        if (key) JS_FreeCString(ctx, key);
        if (value) JS_FreeCString(ctx, value);
    }
    JS_FreePropertyEnum(ctx, keys, count);
    return ret;
}

static int wasiverse_data_module_init(JSContext *ctx, JSModuleDef *m) {
    return JS_SetModuleExport(ctx, m, "default", JS_GetModulePrivateValue(ctx, m));
}

/* A module whose one export, `default`, is the `value` of `data`, the loader's answer for a file
 * read as JSON, text, or bytes. The bytes are the module's own and no code can change them. */
static JSModuleDef *wasiverse_data_module(JSContext *ctx, const char *module_name, JSValueConst data) {
    JSValue value = JS_GetPropertyStr(ctx, data, "value");
    if (JS_IsException(value)) return NULL;
    if (JS_GetTypedArrayType(value) == JS_TYPED_ARRAY_UINT8) {
        JSValue buffer = JS_GetTypedArrayBuffer(ctx, value, NULL, NULL, NULL);
        JS_SetImmutableArrayBuffer(buffer, true);
        JS_FreeValue(ctx, buffer);
    }
    JSModuleDef *m = JS_NewCModule(ctx, module_name, wasiverse_data_module_init);
    if (!m) {
        JS_FreeValue(ctx, value);
        return NULL;
    }
    JS_AddModuleExport(ctx, m, "default");
    JS_SetModulePrivateValue(ctx, m, value);
    return m;
}

/* The program's own loader is asked for the file as the type the import names, or as "" when it
 * names none. It answers with a module's source text, or with an object that holds data. */
static JSModuleDef *wasiverse_module_loader(JSContext *ctx, const char *module_name, void *opaque,
                                            JSValueConst attributes) {
    (void)opaque;
    JSValue global = JS_GetGlobalObject(ctx);
    JSValue fn = JS_GetPropertyStr(ctx, global, "__load_module_source");
    JS_FreeValue(ctx, global);
    if (!JS_IsFunction(ctx, fn)) {
        JS_FreeValue(ctx, fn);
        JS_ThrowReferenceError(ctx, "module loader unavailable for '%s'", module_name);
        return NULL;
    }
    JSValue type = JS_IsObject(attributes) ? JS_GetPropertyStr(ctx, attributes, "type") : JS_UNDEFINED;
    if (JS_IsUndefined(type)) type = JS_NewString(ctx, "");
    JSValue args[2] = {JS_NewString(ctx, module_name), type};
    JSValue src_val = JS_Call(ctx, fn, JS_UNDEFINED, 2, args);
    JS_FreeValue(ctx, args[0]);
    JS_FreeValue(ctx, args[1]);
    JS_FreeValue(ctx, fn);
    if (JS_IsException(src_val)) return NULL;
    if (JS_IsObject(src_val)) {
        JSModuleDef *data = wasiverse_data_module(ctx, module_name, src_val);
        JS_FreeValue(ctx, src_val);
        return data;
    }
    size_t len = 0;
    const char *src = JS_ToCStringLen(ctx, &len, src_val);
    JS_FreeValue(ctx, src_val);
    if (!src) return NULL;
    JSValue func_val = compile_module(ctx, src, len, module_name);
    JS_FreeCString(ctx, src);
    if (JS_IsException(func_val)) return NULL;
    JSModuleDef *m = (JSModuleDef *)JS_VALUE_GET_PTR(func_val);
    JS_FreeValue(ctx, func_val);
    return m;
}

void wasiverse_js_print_value_error(JSContext *ctx, JSValueConst exc) {
    const char *msg = JS_ToCString(ctx, exc);
    if (msg) {
        fprintf(stderr, "%s\n", msg);
        JS_FreeCString(ctx, msg);
    }
    if (JS_IsObject(exc)) {
        JSValue stack = JS_GetPropertyStr(ctx, exc, "stack");
        if (!JS_IsUndefined(stack) && !JS_IsNull(stack)) {
            const char *st = JS_ToCString(ctx, stack);
            if (st && *st) {
                fprintf(stderr, "%s\n", st);
                JS_FreeCString(ctx, st);
            }
        }
        JS_FreeValue(ctx, stack);
    }
}

void wasiverse_js_print_exception(JSContext *ctx) {
    JSValue exc = JS_GetException(ctx);
    wasiverse_js_print_value_error(ctx, exc);
    JS_FreeValue(ctx, exc);
}

/* One rejected promise no handler has taken yet, and its reason's text. */
typedef struct {
    JSValue promise;
    char *msg;
} Rejection;

/* The promise rejections no handler has taken yet, each with its promise, so a handler added
 * later takes back that one alone. A run reports them at its end; a session's turn at the end of
 * each turn, and then forgets them. */
typedef struct {
    Rejection *items;
    int count;
    int cap;
} RejectionState;

static RejectionState rejections = {NULL, 0, 0};

/* Set when process.exit is called in a session's turn: the program's own exit function throws an
 * error no JavaScript can catch, to unwind the turn, and the turn ends with this status. A run
 * never sets it, since there process.exit ends the process. */
int wasiverse_js_exit_requested = 0;

static void wasiverse_promise_rejection_tracker(JSContext *ctx, JSValueConst promise,
                                                JSValueConst reason, bool is_handled,
                                                void *opaque) {
    RejectionState *st = (RejectionState *)opaque;
    if (!st) return;
    void *key = JS_VALUE_GET_PTR(promise);
    if (is_handled) {
        for (int i = 0; i < st->count; i++) {
            if (JS_VALUE_GET_PTR(st->items[i].promise) == key) {
                JS_FreeValue(ctx, st->items[i].promise);
                free(st->items[i].msg);
                st->items[i] = st->items[st->count - 1];
                st->count--;
                break;
            }
        }
        return;
    }
    if (st->count == st->cap) {
        int cap = st->cap ? st->cap * 2 : 8;
        Rejection *grown = realloc(st->items, (size_t)cap * sizeof(Rejection));
        if (grown == NULL) return;
        st->items = grown;
        st->cap = cap;
    }
    const char *msg = JS_ToCString(ctx, reason);
    if (msg == NULL) JS_FreeValue(ctx, JS_GetException(ctx));
    st->items[st->count].promise = JS_DupValue(ctx, promise);
    st->items[st->count].msg = msg ? strdup(msg) : NULL;
    st->count++;
    if (msg) JS_FreeCString(ctx, msg);
}

/* Runs every pending job, then each timer in the order it falls due, until none is left. Returns
 * 0, or 1 when a job or a timer threw: the error is printed, unless it is a session's exit. */
int wasiverse_js_drain(JSRuntime *rt, JSContext *ctx) {
    JSValue global = JS_GetGlobalObject(ctx);
    JSValue step_timers = JS_GetPropertyStr(ctx, global, "__step_timers");
    JS_FreeValue(ctx, global);
    for (;;) {
        JSContext *pctx = NULL;
        int err = 0;
        while ((err = JS_ExecutePendingJob(rt, &pctx)) > 0) {
            /* drain microtasks */
        }
        if (err < 0) {
            if (wasiverse_js_exit_requested)
                JS_FreeValue(ctx, JS_GetException(pctx ? pctx : ctx));
            else
                wasiverse_js_print_exception(pctx ? pctx : ctx);
            JS_FreeValue(ctx, step_timers);
            return 1;
        }
        if (!JS_IsFunction(ctx, step_timers)) break;
        JSValue has_more = JS_Call(ctx, step_timers, JS_UNDEFINED, 0, NULL);
        if (JS_IsException(has_more)) {
            if (wasiverse_js_exit_requested)
                JS_FreeValue(ctx, JS_GetException(ctx));
            else
                wasiverse_js_print_exception(ctx);
            JS_FreeValue(ctx, step_timers);
            return 1;
        }
        int cont = JS_ToBool(ctx, has_more);
        JS_FreeValue(ctx, has_more);
        if (!cont) break;
    }
    JS_FreeValue(ctx, step_timers);
    return 0;
}

/* The rejections no handler took, reported as a run reports them at its end: the last one's
 * message on standard error when `report` is set. Returns how many there were, and forgets
 * them. */
int wasiverse_js_take_rejections(JSContext *ctx, int report) {
    int count = rejections.count;
    if (report && count > 0 && rejections.items[count - 1].msg)
        fprintf(stderr, "%s\n", rejections.items[count - 1].msg);
    for (int i = 0; i < count; i++) {
        JS_FreeValue(ctx, rejections.items[i].promise);
        free(rejections.items[i].msg);
    }
    rejections.count = 0;
    return count;
}

/* Set while the program is made, when its clock is the build machine's. */
static int making;

/* The C library's own reading of a clock. A program being made reads zero, so two builds of it are
 * the same bytes; a call reads its host's clock. */
__wasi_errno_t __real___wasi_clock_time_get(__wasi_clockid_t id, __wasi_timestamp_t precision,
                                            __wasi_timestamp_t *time);
__wasi_errno_t __wrap___wasi_clock_time_get(__wasi_clockid_t id, __wasi_timestamp_t precision,
                                            __wasi_timestamp_t *time);
__wasi_errno_t __wrap___wasi_clock_time_get(__wasi_clockid_t id, __wasi_timestamp_t precision,
                                            __wasi_timestamp_t *time) {
    if (making) {
        *time = 0;
        return __WASI_ERRNO_SUCCESS;
    }
    return __real___wasi_clock_time_get(id, precision, time);
}

extern unsigned char __stack_low;

/* Zero the stack below the current frame: dead bytes from earlier calls would otherwise land in
 * the program as it is made, and in a snapshot. */
__attribute__((noinline)) void wasiverse_js_clear_unused_stack(void) {
    volatile unsigned char here = 0;
    unsigned char *low = &__stack_low;
    unsigned char *top = (unsigned char *)&here - 256;
    if (top > low) memset(low, 0, (size_t)(top - low));
}

/* The instance's arguments from WASI, kept for the life of the instance. */
static char **wasi_argv(int *argc) {
    __wasi_size_t n = 0, size = 0;
    *argc = 0;
    if (__wasi_args_sizes_get(&n, &size) != 0) return NULL;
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

/* What an instance must not keep from the one its memory was made in, before anything of the
 * call is read: the preopened folders, the environment, and the working directory. */
void wasiverse_js_forget_host(void) {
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
}

/* The start of a call, once its working directory is entered: the bootstrap takes the call's own
 * arguments, environment, clock, and random numbers. `fresh` is 0 in a session started from a
 * snapshot, whose clock goes on. Returns 0, or -1 when it threw (printed). */
int wasiverse_js_resume(JSRuntime *rt, JSContext *ctx, int fresh) {
    JS_UpdateStackTop(rt);
    int argc = 0;
    char **argv = wasi_argv(&argc);
    JSValue list = JS_NewArray(ctx);
    for (int i = 0; i < argc; i++)
        JS_SetPropertyUint32(ctx, list, (uint32_t)i, JS_NewString(ctx, argv[i] ? argv[i] : ""));
    JSValue global = JS_GetGlobalObject(ctx);
    JSValue resume = JS_GetPropertyStr(ctx, global, "__wasiverse_resume");
    JS_FreeValue(ctx, global);
    JSValue args[2] = {list, JS_NewBool(ctx, fresh)};
    JSValue done = JS_Call(ctx, resume, JS_UNDEFINED, 2, args);
    JS_FreeValue(ctx, resume);
    JS_FreeValue(ctx, list);
    if (JS_IsException(done)) {
        wasiverse_js_print_exception(ctx);
        return -1;
    }
    JS_FreeValue(ctx, done);
    return 0;
}

/* A runtime and its context with the program's own functions and the bootstrap evaluated, with
 * nothing of any one call in it. The build runs it and keeps the memory it leaves, so a call
 * starts with it done. Returns 0, or 1 when the bootstrap threw (printed). */
static int make_runtime(JSRuntime **rt_out, JSContext **ctx_out) {
    JSRuntime *rt = JS_NewRuntime();
    *rt_out = rt;
    *ctx_out = NULL;
    if (!rt) {
        fputs("wasiverse-js: failed to allocate QuickJS runtime\n", stderr);
        return 1;
    }
    /* Bound JS C-stack recursion to <= 2 MiB (<= 8 MiB Wasm stack / 4) so stack overflows raise
     * catchable RangeError instead of trapping WebAssembly linear memory. */
    JS_SetMaxStackSize(rt, 2u * 1024u * 1024u);
    JS_SetModuleLoaderFunc2(rt, wasiverse_module_normalize, wasiverse_module_loader,
                            wasiverse_module_check_attributes, NULL);
    JS_SetHostPromiseRejectionTracker(rt, wasiverse_promise_rejection_tracker, &rejections);

    JSContext *ctx = JS_NewContext(rt);
    *ctx_out = ctx;
    if (!ctx) {
        return 1;
    }

    JSValue global = JS_GetGlobalObject(ctx);
    wasiverse_register_host_door(ctx, global);
    wasiverse_register_sqlite(ctx, global);
    wasiverse_register_wasi_io(ctx, global);
    wasiverse_register_text(ctx, global);

    JS_SetPropertyStr(ctx, global, "__oxc_transpile", JS_NewCFunction(ctx, js_oxc_transpile, "__oxc_transpile", 2));
    JS_SetPropertyStr(ctx, global, "__parse_toml", JS_NewCFunction(ctx, js_parse_toml, "__parse_toml", 1));
    JS_SetPropertyStr(ctx, global, "__parse_yaml", JS_NewCFunction(ctx, js_parse_yaml, "__parse_yaml", 1));
    JS_SetPropertyStr(ctx, global, "__zlib_op", JS_NewCFunction(ctx, js_zlib_op, "__zlib_op", 2));
    JS_SetPropertyStr(ctx, global, "__crypto_hash", JS_NewCFunction(ctx, js_crypto_hash, "__crypto_hash", 3));
    JS_SetPropertyStr(ctx, global, "__glob_match", JS_NewCFunction(ctx, js_glob_match, "__glob_match", 2));
    JS_SetPropertyStr(ctx, global, "__semver", JS_NewCFunction(ctx, js_semver, "__semver", 3));
    JS_SetPropertyStr(ctx, global, "__eval_code", JS_NewCFunction(ctx, js_eval_module, "__eval_code", 3));
    JS_SetPropertyStr(ctx, global, "__seed_math_random",
                      JS_NewCFunction(ctx, js_seed_math_random, "__seed_math_random", 0));
    JSValue math = JS_GetPropertyStr(ctx, global, "Math");
    JS_DefinePropertyValueStr(ctx, math, "random", JS_NewCFunction(ctx, js_math_random, "random", 0),
                              JS_PROP_WRITABLE | JS_PROP_CONFIGURABLE);
    JS_FreeValue(ctx, math);

    JS_FreeValue(ctx, global);

    JSValue boot = JS_Eval(ctx, (const char *)wasiverse_bootstrap_js, wasiverse_bootstrap_js_len,
                           "<wasiverse-bootstrap>", JS_EVAL_TYPE_GLOBAL);
    if (JS_IsException(boot)) {
        wasiverse_js_print_exception(ctx);
        return 1;
    }
    JS_FreeValue(ctx, boot);
    JS_RunGC(rt);
    return 0;
}

int wasiverse_js_make(JSRuntime **rt_out, JSContext **ctx_out) {
    making = 1;
    int failed = make_runtime(rt_out, ctx_out);
    making = 0;
    return failed;
}

/* process.exitCode, read when a run or a turn ends from the bootstrap's own record of it, so no
 * code of the program's runs here; 0 when it is not a number. */
int32_t wasiverse_js_exit_code(JSContext *ctx) {
    JSValue g = JS_GetGlobalObject(ctx);
    JSValue fn = JS_GetPropertyStr(ctx, g, "__wasiverse_exit_code");
    JS_FreeValue(ctx, g);
    JSValue ec = JS_IsFunction(ctx, fn) ? JS_Call(ctx, fn, JS_UNDEFINED, 0, NULL) : JS_UNDEFINED;
    JS_FreeValue(ctx, fn);
    int32_t pec = 0;
    if (JS_IsException(ec)) {
        JS_FreeValue(ctx, JS_GetException(ctx));
        return 0;
    }
    if (!JS_IsNumber(ec) || JS_ToInt32(ctx, &pec, ec) != 0) pec = 0;
    JS_FreeValue(ctx, ec);
    return pec;
}

/* Runs the process's 'exit' handlers with the status, once. Returns 0, or 1 when one threw
 * (printed). */
int wasiverse_js_emit_exit(JSContext *ctx, int status) {
    JSValue g = JS_GetGlobalObject(ctx);
    JSValue fn = JS_GetPropertyStr(ctx, g, "__wasiverse_emit_exit");
    JS_FreeValue(ctx, g);
    int rc = 0;
    if (JS_IsFunction(ctx, fn)) {
        JSValue arg = JS_NewInt32(ctx, status);
        JSValue res = JS_Call(ctx, fn, JS_UNDEFINED, 1, &arg);
        if (JS_IsException(res)) {
            wasiverse_js_print_exception(ctx);
            rc = 1;
        }
        JS_FreeValue(ctx, res);
    }
    JS_FreeValue(ctx, fn);
    return rc;
}
