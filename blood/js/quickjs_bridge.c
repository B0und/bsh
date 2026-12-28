// QuickJS uses different JSValue representations on 32- and 64-bit targets.
// Only opaque indices cross the ABI. A call owns its temporary values until
// return. QuickJS traces values captured by objects and native functions.
#include "quickjs.h"
#include <limits.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <windows.h>
#else
#include <time.h>
#endif

typedef uint32_t Ref;
enum { UNDEFINED, EXCEPTION, STATE, RESERVED };

typedef struct {
    JSRuntime *rt;
    JSContext *cx;
    JSValue *refs;
    size_t count, capacity;
    uint64_t deadline;
    JSClassID node;
} VM;

extern Ref bsh_js_dispatch(VM *, uint32_t, Ref, const Ref *, size_t);

static uint64_t clock_ms(void) {
#ifdef _WIN32
    return GetTickCount64();
#else
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000 + t.tv_nsec / 1000000;
#endif
}

static int interrupted(JSContext *cx, void *opaque) {
    (void)cx;
    VM *vm = opaque;
    return vm->deadline && clock_ms() >= vm->deadline;
}

static JSValue get(VM *vm, Ref id) {
    return id < vm->count && id != EXCEPTION ? vm->refs[id] : JS_UNDEFINED;
}

static void ensure_exception(VM *vm) {
    if (!JS_HasException(vm->cx)) JS_ThrowOutOfMemory(vm->cx);
}

static Ref fail(VM *vm) {
    ensure_exception(vm);
    return EXCEPTION;
}

static void clear_exception(VM *vm) {
    if (JS_HasException(vm->cx)) JS_FreeValue(vm->cx, JS_GetException(vm->cx));
}

static JSValue dup_ref(VM *vm, Ref id) {
    return JS_DupValue(vm->cx, get(vm, id));
}

static JSAtom new_atom(VM *vm, const char *s, size_t n) {
    if (n != 0 && !s) {
        JS_ThrowTypeError(vm->cx, "missing property key");
        return JS_ATOM_NULL;
    }
    JSAtom atom = JS_NewAtomLen(vm->cx, s, n);
    if (atom == JS_ATOM_NULL) ensure_exception(vm);
    return atom;
}

static Ref hold(VM *vm, JSValue value) {
    if (JS_IsUndefined(value)) return UNDEFINED;
    if (JS_IsException(value)) return fail(vm);
    if (vm->count == vm->capacity) {
        size_t next = vm->capacity * 2;
        JSValue *p = next > vm->capacity && next <= UINT32_MAX && next <= SIZE_MAX / sizeof(JSValue)
            ? js_realloc(vm->cx, vm->refs, next * sizeof(JSValue)) : NULL;
        if (!p) {
            JS_FreeValue(vm->cx, value);
            ensure_exception(vm);
            return EXCEPTION;
        }
        vm->refs = p;
        vm->capacity = next;
    }
    vm->refs[vm->count] = value;
    return (Ref)vm->count++;
}

static void release(VM *vm, size_t mark) {
    while (vm->count > mark) JS_FreeValue(vm->cx, vm->refs[--vm->count]);
}

void bsh_js_close(VM *vm) {
    if (!vm) return;
    if (vm->cx) {
        clear_exception(vm);
        release(vm, 0);
        js_free(vm->cx, vm->refs);
        JS_FreeContext(vm->cx);
    }
    if (vm->rt) JS_FreeRuntime(vm->rt);
    free(vm);
}

VM *bsh_js_open(uint64_t bytes, uint64_t stack) {
    VM *vm = calloc(1, sizeof(*vm));
    if (!vm) return NULL;
    vm->rt = JS_NewRuntime();
    if (!vm->rt) goto fail;
    if (bytes != 0) {
        JS_SetMemoryLimit(vm->rt, bytes > (uint64_t)SIZE_MAX ? SIZE_MAX : (size_t)bytes);
    }
    JS_SetMaxStackSize(vm->rt, stack > (uint64_t)SIZE_MAX ? SIZE_MAX : (size_t)stack);
    JS_SetInterruptHandler(vm->rt, interrupted, vm);
    vm->cx = JS_NewContext(vm->rt);
    if (!vm->cx) goto fail;
    JS_SetContextOpaque(vm->cx, vm);
    JS_NewClassID(vm->rt, &vm->node);
    JSClassDef def = { .class_name = "NativeNode" };
    if (JS_NewClass(vm->rt, vm->node, &def) < 0) goto fail;
    vm->capacity = 64;
    vm->refs = js_malloc(vm->cx, vm->capacity * sizeof(JSValue));
    if (!vm->refs) goto fail;
    vm->refs[UNDEFINED] = vm->refs[EXCEPTION] = JS_UNDEFINED;
    vm->refs[STATE] = JS_NewObjectProto(vm->cx, JS_NULL);
    if (JS_IsException(vm->refs[STATE])) goto fail;
    vm->count = RESERVED;
    return vm;
fail:
    bsh_js_close(vm);
    return NULL;
}

void bsh_js_begin(VM *vm, uint64_t budget_ms) {
    clear_exception(vm);
    uint64_t now = clock_ms();
    if (budget_ms == 0) {
        vm->deadline = 0;
    } else if (budget_ms > UINT64_MAX - now) {
        vm->deadline = UINT64_MAX;
    } else {
        vm->deadline = now + budget_ms;
    }
    JS_UpdateStackTop(vm->rt);
}

void bsh_js_end(VM *vm) {
    vm->deadline = 0;
    clear_exception(vm);
    release(vm, RESERVED);
}

Ref bsh_js_mark(VM *vm) { return (Ref)vm->count; }
void bsh_js_release(VM *vm, Ref mark) {
    if (mark >= RESERVED && mark <= vm->count) release(vm, mark);
}
uint32_t bsh_js_expired(VM *vm) { return interrupted(vm->cx, vm); }

static JSValue dispatch(JSContext *cx, JSValueConst self, int argc,
                        JSValueConst *argv, int op, JSValueConst *data) {
    (void)self;
    VM *vm = JS_GetContextOpaque(cx);
    size_t mark = vm->count;
    Ref small[8];
    size_t count = argc > 0 ? (size_t)argc : 0;
    if (count > SIZE_MAX / sizeof(Ref)) {
        JS_ThrowRangeError(cx, "too many arguments");
        return JS_EXCEPTION;
    }
    Ref *args = count <= 8 ? small : js_malloc(cx, sizeof(Ref) * count);
    if (!args) {
        ensure_exception(vm);
        return JS_EXCEPTION;
    }
    int failed = 0;
    for (size_t i = 0; i < count; i++) {
        args[i] = hold(vm, JS_DupValue(cx, argv[i]));
        if (args[i] == EXCEPTION) {
            failed = 1;
            break;
        }
    }
    Ref capture = UNDEFINED;
    if (!failed) {
        capture = hold(vm, JS_DupValue(cx, data[0]));
        if (capture == EXCEPTION) failed = 1;
    }
    Ref out = EXCEPTION;
    if (!failed && !JS_HasException(cx)) {
        out = bsh_js_dispatch(vm, (uint32_t)op, capture, args, count);
        if (out != EXCEPTION) {
            if (JS_HasException(cx)) {
                out = EXCEPTION;
            } else if (out >= vm->count) {
                JS_ThrowInternalError(cx, "invalid native result");
                out = EXCEPTION;
            }
        } else if (!JS_HasException(cx)) {
            JS_ThrowInternalError(cx, "native operation failed");
        }
    }
    if (args != small) js_free(cx, args);
    JSValue result = out == EXCEPTION || JS_HasException(cx) ? JS_EXCEPTION : dup_ref(vm, out);
    release(vm, mark);
    return result;
}

Ref bsh_js_function(VM *vm, uint32_t op, Ref capture) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    if (op > (uint32_t)INT_MAX) {
        JS_ThrowRangeError(vm->cx, "invalid native operation");
        return EXCEPTION;
    }
    if (capture == EXCEPTION || capture >= vm->count) {
        JS_ThrowTypeError(vm->cx, "invalid native capture");
        return EXCEPTION;
    }
    JSValue data = get(vm, capture);
    return hold(vm, JS_NewCFunctionData(vm->cx, dispatch, 0, (int)op, 1, &data));
}

Ref bsh_js_call(VM *vm, Ref fn, Ref receiver, const Ref *args, size_t count) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    if (count > INT32_MAX || count > SIZE_MAX / sizeof(JSValue)) {
        JS_ThrowRangeError(vm->cx, "too many arguments");
        return EXCEPTION;
    }
    if (count != 0 && !args) {
        JS_ThrowTypeError(vm->cx, "missing arguments");
        return EXCEPTION;
    }
    JSValue small[8];
    JSValue *values = count <= 8 ? small : js_malloc(vm->cx, count * sizeof(JSValue));
    if (!values) return fail(vm);
    for (size_t i = 0; i < count; i++) values[i] = get(vm, args[i]);
    JSValue result = JS_Call(vm->cx, get(vm, fn), get(vm, receiver), (int)count, values);
    if (values != small) js_free(vm->cx, values);
    return hold(vm, result);
}

Ref bsh_js_object(VM *vm) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    return hold(vm, JS_NewObjectProto(vm->cx, JS_NULL));
}
Ref bsh_js_array(VM *vm) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    return hold(vm, JS_NewArray(vm->cx));
}

// An app can replace Array.prototype methods and install indexed getters.
// The private graph and operation log must never run these during a commit.
Ref bsh_js_list(VM *vm) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    JSValue list = JS_NewArray(vm->cx);
    if (!JS_IsException(list) && JS_SetPrototype(vm->cx, list, JS_NULL) <= 0) {
        JS_FreeValue(vm->cx, list);
        return fail(vm);
    }
    return hold(vm, list);
}
void bsh_js_truncate(VM *vm, Ref list, uint32_t length) {
    if (JS_HasException(vm->cx)) return;
    if (JS_SetLength(vm->cx, get(vm, list), (int64_t)length) <= 0) ensure_exception(vm);
}
Ref bsh_js_global(VM *vm) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    return hold(vm, JS_GetGlobalObject(vm->cx));
}
Ref bsh_js_number(VM *vm, double n) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    return hold(vm, JS_NewFloat64(vm->cx, n));
}
Ref bsh_js_bool(VM *vm, uint32_t b) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    return hold(vm, JS_NewBool(vm->cx, b != 0));
}
Ref bsh_js_string(VM *vm, const char *s, size_t n) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    if (n != 0 && !s) {
        JS_ThrowTypeError(vm->cx, "missing string");
        return EXCEPTION;
    }
    return hold(vm, JS_NewStringLen(vm->cx, s, n));
}

Ref bsh_js_node(VM *vm, uint32_t id) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    JSValue v = JS_NewObjectClass(vm->cx, vm->node);
    if (!JS_IsException(v)) {
        JS_SetOpaque(v, (void *)(uintptr_t)id);
    }
    return hold(vm, v);
}
uint32_t bsh_js_node_id(VM *vm, Ref v) {
    if (JS_HasException(vm->cx)) return 0;
    return (uint32_t)(uintptr_t)JS_GetOpaque(get(vm, v), vm->node);
}

Ref bsh_js_to_string(VM *vm, Ref v) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    return hold(vm, JS_ToString(vm->cx, get(vm, v)));
}

// A short string fits the caller's inline buffer. Longer strings report their size.
size_t bsh_js_utf8(VM *vm, Ref v, char *out, size_t n) {
    if (JS_HasException(vm->cx)) return 0;
    size_t len = 0;
    const char *s = JS_ToCStringLen(vm->cx, &len, get(vm, v));
    if (!s) return 0;
    if (len <= n && len && out) memcpy(out, s, len);
    JS_FreeCString(vm->cx, s);
    return len;
}

double bsh_js_numeric(VM *vm, Ref id) {
    if (JS_HasException(vm->cx)) return 0;
    double n = 0;
    if (JS_ToFloat64(vm->cx, &n, get(vm, id)) < 0) return 0;
    return n;
}
uint32_t bsh_js_index(VM *vm, Ref id) {
    if (JS_HasException(vm->cx)) return 0;
    double n = 0;
    if (JS_ToFloat64(vm->cx, &n, get(vm, id)) < 0) return 0;
    if (!(n >= 0.0 && n <= (double)UINT32_MAX)) {
        JS_ThrowTypeError(vm->cx, "index is out of range");
        return 0;
    }
    return (uint32_t)n;
}
int32_t bsh_js_truthy(VM *vm, Ref id) {
    if (JS_HasException(vm->cx)) return 0;
    int r = JS_ToBool(vm->cx, get(vm, id));
    return r < 0 ? 0 : r;
}
uint32_t bsh_js_equal(VM *vm, Ref a, Ref b) {
    if (JS_HasException(vm->cx)) return 0;
    return JS_IsStrictEqual(vm->cx, get(vm, a), get(vm, b));
}
uint32_t bsh_js_kind(VM *vm, Ref id) {
    if (JS_HasException(vm->cx)) return 0;
    JSValue v = get(vm, id);
    if (JS_IsUndefined(v) || JS_IsNull(v)) return 0;
    if (JS_IsBool(v)) return 1;
    if (JS_IsNumber(v)) return 2;
    if (JS_IsString(v)) return 3;
    if (JS_IsFunction(vm->cx, v)) return 4;
    if (JS_IsArray(v)) return 5;
    return 6;
}

Ref bsh_js_get(VM *vm, Ref obj, const char *s, size_t n) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    JSAtom key = new_atom(vm, s, n);
    if (!key) return fail(vm);
    JSValue result = JS_GetProperty(vm->cx, get(vm, obj), key);
    JS_FreeAtom(vm->cx, key);
    return hold(vm, result);
}

void bsh_js_set(VM *vm, Ref obj, const char *s, size_t n, Ref v) {
    if (JS_HasException(vm->cx)) return;
    JSAtom key = new_atom(vm, s, n);
    if (!key) return;
    int r = JS_DefinePropertyValue(vm->cx, get(vm, obj), key, dup_ref(vm, v),
                                   JS_PROP_C_W_E | JS_PROP_THROW);
    JS_FreeAtom(vm->cx, key);
    if (r <= 0) ensure_exception(vm);
}

Ref bsh_js_at(VM *vm, Ref obj, uint32_t i) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    return hold(vm, JS_GetPropertyUint32(vm->cx, get(vm, obj), i));
}
void bsh_js_put(VM *vm, Ref obj, uint32_t i, Ref v) {
    if (JS_HasException(vm->cx)) return;
    int r = JS_DefinePropertyValueUint32(vm->cx, get(vm, obj), i, dup_ref(vm, v),
                                         JS_PROP_C_W_E | JS_PROP_THROW);
    if (r <= 0) ensure_exception(vm);
}
Ref bsh_js_keys(VM *vm, Ref obj) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    JSPropertyEnum *names = NULL;
    uint32_t count = 0;
    if (JS_GetOwnPropertyNames(vm->cx, &names, &count, get(vm, obj),
                               JS_GPN_STRING_MASK | JS_GPN_ENUM_ONLY) < 0) return fail(vm);
    JSValue keys = JS_NewArray(vm->cx);
    int ok = !JS_IsException(keys);
    if (ok) {
        for (uint32_t i = 0; i < count; i++) {
            JSValue key = JS_AtomToString(vm->cx, names[i].atom);
            if (JS_IsException(key) ||
                JS_DefinePropertyValueUint32(vm->cx, keys, i, key, JS_PROP_C_W_E) <= 0) {
                ok = 0;
                break;
            }
        }
    }
    JS_FreePropertyEnum(vm->cx, names, count);
    if (!ok) {
        if (!JS_IsException(keys)) JS_FreeValue(vm->cx, keys);
        return fail(vm);
    }
    return hold(vm, keys);
}
uint32_t bsh_js_length(VM *vm, Ref arr) {
    if (JS_HasException(vm->cx)) return 0;
    int64_t n = 0;
    if (JS_GetLength(vm->cx, get(vm, arr), &n) < 0) {
        ensure_exception(vm);
        return 0;
    }
    if (n < 0 || n > UINT32_MAX) {
        JS_ThrowRangeError(vm->cx, "length is out of range");
        return 0;
    }
    return (uint32_t)n;
}

static int init_module(JSContext *cx, JSModuleDef *m) {
    VM *vm = JS_GetContextOpaque(cx);
    JSValue exports = JS_GetModulePrivateValue(cx, m);
    if (JS_IsException(exports)) return -1;
    JSPropertyEnum *names = NULL;
    uint32_t count = 0;
    int status = JS_GetOwnPropertyNames(cx, &names, &count, exports,
                                        JS_GPN_STRING_MASK | JS_GPN_ENUM_ONLY);
    if (status >= 0) {
        for (uint32_t i = 0; i < count; i++) {
            const char *key = JS_AtomToCString(cx, names[i].atom);
            if (!key) {
                status = -1;
                break;
            }
            JSValue value = JS_GetProperty(cx, exports, names[i].atom);
            if (JS_IsException(value)) {
                JS_FreeCString(cx, key);
                status = -1;
                break;
            }
            status = JS_SetModuleExport(cx, m, key, value);
            JS_FreeCString(cx, key);
            if (status < 0) break;
        }
        JS_FreePropertyEnum(cx, names, count);
    }
    JS_FreeValue(cx, exports);
    if (status < 0 && !JS_HasException(cx)) JS_ThrowOutOfMemory(cx);
    return status;
}

void bsh_js_module(VM *vm, const char *name, Ref exports) {
    JSContext *cx = vm->cx;
    if (JS_HasException(cx)) return;
    if (!name) {
        JS_ThrowTypeError(cx, "module name is missing");
        return;
    }
    if (exports == EXCEPTION || exports >= vm->count) {
        JS_ThrowTypeError(cx, "invalid module exports");
        return;
    }
    JSValue value = get(vm, exports);
    if (!JS_IsObject(value)) {
        JS_ThrowTypeError(cx, "module exports must be an object");
        return;
    }
    JSPropertyEnum *names = NULL;
    uint32_t count = 0;
    if (JS_GetOwnPropertyNames(cx, &names, &count, value,
                               JS_GPN_STRING_MASK | JS_GPN_ENUM_ONLY) < 0) {
        ensure_exception(vm);
        return;
    }
    JSModuleDef *m = JS_NewCModule(cx, name, init_module);
    if (!m) {
        JS_FreePropertyEnum(cx, names, count);
        ensure_exception(vm);
        return;
    }
    JS_SetModulePrivateValue(cx, m, JS_DupValue(cx, value));
    int status = 0;
    for (uint32_t i = 0; i < count; i++) {
        const char *key = JS_AtomToCString(cx, names[i].atom);
        if (!key) {
            status = -1;
            break;
        }
        status = JS_AddModuleExport(cx, m, key);
        JS_FreeCString(cx, key);
        if (status < 0) break;
    }
    JS_FreePropertyEnum(cx, names, count);
    if (status < 0 && !JS_HasException(cx)) JS_ThrowOutOfMemory(cx);
}

Ref bsh_js_eval(VM *vm, const char *s, size_t len) {
    if (JS_HasException(vm->cx)) return EXCEPTION;
    if (len == SIZE_MAX) {
        JS_ThrowRangeError(vm->cx, "source is too large");
        return EXCEPTION;
    }
    if (len != 0 && !s) {
        JS_ThrowTypeError(vm->cx, "missing source");
        return EXCEPTION;
    }
    // JS_Eval requires a NUL sentinel even with an explicit length.
    char *source = js_malloc(vm->cx, len + 1);
    if (!source) return fail(vm);
    if (len) memcpy(source, s, len);
    source[len] = 0;
    JSValue result = JS_Eval(vm->cx, source, len, "bundle.js", JS_EVAL_TYPE_MODULE);
    js_free(vm->cx, source);
    return hold(vm, result);
}

int32_t bsh_js_jobs(VM *vm, Ref result) {
    JSContext *cx = NULL;
    if (JS_HasException(vm->cx)) return -1;
    while (JS_IsJobPending(vm->rt)) {
        if (interrupted(vm->cx, vm)) {
            JS_ThrowInternalError(vm->cx, "job deadline exceeded");
            return -1;
        }
        int r = JS_ExecutePendingJob(vm->rt, &cx);
        if (r < 0) {
            ensure_exception(vm);
            return -1;
        }
        if (r == 0) break;
    }
    JSValue v = get(vm, result);
    if (JS_IsPromise(v) && JS_PromiseState(vm->cx, v) == JS_PROMISE_REJECTED) {
        JS_Throw(vm->cx, JS_PromiseResult(vm->cx, v));
        return -1;
    }
    return 0;
}

Ref bsh_js_raise(VM *vm, const char *s, size_t n) {
    if (!JS_HasException(vm->cx)) {
        if (n != 0 && !s) {
            JS_ThrowTypeError(vm->cx, "missing error message");
            return EXCEPTION;
        }
        JSValue msg = JS_NewStringLen(vm->cx, s, n);
        if (JS_IsException(msg)) return EXCEPTION;
        JSValue err = JS_NewTypeError(vm->cx, "%s", "");
        if (JS_IsException(err)) {
            JS_FreeValue(vm->cx, msg);
            return EXCEPTION;
        }
        if (JS_SetPropertyStr(vm->cx, err, "message", msg) <= 0) {
            JS_FreeValue(vm->cx, err);
            ensure_exception(vm);
            return EXCEPTION;
        }
        JS_Throw(vm->cx, err);
    }
    return EXCEPTION;
}
Ref bsh_js_throw(VM *vm, Ref error) {
    if (error == EXCEPTION || error >= vm->count) {
        JS_ThrowTypeError(vm->cx, "invalid exception value");
        return EXCEPTION;
    }
    JS_Throw(vm->cx, dup_ref(vm, error));
    return EXCEPTION;
}
uint32_t bsh_js_failed(VM *vm) { return JS_HasException(vm->cx); }
Ref bsh_js_error(VM *vm) {
    if (!JS_HasException(vm->cx)) return UNDEFINED;
    return hold(vm, JS_GetException(vm->cx));
}
