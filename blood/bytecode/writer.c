// The compiler owns a fresh VM with no app globals, jobs or host callbacks.
// Only bytes just serialized by this VM may reach JS_ReadObject.
#include "contract.h"
#include <stdlib.h>
#include <stdio.h>
#include <string.h>

typedef struct {
    JSRuntime *rt;
    JSContext *cx;
    uint8_t *bytes;
    size_t size;
} Writer;

void bsh_bytecode_close(Writer *w) {
    if (w->cx) {
        js_free(w->cx, w->bytes);
        JS_FreeContext(w->cx);
    }
    if (w->rt) JS_FreeRuntime(w->rt);
    free(w);
}

// QuickJS resolves static imports at compile time. Export names are linked
// later by the host. This VM must never initialize or evaluate any module.
static int no_init(JSContext *cx, JSModuleDef *m) {
    (void)m;
    JS_ThrowInternalError(cx, "unexpected module initialization");
    return -1;
}

static JSModuleDef *resolve(JSContext *cx, const char *name, void *opaque) {
    (void)opaque;
    for (size_t i = 0; i < sizeof(native_modules)/sizeof(*native_modules); i++)
        if (!strcmp(native_modules[i], name)) return JS_NewCModule(cx, name, no_init);
    JS_ThrowReferenceError(cx, "unsupported native module '%s'", name);
    return NULL;
}

Writer *bsh_bytecode_compile(const char *src, size_t n, uint32_t source,
                             uint32_t debug, char *error, size_t cap) {
    Writer *w = calloc(1, sizeof(*w));
    if (!w) return NULL;
    const char *message = "cannot allocate QuickJS compiler";
    const uint16_t one = 1;
    if (*(const uint8_t *)&one != 1 || strcmp(JS_GetVersion(), EXPECTED_ENGINE)) {
        message = "incompatible QuickJS engine or byte order";
        goto fail;
    }
    w->rt = JS_NewRuntime();
    if (!w->rt) goto fail;
    JS_SetModuleLoaderFunc(w->rt, NULL, resolve, NULL);
    JSContext *cx = w->cx = JS_NewContext(w->rt);
    if (!cx || n == SIZE_MAX) goto fail;
    // JS_Eval requires a sentinel beyond the supplied length.
    char *text = js_malloc(cx, n + 1);
    if (!text) goto fail;
    if (n) memcpy(text, src, n);
    text[n] = 0;
    JSValue module = JS_Eval(cx, text, n, ENTRY_NAME,
        JS_EVAL_TYPE_MODULE | JS_EVAL_FLAG_STRICT | JS_EVAL_FLAG_COMPILE_ONLY);
    js_free(cx, text);
    if (JS_IsException(module)) goto exception;
    w->bytes = JS_WriteObject(cx, &w->size, module, JS_WRITE_OBJ_BYTECODE |
        (source ? JS_WRITE_OBJ_STRIP_SOURCE : 0) |
        (debug ? JS_WRITE_OBJ_STRIP_DEBUG : 0));
    JS_FreeValue(cx, module);
    if (!w->bytes) goto exception;
    if (!w->size || w->bytes[0] != EXPECTED_FORMAT) {
        message = "incompatible QuickJS bytecode version";
        goto fail;
    }
    JSValue read = JS_ReadObject(cx, w->bytes, w->size, JS_READ_OBJ_BYTECODE);
    if (JS_IsException(read)) goto exception;
    int valid = JS_VALUE_GET_TAG(read) == JS_TAG_MODULE;
    JS_FreeValue(cx, read);
    if (valid) return w;
    message = "expected a QuickJS module";
    goto fail;
exception: {
    JSValue exc = JS_GetException(cx);
    const char *detail = JS_ToCString(cx, exc);
    if (detail && cap) snprintf(error, cap, "%s", detail);
    JS_FreeCString(cx, detail);
    JS_FreeValue(cx, exc);
    bsh_bytecode_close(w);
    return NULL;
}
fail:
    if (cap) snprintf(error, cap, "%s", message);
    bsh_bytecode_close(w);
    return NULL;
}

size_t bsh_bytecode_size(Writer *w) { return w->size; }

void bsh_bytecode_copy(Writer *w, uint8_t *out, size_t n) {
    if (n == w->size) memcpy(out, w->bytes, n);
}
