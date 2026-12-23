/* Text and bytes for TextEncoder, TextDecoder, and Buffer: UTF-8, base64, and hexadecimal, each
 * turned from one to the other as Node does it. In C, since each loops over every byte. */
#include "quickjs.h"
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

/* The bytes a typed array shows, which stay the array's own, or NULL after an exception. */
static const uint8_t *bytes_of(JSContext *ctx, JSValueConst value, size_t *len) {
    size_t offset = 0, size = 0;
    JSValue buffer = JS_GetTypedArrayBuffer(ctx, value, &offset, len, NULL);
    if (JS_IsException(buffer)) return NULL;
    const uint8_t *start = JS_GetArrayBuffer(ctx, &size, buffer);
    JS_FreeValue(ctx, buffer);
    static const uint8_t none = 0;
    if (*len == 0) return &none;
    if (start == NULL) return NULL;
    return start + offset;
}

/* A new Uint8Array of `len` bytes from a block of malloc's, which it frees. */
static JSValue taken_bytes(JSContext *ctx, uint8_t *bytes, size_t len) {
    JSValue array = JS_NewUint8ArrayCopy(ctx, bytes, len);
    free(bytes);
    return array;
}

/* The length of the UTF-8 sequence at `p`, or 0 where none is: `*bad` is then how many bytes one
 * replacement character stands for, as the Encoding Standard counts them. */
static size_t utf8_sequence(const uint8_t *p, size_t left, size_t *bad) {
    uint8_t lead = p[0], low = 0x80, high = 0xbf;
    size_t want;
    if (lead < 0x80) return 1;
    if (lead >= 0xc2 && lead <= 0xdf) {
        want = 2;
    } else if (lead >= 0xe0 && lead <= 0xef) {
        want = 3;
        if (lead == 0xe0) low = 0xa0;
        if (lead == 0xed) high = 0x9f; /* no surrogate */
    } else if (lead >= 0xf0 && lead <= 0xf4) {
        want = 4;
        if (lead == 0xf0) low = 0x90;
        if (lead == 0xf4) high = 0x8f; /* nothing past U+10FFFF */
    } else {
        *bad = 1;
        return 0;
    }
    for (size_t i = 1; i < want; i++) {
        if (i >= left || p[i] < low || p[i] > high) {
            *bad = i;
            return 0;
        }
        low = 0x80;
        high = 0xbf;
    }
    return want;
}

/* `text` with one U+FFFD in place of each part that is not UTF-8, written to `out` unless it is
 * NULL. Returns the length, and the number of parts replaced in `*replaced`. */
static size_t repaired(const uint8_t *text, size_t len, uint8_t *out, size_t *replaced) {
    size_t made = 0;
    *replaced = 0;
    for (size_t at = 0; at < len;) {
        size_t bad = 0, good = utf8_sequence(text + at, len - at, &bad);
        if (good > 0) {
            if (out != NULL) memcpy(out + made, text + at, good);
            made += good;
            at += good;
        } else {
            if (out != NULL) memcpy(out + made, "\xef\xbf\xbd", 3);
            made += 3;
            at += bad;
            ++*replaced;
        }
    }
    return made;
}

static int is_ascii(const uint8_t *text, size_t len) {
    uint8_t seen = 0;
    for (size_t i = 0; i < len; i++) seen |= text[i];
    return seen < 0x80;
}

/* __utf8_encode(value): the UTF-8 bytes of a string. The engine writes half of a surrogate pair
 * as three bytes of its own, which are no UTF-8, so each becomes U+FFFD. */
static JSValue js_utf8_encode(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    size_t len = 0, replaced = 0;
    const char *text = JS_ToCStringLen(ctx, &len, argc >= 1 ? argv[0] : JS_UNDEFINED);
    if (text == NULL) return JS_EXCEPTION;
    const uint8_t *from = (const uint8_t *)text;
    JSValue bytes;
    if (is_ascii(from, len) || (repaired(from, len, NULL, &replaced), replaced == 0)) {
        bytes = JS_NewUint8ArrayCopy(ctx, from, len);
    } else {
        /* Each such three bytes are three parts to the decoder, and one character here. */
        uint8_t *out = (uint8_t *)malloc(len);
        if (out == NULL) {
            JS_FreeCString(ctx, text);
            return JS_ThrowOutOfMemory(ctx);
        }
        memcpy(out, from, len);
        for (size_t i = 0; i + 2 < len; i++) {
            if (out[i] == 0xed && out[i + 1] >= 0xa0) {
                memcpy(out + i, "\xef\xbf\xbd", 3);
                i += 2;
            }
        }
        bytes = taken_bytes(ctx, out, len);
    }
    JS_FreeCString(ctx, text);
    return bytes;
}

/* __utf8_decode(bytes): the text of a Uint8Array, with U+FFFD in place of what is not UTF-8. */
static JSValue js_utf8_decode(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    size_t len = 0, replaced = 0;
    const uint8_t *text = bytes_of(ctx, argc >= 1 ? argv[0] : JS_UNDEFINED, &len);
    if (text == NULL) return JS_EXCEPTION;
    if (is_ascii(text, len)) return JS_NewStringLen(ctx, (const char *)text, len);
    size_t made = repaired(text, len, NULL, &replaced);
    if (replaced == 0) return JS_NewStringLen(ctx, (const char *)text, len);
    uint8_t *out = (uint8_t *)malloc(made);
    if (out == NULL) return JS_ThrowOutOfMemory(ctx);
    repaired(text, len, out, &replaced);
    JSValue string = JS_NewStringLen(ctx, (const char *)out, made);
    free(out);
    return string;
}

static const char BASE64[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
static const char BASE64URL[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";

/* __base64_encode(bytes, url): base64, or with `url` base64url, which has no padding. */
static JSValue js_base64_encode(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    size_t len = 0, made = 0;
    const uint8_t *from = bytes_of(ctx, argc >= 1 ? argv[0] : JS_UNDEFINED, &len);
    if (from == NULL) return JS_EXCEPTION;
    int url = argc >= 2 && JS_ToBool(ctx, argv[1]) > 0;
    const char *digits = url ? BASE64URL : BASE64;
    char *out = (char *)malloc((len + 2) / 3 * 4 + 1);
    if (out == NULL) return JS_ThrowOutOfMemory(ctx);
    for (size_t i = 0; i < len; i += 3) {
        size_t left = len - i;
        uint32_t three = (uint32_t)from[i] << 16;
        if (left > 1) three |= (uint32_t)from[i + 1] << 8;
        if (left > 2) three |= from[i + 2];
        out[made++] = digits[three >> 18];
        out[made++] = digits[three >> 12 & 63];
        if (left > 1) out[made++] = digits[three >> 6 & 63];
        else if (!url) out[made++] = '=';
        if (left > 2) out[made++] = digits[three & 63];
        else if (!url) out[made++] = '=';
    }
    JSValue string = JS_NewStringLen(ctx, out, made);
    free(out);
    return string;
}

static int base64_digit(uint8_t c) {
    if (c >= 'A' && c <= 'Z') return c - 'A';
    if (c >= 'a' && c <= 'z') return c - 'a' + 26;
    if (c >= '0' && c <= '9') return c - '0' + 52;
    if (c == '+' || c == '-') return 62;
    if (c == '/' || c == '_') return 63;
    return -1;
}

/* __base64_decode(string): the bytes, read as Buffer reads base64: either alphabet, any other
 * character passed over, and the end at the first "=". */
static JSValue js_base64_decode(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    size_t len = 0, made = 0;
    const char *from = JS_ToCStringLen(ctx, &len, argc >= 1 ? argv[0] : JS_UNDEFINED);
    if (from == NULL) return JS_EXCEPTION;
    uint8_t *out = (uint8_t *)malloc(len / 4 * 3 + 3);
    if (out == NULL) {
        JS_FreeCString(ctx, from);
        return JS_ThrowOutOfMemory(ctx);
    }
    uint32_t held = 0;
    int bits = 0;
    for (size_t i = 0; i < len && from[i] != '='; i++) {
        int digit = base64_digit((uint8_t)from[i]);
        if (digit < 0) continue;
        held = held << 6 | (uint32_t)digit;
        bits += 6;
        if (bits >= 8) {
            bits -= 8;
            out[made++] = (uint8_t)(held >> bits);
        }
    }
    JS_FreeCString(ctx, from);
    return taken_bytes(ctx, out, made);
}

static JSValue js_hex_encode(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    static const char DIGITS[] = "0123456789abcdef";
    size_t len = 0;
    const uint8_t *from = bytes_of(ctx, argc >= 1 ? argv[0] : JS_UNDEFINED, &len);
    if (from == NULL) return JS_EXCEPTION;
    char *out = (char *)malloc(len * 2 + 1);
    if (out == NULL) return JS_ThrowOutOfMemory(ctx);
    for (size_t i = 0; i < len; i++) {
        out[i * 2] = DIGITS[from[i] >> 4];
        out[i * 2 + 1] = DIGITS[from[i] & 15];
    }
    JSValue string = JS_NewStringLen(ctx, out, len * 2);
    free(out);
    return string;
}

static int hex_digit(uint8_t c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

/* __hex_decode(string): the bytes up to the first pair that is not two digits, as Buffer reads
 * them. */
static JSValue js_hex_decode(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    size_t len = 0, made = 0;
    const char *from = JS_ToCStringLen(ctx, &len, argc >= 1 ? argv[0] : JS_UNDEFINED);
    if (from == NULL) return JS_EXCEPTION;
    uint8_t *out = (uint8_t *)malloc(len / 2 + 1);
    if (out == NULL) {
        JS_FreeCString(ctx, from);
        return JS_ThrowOutOfMemory(ctx);
    }
    for (size_t i = 0; i + 1 < len; i += 2) {
        int high = hex_digit((uint8_t)from[i]), low = hex_digit((uint8_t)from[i + 1]);
        if (high < 0 || low < 0) break;
        out[made++] = (uint8_t)(high << 4 | low);
    }
    JS_FreeCString(ctx, from);
    return taken_bytes(ctx, out, made);
}

void wasiverse_register_text(JSContext *ctx, JSValue global) {
    JS_SetPropertyStr(ctx, global, "__utf8_encode", JS_NewCFunction(ctx, js_utf8_encode, "__utf8_encode", 1));
    JS_SetPropertyStr(ctx, global, "__utf8_decode", JS_NewCFunction(ctx, js_utf8_decode, "__utf8_decode", 1));
    JS_SetPropertyStr(ctx, global, "__base64_encode", JS_NewCFunction(ctx, js_base64_encode, "__base64_encode", 2));
    JS_SetPropertyStr(ctx, global, "__base64_decode", JS_NewCFunction(ctx, js_base64_decode, "__base64_decode", 1));
    JS_SetPropertyStr(ctx, global, "__hex_encode", JS_NewCFunction(ctx, js_hex_encode, "__hex_encode", 1));
    JS_SetPropertyStr(ctx, global, "__hex_decode", JS_NewCFunction(ctx, js_hex_decode, "__hex_decode", 1));
}
