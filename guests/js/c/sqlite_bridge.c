/* Minimal SQLite 3.55.0 C bridge powering bun:sqlite inside guests/js. */
#include "quickjs.h"
#include "sqlite3.h"
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#define MAX_DBS 64
static sqlite3 *db_table[MAX_DBS];

static sqlite3 *get_db(JSContext *ctx, JSValueConst v) {
    int32_t id = -1;
    if (JS_ToInt32(ctx, &id, v) != 0 || id < 0 || id >= MAX_DBS || db_table[id] == NULL) {
        JS_ThrowPlainError(ctx, "sqlite database handle is closed or invalid");
        return NULL;
    }
    return db_table[id];
}

static JSValue js_sqlite_open(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    const char *path = ":memory:";
    const char *owned_path = NULL;
    if (argc >= 1 && !JS_IsUndefined(argv[0]) && !JS_IsNull(argv[0])) {
        owned_path = JS_ToCString(ctx, argv[0]);
        if (owned_path == NULL) {
            return JS_EXCEPTION;
        }
        path = owned_path;
    }
    int slot = -1;
    for (int i = 0; i < MAX_DBS; i++) {
        if (db_table[i] == NULL) {
            slot = i;
            break;
        }
    }
    if (slot < 0) {
        if (owned_path != NULL) JS_FreeCString(ctx, owned_path);
        return JS_ThrowPlainError(ctx, "too many open sqlite databases");
    }
    sqlite3 *db = NULL;
    int flags = SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE;
    if (argc >= 2 && JS_ToBool(ctx, argv[1]) > 0) {
        flags = SQLITE_OPEN_READONLY;
    }
    int rc = sqlite3_open_v2(path, &db, flags, NULL);
    if (owned_path != NULL) JS_FreeCString(ctx, owned_path);
    if (rc != SQLITE_OK) {
        const char *msg = db ? sqlite3_errmsg(db) : "failed to open sqlite database";
        JSValue err = JS_ThrowPlainError(ctx, "%s", msg);
        if (db) sqlite3_close(db);
        return err;
    }
    db_table[slot] = db;
    return JS_NewInt32(ctx, slot);
}

static JSValue js_sqlite_close(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    int32_t id = -1;
    if (argc >= 1 && JS_ToInt32(ctx, &id, argv[0]) == 0 && id >= 0 && id < MAX_DBS && db_table[id]) {
        sqlite3_close(db_table[id]);
        db_table[id] = NULL;
    }
    return JS_UNDEFINED;
}

static int bind_params(JSContext *ctx, sqlite3_stmt *stmt, JSValueConst params) {
    if (!JS_IsArray(params)) return 0;
    JSValue len_v = JS_GetPropertyStr(ctx, params, "length");
    uint32_t len = 0;
    JS_ToUint32(ctx, &len, len_v);
    JS_FreeValue(ctx, len_v);
    for (uint32_t i = 0; i < len; i++) {
        JSValue v = JS_GetPropertyUint32(ctx, params, i);
        int idx = (int)i + 1;
        int rc = SQLITE_OK;
        if (JS_IsNull(v) || JS_IsUndefined(v)) {
            rc = sqlite3_bind_null(stmt, idx);
        } else if (JS_IsBool(v)) {
            rc = sqlite3_bind_int(stmt, idx, JS_ToBool(ctx, v) ? 1 : 0);
        } else if (JS_IsNumber(v)) {
            double d = 0;
            JS_ToFloat64(ctx, &d, v);
            if (isfinite(d) && d >= -9223372036854775808.0 && d < 9223372036854775808.0 &&
                (double)(int64_t)d == d) {
                rc = sqlite3_bind_int64(stmt, idx, (int64_t)d);
            } else {
                rc = sqlite3_bind_double(stmt, idx, d);
            }
        } else {
            size_t slen = 0;
            const char *s = JS_ToCStringLen(ctx, &slen, v);
            if (s != NULL) {
                rc = sqlite3_bind_text(stmt, idx, s, (int)slen, SQLITE_TRANSIENT);
                JS_FreeCString(ctx, s);
            }
        }
        JS_FreeValue(ctx, v);
        if (rc != SQLITE_OK) return rc;
    }
    return SQLITE_OK;
}

static JSValue col_to_js(JSContext *ctx, sqlite3_stmt *stmt, int col) {
    switch (sqlite3_column_type(stmt, col)) {
        case SQLITE_NULL:
            return JS_NULL;
        case SQLITE_INTEGER:
            return JS_NewInt64(ctx, sqlite3_column_int64(stmt, col));
        case SQLITE_FLOAT:
            return JS_NewFloat64(ctx, sqlite3_column_double(stmt, col));
        case SQLITE_BLOB: {
            const void *p = sqlite3_column_blob(stmt, col);
            int n = sqlite3_column_bytes(stmt, col);
            return JS_NewUint8ArrayCopy(ctx, p ? (const uint8_t *)p : (const uint8_t *)"", (size_t)n);
        }
        default: {
            const unsigned char *t = sqlite3_column_text(stmt, col);
            int n = sqlite3_column_bytes(stmt, col);
            return JS_NewStringLen(ctx, t ? (const char *)t : "", (size_t)n);
        }
    }
}

static JSValue js_sqlite_exec(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    if (argc < 2) return JS_ThrowTypeError(ctx, "sqlite exec expects (db, sql)");
    sqlite3 *db = get_db(ctx, argv[0]);
    if (!db) return JS_EXCEPTION;
    const char *sql = JS_ToCString(ctx, argv[1]);
    if (!sql) return JS_EXCEPTION;
    char *errmsg = NULL;
    int rc = sqlite3_exec(db, sql, NULL, NULL, &errmsg);
    JS_FreeCString(ctx, sql);
    if (rc != SQLITE_OK) {
        JSValue err = JS_ThrowPlainError(ctx, "%s", errmsg ? errmsg : sqlite3_errmsg(db));
        if (errmsg) sqlite3_free(errmsg);
        return err;
    }
    return JS_UNDEFINED;
}

static JSValue js_sqlite_query(JSContext *ctx, JSValueConst this_val, int argc, JSValueConst *argv) {
    (void)this_val;
    if (argc < 2) return JS_ThrowTypeError(ctx, "sqlite query expects (db, sql, params)");
    sqlite3 *db = get_db(ctx, argv[0]);
    if (!db) return JS_EXCEPTION;
    const char *sql = JS_ToCString(ctx, argv[1]);
    if (!sql) return JS_EXCEPTION;
    sqlite3_stmt *stmt = NULL;
    int rc = sqlite3_prepare_v2(db, sql, -1, &stmt, NULL);
    JS_FreeCString(ctx, sql);
    if (rc != SQLITE_OK) {
        return JS_ThrowPlainError(ctx, "%s", sqlite3_errmsg(db));
    }
    if (argc >= 3 && bind_params(ctx, stmt, argv[2]) != SQLITE_OK) {
        sqlite3_finalize(stmt);
        return JS_ThrowPlainError(ctx, "%s", sqlite3_errmsg(db));
    }
    JSValue rows = JS_NewArray(ctx);
    uint32_t row_idx = 0;
    int ncols = sqlite3_column_count(stmt);
    while ((rc = sqlite3_step(stmt)) == SQLITE_ROW) {
        JSValue obj = JS_NewObject(ctx);
        for (int c = 0; c < ncols; c++) {
            const char *name = sqlite3_column_name(stmt, c);
            JS_SetPropertyStr(ctx, obj, name ? name : "", col_to_js(ctx, stmt, c));
        }
        JS_SetPropertyUint32(ctx, rows, row_idx++, obj);
    }
    if (rc != SQLITE_DONE) {
        JS_FreeValue(ctx, rows);
        sqlite3_finalize(stmt);
        return JS_ThrowPlainError(ctx, "%s", sqlite3_errmsg(db));
    }
    int changes = sqlite3_changes(db);
    int64_t last_id = sqlite3_last_insert_rowid(db);
    sqlite3_finalize(stmt);
    JSValue res = JS_NewObject(ctx);
    JS_SetPropertyStr(ctx, res, "rows", rows);
    JS_SetPropertyStr(ctx, res, "changes", JS_NewInt32(ctx, changes));
    JS_SetPropertyStr(ctx, res, "lastInsertRowid", JS_NewInt64(ctx, last_id));
    return res;
}

void wasiverse_register_sqlite(JSContext *ctx, JSValue global) {
    JS_SetPropertyStr(ctx, global, "__sqlite_open",
                      JS_NewCFunction(ctx, js_sqlite_open, "__sqlite_open", 2));
    JS_SetPropertyStr(ctx, global, "__sqlite_close",
                      JS_NewCFunction(ctx, js_sqlite_close, "__sqlite_close", 1));
    JS_SetPropertyStr(ctx, global, "__sqlite_exec",
                      JS_NewCFunction(ctx, js_sqlite_exec, "__sqlite_exec", 2));
    JS_SetPropertyStr(ctx, global, "__sqlite_query",
                      JS_NewCFunction(ctx, js_sqlite_query, "__sqlite_query", 3));
}
