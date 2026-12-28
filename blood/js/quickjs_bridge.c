// QuickJS uses different JSValue representations on 32- and 64-bit targets.
// Only opaque indices cross the ABI. A call owns its temporary values until
// return. QuickJS traces values captured by objects and native functions.
#include "quickjs.h"
#include <limits.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <malloc.h>
#include <windows.h>
#elif defined(__APPLE__)
#include <malloc/malloc.h>
#include <time.h>
#else
#include <malloc.h>
#include <time.h>
#endif

typedef uint32_t Ref;
enum { UNDEFINED, EXCEPTION, STATE, FATAL_ERROR, FATAL_TEXT, RESERVED };

/// Unhandled rejections are bounded per VM: the heap limit bounds everything
/// else, but promises and reasons held across a turn must not grow without
/// bound when an app rejects inside a loop.
enum { REJECTION_LIMIT = 256 };

/// The longest fatal reason exposed to the host (UTF-8 bytes).
enum { FATAL_MESSAGE_MAX = 512 };

typedef struct {
    JSValue promise;
    JSValue reason;
} PendingRejection;

typedef struct {
    JSRuntime *rt;
    JSContext *cx;
    JSValue *refs;
    size_t count, capacity;
    uint64_t deadline;
    JSClassID node;
    /// Native objects used by the Blood reactive graph: the node object has
    /// a finalizer that records the slot it named once QuickJS collects it,
    /// and graph slots use the built-in WeakRef to avoid rooting nodes here.
    JSClassID reactive_node;
    JSValue weak_ref_ctor;
    JSValue weak_ref_deref;
    uint64_t *collected;
    size_t collected_head, collected_len, collected_capacity;
    /// Accounting for the per-VM heap limit. QuickJS's own limit does not
    /// expose a refused allocation, so the allocator enforces it here and
    /// records the first refusal as fatal.
    size_t heap_limit, heap_used;
    int exhausted, fatal, fatal_taken;
    char fatal_message[FATAL_MESSAGE_MAX];
    PendingRejection rejections[REJECTION_LIMIT];
    size_t rejection_count;
    size_t rejection_dropped;
    /// Snapshot taken for the host at the end of a turn; new rejections wait
    /// in `rejections` for the next turn.
    JSValue report_reasons[REJECTION_LIMIT];
    size_t report_count, report_index;
    int closing;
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
    if (vm->fatal || vm->exhausted) return 1;
    return vm->deadline && clock_ms() >= vm->deadline;
}

static size_t block_size(void *ptr) {
#ifdef _WIN32
    return _msize(ptr);
#elif defined(__APPLE__)
    return malloc_size(ptr);
#else
    return malloc_usable_size(ptr);
#endif
}

static void format_fatal_message(VM *vm) {
    if (vm->fatal_message[0] != '\0') return;
    if (vm->heap_limit == 0) {
        snprintf(vm->fatal_message, sizeof(vm->fatal_message),
            "the script ran out of memory and was stopped. Keep large data out "
            "of JS: load it in pages, or keep it on the native side (a server, "
            "a native module) and hand JS only what it shows.");
    } else if (vm->heap_limit >= (size_t)1024 * 1024) {
        snprintf(vm->fatal_message, sizeof(vm->fatal_message),
            "the script ran out of memory (the JS heap is limited to %zu MB) and "
            "was stopped. Keep large data out of JS: load it in pages, or keep "
            "it on the native side (a server, a native module) and hand JS only "
            "what it shows.", vm->heap_limit >> 20);
    } else {
        snprintf(vm->fatal_message, sizeof(vm->fatal_message),
            "the script ran out of memory (the JS heap is limited to %zu bytes) "
            "and was stopped. Keep large data out of JS: load it in pages, or "
            "keep it on the native side (a server, a native module) and hand JS "
            "only what it shows.", vm->heap_limit);
    }
}

static void mark_exhausted(VM *vm) {
    vm->exhausted = 1;
    format_fatal_message(vm);
    vm->fatal = 1;
}

static int allocation_fits(VM *vm, size_t bytes) {
    if (vm->heap_limit == 0) return 1;
    if (bytes > vm->heap_limit || vm->heap_used > vm->heap_limit - bytes) {
        mark_exhausted(vm);
        return 0;
    }
    return 1;
}

static void *vm_malloc(void *opaque, size_t size) {
    VM *vm = opaque;
    if (!allocation_fits(vm, size)) return NULL;
    void *ptr = malloc(size);
    if (!ptr) {
        mark_exhausted(vm);
        return NULL;
    }
    vm->heap_used += block_size(ptr);
    return ptr;
}

static void *vm_calloc(void *opaque, size_t count, size_t size) {
    VM *vm = opaque;
    if (count != 0 && size > SIZE_MAX / count) {
        mark_exhausted(vm);
        return NULL;
    }
    size_t total = count * size;
    if (!allocation_fits(vm, total)) return NULL;
    void *ptr = calloc(count, size);
    if (!ptr) {
        mark_exhausted(vm);
        return NULL;
    }
    vm->heap_used += block_size(ptr);
    return ptr;
}

static void vm_free(void *opaque, void *ptr) {
    VM *vm = opaque;
    if (!ptr) return;
    size_t size = block_size(ptr);
    vm->heap_used = size <= vm->heap_used ? vm->heap_used - size : 0;
    free(ptr);
}

static void *vm_realloc(void *opaque, void *ptr, size_t size) {
    VM *vm = opaque;
    if (!ptr) return vm_malloc(vm, size);
    if (size == 0) {
        vm_free(vm, ptr);
        return NULL;
    }
    size_t old = block_size(ptr);
    if (size > old && !allocation_fits(vm, size - old)) return NULL;
    void *next = realloc(ptr, size);
    if (!next) {
        mark_exhausted(vm);
        return NULL;
    }
    vm->heap_used = vm->heap_used - old + block_size(next);
    return next;
}

static size_t vm_usable_size(const void *ptr) {
    return ptr ? block_size((void *)ptr) : 0;
}

static const JSMallocFunctions vm_allocator = {
    vm_calloc, vm_malloc, vm_free, vm_realloc, vm_usable_size,
};

static JSValue get(VM *vm, Ref id) {
    return id < vm->count && id != EXCEPTION ? vm->refs[id] : JS_UNDEFINED;
}

static void ensure_exception(VM *vm) {
    if (!JS_HasException(vm->cx)) JS_ThrowOutOfMemory(vm->cx);
}

/// Installs the VM's preallocated uncatchable fatal error as the pending
/// exception. It needs no allocation, so it still works when the heap limit
/// is exhausted (QuickJS's own out-of-memory error can be a null value then).
static void throw_fatal(VM *vm) {
    if (!vm || !vm->cx) return;
    if (vm->refs && !JS_IsUndefined(vm->refs[FATAL_ERROR])) {
        JS_Throw(vm->cx, JS_DupValue(vm->cx, vm->refs[FATAL_ERROR]));
    } else {
        ensure_exception(vm);
    }
}

static Ref fail(VM *vm) {
    if (vm->fatal || vm->exhausted) throw_fatal(vm);
    else ensure_exception(vm);
    return EXCEPTION;
}

/// Whether no more JavaScript may run, setting the fatal exception.
static int fatal_blocked(VM *vm) {
    if (!vm->fatal && !vm->exhausted) return 0;
    if (!vm->fatal) mark_exhausted(vm);
    throw_fatal(vm);
    return 1;
}

static void clear_exception(VM *vm) {
    if (JS_HasException(vm->cx)) JS_FreeValue(vm->cx, JS_GetException(vm->cx));
}

static void clear_pending_rejections(VM *vm) {
    if (!vm || !vm->cx) return;
    for (size_t i = 0; i < vm->rejection_count; i++) {
        JS_FreeValue(vm->cx, vm->rejections[i].promise);
        JS_FreeValue(vm->cx, vm->rejections[i].reason);
    }
    vm->rejection_count = 0;
}

static void clear_report_reasons(VM *vm) {
    if (!vm || !vm->cx) return;
    for (size_t i = 0; i < vm->report_count; i++) {
        JS_FreeValue(vm->cx, vm->report_reasons[i]);
        vm->report_reasons[i] = JS_UNDEFINED;
    }
    vm->report_count = 0;
    vm->report_index = 0;
}

static void clear_rejections(VM *vm) {
    clear_pending_rejections(vm);
    clear_report_reasons(vm);
}

static void track_rejection(JSContext *ctx, JSValueConst promise,
                            JSValueConst reason, bool is_handled, void *opaque) {
    VM *vm = opaque;
    if (!vm || vm->closing) return;
    void *key = JS_VALUE_GET_PTR(promise);
    if (is_handled) {
        for (size_t i = 0; i < vm->rejection_count; i++) {
            if (JS_VALUE_GET_PTR(vm->rejections[i].promise) == key) {
                JS_FreeValue(ctx, vm->rejections[i].promise);
                JS_FreeValue(ctx, vm->rejections[i].reason);
                for (size_t j = i + 1; j < vm->rejection_count; j++)
                    vm->rejections[j - 1] = vm->rejections[j];
                vm->rejection_count--;
                return;
            }
        }
        return;
    }
    // OOM and interrupts are the host's fatal stop, not app rejections.
    if (vm->fatal || vm->exhausted) return;
    if (JS_IsUncatchableError(reason)) return;
    for (size_t i = 0; i < vm->rejection_count; i++) {
        if (JS_VALUE_GET_PTR(vm->rejections[i].promise) == key) return;
    }
    if (vm->rejection_count >= REJECTION_LIMIT) {
        if (vm->rejection_dropped < UINT32_MAX) vm->rejection_dropped++;
        return;
    }
    vm->rejections[vm->rejection_count].promise = JS_DupValue(ctx, promise);
    vm->rejections[vm->rejection_count].reason = JS_DupValue(ctx, reason);
    vm->rejection_count++;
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
    if (atom == JS_ATOM_NULL) {
        if (vm->fatal || vm->exhausted) throw_fatal(vm);
        else ensure_exception(vm);
    }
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
            if (vm->fatal || vm->exhausted) throw_fatal(vm);
            else ensure_exception(vm);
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

// --- Reactive node lifetime tags -------------------------------------------

// A native reactive node object carries its slot id and generation in its
// opaque pointer when pointers are wide enough (all supported targets); the
// small heap fallback keeps the same behavior on 32-bit hosts. The tag is
// freed by the node finalizer, which only queues the id and generation for the
// Blood graph to reclaim at a safe point. It never calls back into JS during
// GC, and closing a VM drops queued tags without running graph code.
#if UINTPTR_MAX > 0xffffffffU
#define REACTIVE_TAG_INLINE 1
#else
typedef struct { uint32_t id, generation; } ReactiveTag;
#endif

static void *reactive_tag_new(uint32_t id, uint32_t generation) {
#ifdef REACTIVE_TAG_INLINE
    uint64_t value = ((uint64_t)generation << 32) | id;
    return (void *)(uintptr_t)value;
#else
    ReactiveTag *tag = malloc(sizeof(*tag));
    if (!tag) return NULL;
    tag->id = id;
    tag->generation = generation;
    return tag;
#endif
}

static int reactive_tag_get(void *opaque, uint32_t *id, uint32_t *generation) {
    if (!opaque) return 0;
#ifdef REACTIVE_TAG_INLINE
    uint64_t value = (uint64_t)(uintptr_t)opaque;
    *id = (uint32_t)value;
    *generation = (uint32_t)(value >> 32);
#else
    ReactiveTag *tag = opaque;
    *id = tag->id;
    *generation = tag->generation;
#endif
    return 1;
}

static void reactive_tag_free(void *opaque) {
#ifndef REACTIVE_TAG_INLINE
    free(opaque);
#else
    (void)opaque;
#endif
}

static void reactive_collect_push(VM *vm, uint64_t token) {
    if (!vm || vm->closing) return;
    if (vm->collected_head > 0 && vm->collected_head == vm->collected_len) {
        vm->collected_head = vm->collected_len = 0;
    }
    if (vm->collected_len == vm->collected_capacity) {
        size_t next = vm->collected_capacity ? vm->collected_capacity * 2 : 64;
        if (next < vm->collected_capacity ||
            next > SIZE_MAX / sizeof(*vm->collected)) return;
        uint64_t *grown = realloc(vm->collected, next * sizeof(*grown));
        if (!grown) return;
        vm->collected = grown;
        vm->collected_capacity = next;
    }
    vm->collected[vm->collected_len++] = token;
}

static void reactive_node_finalizer(JSRuntime *rt, JSValueConst value) {
    VM *vm = JS_GetRuntimeOpaque(rt);
    if (!vm || !vm->reactive_node) return;
    void *opaque = JS_GetOpaque(value, vm->reactive_node);
    if (!opaque) return;
    uint32_t id = 0, generation = 0;
    reactive_tag_get(opaque, &id, &generation);
    reactive_tag_free(opaque);
    if (vm->closing || id == 0) return;
    reactive_collect_push(vm, ((uint64_t)generation << 32) | id);
}

void bsh_js_close(VM *vm) {
    if (!vm) return;
    vm->closing = 1;
    if (vm->rt) JS_SetHostPromiseRejectionTracker(vm->rt, NULL, NULL);
    if (vm->cx) {
        clear_exception(vm);
        JS_FreeValue(vm->cx, vm->weak_ref_ctor);
        JS_FreeValue(vm->cx, vm->weak_ref_deref);
        vm->weak_ref_ctor = JS_UNDEFINED;
        vm->weak_ref_deref = JS_UNDEFINED;
        release(vm, 0);
        clear_rejections(vm);
        js_free(vm->cx, vm->refs);
        JS_FreeContext(vm->cx);
    }
    if (vm->rt) JS_FreeRuntime(vm->rt);
    free(vm->collected);
    free(vm);
}

VM *bsh_js_open(uint64_t bytes, uint64_t stack) {
    VM *vm = calloc(1, sizeof(*vm));
    if (!vm) return NULL;
    vm->heap_limit = bytes > (uint64_t)SIZE_MAX ? SIZE_MAX : (size_t)bytes;
    format_fatal_message(vm);
    vm->weak_ref_ctor = JS_UNDEFINED;
    vm->weak_ref_deref = JS_UNDEFINED;
    vm->rt = JS_NewRuntime2(&vm_allocator, vm);
    if (!vm->rt) goto fail;
    JS_SetRuntimeOpaque(vm->rt, vm);
    JS_SetMaxStackSize(vm->rt, stack > (uint64_t)SIZE_MAX ? SIZE_MAX : (size_t)stack);
    JS_SetInterruptHandler(vm->rt, interrupted, vm);
    JS_SetHostPromiseRejectionTracker(vm->rt, track_rejection, vm);
    vm->cx = JS_NewContext(vm->rt);
    if (!vm->cx) goto fail;
    JS_SetContextOpaque(vm->cx, vm);
    JS_NewClassID(vm->rt, &vm->node);
    JSClassDef def = { .class_name = "NativeNode" };
    if (JS_NewClass(vm->rt, vm->node, &def) < 0) goto fail;
    JS_NewClassID(vm->rt, &vm->reactive_node);
    JSClassDef reactive_def = {
        .class_name = "ReactiveNode",
        .finalizer = reactive_node_finalizer,
    };
    if (JS_NewClass(vm->rt, vm->reactive_node, &reactive_def) < 0) goto fail;
    JSValue global = JS_GetGlobalObject(vm->cx);
    vm->weak_ref_ctor = JS_GetPropertyStr(vm->cx, global, "WeakRef");
    JSValue weak_proto = JS_GetPropertyStr(vm->cx, vm->weak_ref_ctor, "prototype");
    vm->weak_ref_deref = JS_GetPropertyStr(vm->cx, weak_proto, "deref");
    JS_FreeValue(vm->cx, weak_proto);
    JS_FreeValue(vm->cx, global);
    if (!JS_IsFunction(vm->cx, vm->weak_ref_ctor) ||
        !JS_IsFunction(vm->cx, vm->weak_ref_deref)) goto fail;
    vm->capacity = 64;
    vm->refs = js_malloc(vm->cx, vm->capacity * sizeof(JSValue));
    if (!vm->refs) goto fail;
    for (size_t i = 0; i < RESERVED; i++) vm->refs[i] = JS_UNDEFINED;
    vm->count = RESERVED;
    vm->refs[STATE] = JS_NewObjectProto(vm->cx, JS_NULL);
    if (JS_IsException(vm->refs[STATE])) goto fail;
    JSValue fatal_text = JS_NewStringLen(vm->cx, vm->fatal_message, strlen(vm->fatal_message));
    if (JS_IsException(fatal_text)) goto fail;
    vm->refs[FATAL_TEXT] = fatal_text;
    JSValue fatal_error = JS_NewInternalError(vm->cx, "%s", vm->fatal_message);
    if (JS_IsException(fatal_error)) goto fail;
    vm->refs[FATAL_ERROR] = fatal_error;
    if (vm->fatal || vm->exhausted) goto fail;
    return vm;
fail:
    bsh_js_close(vm);
    return NULL;
}

void bsh_js_begin(VM *vm, uint64_t budget_ms) {
    if (vm->fatal || vm->exhausted) throw_fatal(vm);
    else clear_exception(vm);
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
    if (fatal_blocked(vm)) return JS_EXCEPTION;
    size_t mark = vm->count;
    Ref small[8];
    size_t count = argc > 0 ? (size_t)argc : 0;
    if (count > SIZE_MAX / sizeof(Ref)) {
        JS_ThrowRangeError(cx, "too many arguments");
        return JS_EXCEPTION;
    }
    Ref *args = count <= 8 ? small : js_malloc(cx, sizeof(Ref) * count);
    if (!args) {
        if (vm->fatal || vm->exhausted) throw_fatal(vm);
        else ensure_exception(vm);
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
    if (vm->fatal || vm->exhausted) {
        throw_fatal(vm);
        out = EXCEPTION;
    }
    JSValue result = out == EXCEPTION || JS_HasException(cx) ? JS_EXCEPTION : dup_ref(vm, out);
    release(vm, mark);
    return result;
}

Ref bsh_js_function(VM *vm, uint32_t op, Ref capture) {
    if (fatal_blocked(vm)) return EXCEPTION;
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
    if (fatal_blocked(vm)) return EXCEPTION;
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
    if (vm->fatal || vm->exhausted) {
        if (!JS_IsException(result)) JS_FreeValue(vm->cx, result);
        throw_fatal(vm);
        return EXCEPTION;
    }
    return hold(vm, result);
}

Ref bsh_js_object(VM *vm) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    return hold(vm, JS_NewObjectProto(vm->cx, JS_NULL));
}
Ref bsh_js_array(VM *vm) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    return hold(vm, JS_NewArray(vm->cx));
}

// An app can replace Array.prototype methods and install indexed getters.
// The private graph and operation log must never run these during a commit.
Ref bsh_js_list(VM *vm) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    JSValue list = JS_NewArray(vm->cx);
    if (!JS_IsException(list) && JS_SetPrototype(vm->cx, list, JS_NULL) <= 0) {
        JS_FreeValue(vm->cx, list);
        return fail(vm);
    }
    return hold(vm, list);
}
void bsh_js_truncate(VM *vm, Ref list, uint32_t length) {
    if (fatal_blocked(vm)) return;
    if (JS_HasException(vm->cx)) return;
    if (JS_SetLength(vm->cx, get(vm, list), (int64_t)length) <= 0) {
        if (vm->fatal || vm->exhausted) throw_fatal(vm);
        else ensure_exception(vm);
    }
}
Ref bsh_js_global(VM *vm) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    return hold(vm, JS_GetGlobalObject(vm->cx));
}
Ref bsh_js_number(VM *vm, double n) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    return hold(vm, JS_NewFloat64(vm->cx, n));
}
Ref bsh_js_bool(VM *vm, uint32_t b) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    return hold(vm, JS_NewBool(vm->cx, b != 0));
}
Ref bsh_js_string(VM *vm, const char *s, size_t n) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    if (n != 0 && !s) {
        JS_ThrowTypeError(vm->cx, "missing string");
        return EXCEPTION;
    }
    return hold(vm, JS_NewStringLen(vm->cx, s, n));
}

Ref bsh_js_node(VM *vm, uint32_t id) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    JSValue v = JS_NewObjectClass(vm->cx, vm->node);
    if (!JS_IsException(v)) {
        JS_SetOpaque(v, (void *)(uintptr_t)id);
    }
    return hold(vm, v);
}
uint32_t bsh_js_node_id(VM *vm, Ref v) {
    if (fatal_blocked(vm)) return 0;
    if (JS_HasException(vm->cx)) return 0;
    return (uint32_t)(uintptr_t)JS_GetOpaque(get(vm, v), vm->node);
}

/// A reactive graph node object. QuickJS traces its properties normally; its
/// native finalizer only queues the slot tag once the node becomes unreachable.
Ref bsh_js_reactive_node(VM *vm, uint32_t id, uint32_t generation) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    if (id == 0 || vm->reactive_node == 0) {
        JS_ThrowTypeError(vm->cx, "invalid reactive node id");
        return EXCEPTION;
    }
    void *tag = reactive_tag_new(id, generation);
    if (!tag) {
        JS_ThrowOutOfMemory(vm->cx);
        return EXCEPTION;
    }
    JSValue obj = JS_NewObjectProtoClass(vm->cx, JS_NULL, vm->reactive_node);
    if (JS_IsException(obj)) {
        reactive_tag_free(tag);
        return EXCEPTION;
    }
    if (JS_SetOpaque(obj, tag) < 0) {
        reactive_tag_free(tag);
        JS_FreeValue(vm->cx, obj);
        return EXCEPTION;
    }
    return hold(vm, obj);
}

/// A WeakRef naming `target` (a graph node), so a graph slot can point at a
/// node without keeping it alive.
Ref bsh_js_weak(VM *vm, Ref target) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    if (target == EXCEPTION || target >= vm->count) {
        JS_ThrowTypeError(vm->cx, "invalid weak reference target");
        return EXCEPTION;
    }
    JSValue value = get(vm, target);
    JSValue weak = JS_CallConstructor(vm->cx, vm->weak_ref_ctor, 1, &value);
    if (vm->fatal || vm->exhausted) {
        if (!JS_IsException(weak)) JS_FreeValue(vm->cx, weak);
        throw_fatal(vm);
        return EXCEPTION;
    }
    if (JS_IsException(weak)) return EXCEPTION;
    return hold(vm, weak);
}

/// The node a graph slot names: a strong node is returned as is, while a
/// WeakRef is dereferenced, giving undefined once its node was collected.
Ref bsh_js_slot_get(VM *vm, Ref slot) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    JSValue value = get(vm, slot);
    if (JS_IsUndefined(value) || JS_IsNull(value) || JS_IsException(value)) return UNDEFINED;
    if (!JS_IsWeakRef(value)) {
        if (!JS_IsObject(value)) return UNDEFINED;
        return hold(vm, JS_DupValue(vm->cx, value));
    }
    JSValue target = JS_Call(vm->cx, vm->weak_ref_deref, value, 0, NULL);
    if (vm->fatal || vm->exhausted) {
        if (!JS_IsException(target)) JS_FreeValue(vm->cx, target);
        throw_fatal(vm);
        return EXCEPTION;
    }
    if (JS_IsException(target)) return EXCEPTION;
    return hold(vm, target);
}

/// Runs QuickJS's cycle collector now. Finalizers only queue slot tags; the
/// reactive graph drains and recycles those at its next safe point.
void bsh_js_collect(VM *vm) {
    if (!vm || !vm->rt || vm->closing || vm->fatal || vm->exhausted) return;
    JS_RunGC(vm->rt);
}

/// Pops one collected reactive slot tag (`generation << 32 | id`), or zero.
uint64_t bsh_js_take_reactive_collected(VM *vm) {
    if (!vm || vm->closing) return 0;
    if (vm->collected_head >= vm->collected_len) {
        vm->collected_head = vm->collected_len = 0;
        return 0;
    }
    uint64_t token = vm->collected[vm->collected_head++];
    if (vm->collected_head == vm->collected_len) {
        vm->collected_head = vm->collected_len = 0;
    }
    return token;
}

Ref bsh_js_to_string(VM *vm, Ref v) {
    if (vm->fatal || vm->exhausted) return FATAL_TEXT;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    JSValue string = JS_ToString(vm->cx, get(vm, v));
    if (vm->fatal || vm->exhausted) {
        if (!JS_IsException(string)) JS_FreeValue(vm->cx, string);
        throw_fatal(vm);
        return EXCEPTION;
    }
    return hold(vm, string);
}

// A short string fits the caller's inline buffer. Longer strings report their size.
size_t bsh_js_utf8(VM *vm, Ref v, char *out, size_t n) {
    if (vm->fatal || vm->exhausted) {
        if (v == FATAL_TEXT || (vm->refs && v < vm->count && !JS_IsString(get(vm, v)))) {
            size_t len = strlen(vm->fatal_message);
            if (len <= n && len && out) memcpy(out, vm->fatal_message, len);
            return len;
        }
    }
    if (JS_HasException(vm->cx)) return 0;
    size_t len = 0;
    const char *s = JS_ToCStringLen(vm->cx, &len, get(vm, v));
    if (!s) return 0;
    if (len <= n && len && out) memcpy(out, s, len);
    JS_FreeCString(vm->cx, s);
    return len;
}

double bsh_js_numeric(VM *vm, Ref id) {
    if (fatal_blocked(vm)) return 0;
    if (JS_HasException(vm->cx)) return 0;
    double n = 0;
    if (JS_ToFloat64(vm->cx, &n, get(vm, id)) < 0) {
        if (vm->fatal || vm->exhausted) throw_fatal(vm);
        return 0;
    }
    if (vm->fatal || vm->exhausted) {
        throw_fatal(vm);
        return 0;
    }
    return n;
}
uint32_t bsh_js_index(VM *vm, Ref id) {
    if (fatal_blocked(vm)) return 0;
    if (JS_HasException(vm->cx)) return 0;
    double n = 0;
    if (JS_ToFloat64(vm->cx, &n, get(vm, id)) < 0) {
        if (vm->fatal || vm->exhausted) throw_fatal(vm);
        return 0;
    }
    if (vm->fatal || vm->exhausted) {
        throw_fatal(vm);
        return 0;
    }
    if (!(n >= 0.0 && n <= (double)UINT32_MAX)) {
        JS_ThrowTypeError(vm->cx, "index is out of range");
        return 0;
    }
    return (uint32_t)n;
}
int32_t bsh_js_truthy(VM *vm, Ref id) {
    if (fatal_blocked(vm)) return 0;
    if (JS_HasException(vm->cx)) return 0;
    int r = JS_ToBool(vm->cx, get(vm, id));
    return r < 0 ? 0 : r;
}
uint32_t bsh_js_equal(VM *vm, Ref a, Ref b) {
    if (fatal_blocked(vm)) return 0;
    if (JS_HasException(vm->cx)) return 0;
    return JS_IsStrictEqual(vm->cx, get(vm, a), get(vm, b));
}
uint32_t bsh_js_kind(VM *vm, Ref id) {
    // Value inspection is pure and remains available to read the fatal error.
    if (JS_HasException(vm->cx) && !vm->fatal && !vm->exhausted) return 0;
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
    if (fatal_blocked(vm)) return EXCEPTION;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    JSAtom key = new_atom(vm, s, n);
    if (!key) return fail(vm);
    JSValue result = JS_GetProperty(vm->cx, get(vm, obj), key);
    JS_FreeAtom(vm->cx, key);
    if (vm->fatal || vm->exhausted) {
        if (!JS_IsException(result)) JS_FreeValue(vm->cx, result);
        throw_fatal(vm);
        return EXCEPTION;
    }
    return hold(vm, result);
}

void bsh_js_set(VM *vm, Ref obj, const char *s, size_t n, Ref v) {
    if (fatal_blocked(vm)) return;
    if (JS_HasException(vm->cx)) return;
    JSAtom key = new_atom(vm, s, n);
    if (!key) return;
    int r = JS_DefinePropertyValue(vm->cx, get(vm, obj), key, dup_ref(vm, v),
                                   JS_PROP_C_W_E | JS_PROP_THROW);
    JS_FreeAtom(vm->cx, key);
    if (vm->fatal || vm->exhausted) throw_fatal(vm);
    else if (r <= 0) ensure_exception(vm);
}

Ref bsh_js_at(VM *vm, Ref obj, uint32_t i) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    JSValue result = JS_GetPropertyUint32(vm->cx, get(vm, obj), i);
    if (vm->fatal || vm->exhausted) {
        if (!JS_IsException(result)) JS_FreeValue(vm->cx, result);
        throw_fatal(vm);
        return EXCEPTION;
    }
    return hold(vm, result);
}
void bsh_js_put(VM *vm, Ref obj, uint32_t i, Ref v) {
    if (fatal_blocked(vm)) return;
    if (JS_HasException(vm->cx)) return;
    int r = JS_DefinePropertyValueUint32(vm->cx, get(vm, obj), i, dup_ref(vm, v),
                                         JS_PROP_C_W_E | JS_PROP_THROW);
    if (vm->fatal || vm->exhausted) throw_fatal(vm);
    else if (r <= 0) ensure_exception(vm);
}
Ref bsh_js_keys(VM *vm, Ref obj) {
    if (fatal_blocked(vm)) return EXCEPTION;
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
    if (!ok || vm->fatal || vm->exhausted) {
        if (!JS_IsException(keys)) JS_FreeValue(vm->cx, keys);
        return fail(vm);
    }
    return hold(vm, keys);
}
uint32_t bsh_js_length(VM *vm, Ref arr) {
    if (fatal_blocked(vm)) return 0;
    if (JS_HasException(vm->cx)) return 0;
    int64_t n = 0;
    if (JS_GetLength(vm->cx, get(vm, arr), &n) < 0) {
        if (vm->fatal || vm->exhausted) throw_fatal(vm);
        else ensure_exception(vm);
        return 0;
    }
    if (vm->fatal || vm->exhausted) {
        throw_fatal(vm);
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
    if (fatal_blocked(vm)) return -1;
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
    if (vm->fatal || vm->exhausted) {
        throw_fatal(vm);
        return -1;
    }
    if (status < 0 && !JS_HasException(cx)) JS_ThrowOutOfMemory(cx);
    return status;
}

void bsh_js_module(VM *vm, const char *name, Ref exports) {
    JSContext *cx = vm->cx;
    if (fatal_blocked(vm)) return;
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
        if (vm->fatal || vm->exhausted) throw_fatal(vm);
        else ensure_exception(vm);
        return;
    }
    JSModuleDef *m = JS_NewCModule(cx, name, init_module);
    if (!m) {
        JS_FreePropertyEnum(cx, names, count);
        if (vm->fatal || vm->exhausted) throw_fatal(vm);
        else ensure_exception(vm);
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
    if (vm->fatal || vm->exhausted) {
        throw_fatal(vm);
        return;
    }
    if (status < 0 && !JS_HasException(cx)) JS_ThrowOutOfMemory(cx);
}

Ref bsh_js_eval(VM *vm, const char *s, size_t len) {
    if (fatal_blocked(vm)) return EXCEPTION;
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
    if (vm->fatal || vm->exhausted) {
        if (!JS_IsException(result)) JS_FreeValue(vm->cx, result);
        throw_fatal(vm);
        return EXCEPTION;
    }
    return hold(vm, result);
}

int32_t bsh_js_jobs(VM *vm, Ref result) {
    JSContext *cx = NULL;
    if (fatal_blocked(vm)) return -1;
    if (JS_HasException(vm->cx)) return -1;
    while (JS_IsJobPending(vm->rt)) {
        if (vm->fatal || vm->exhausted) {
            throw_fatal(vm);
            return -1;
        }
        if (interrupted(vm->cx, vm)) {
            JS_ThrowInternalError(vm->cx, "job deadline exceeded");
            return -1;
        }
        int r = JS_ExecutePendingJob(vm->rt, &cx);
        if (r < 0) {
            if (vm->fatal || vm->exhausted) throw_fatal(vm);
            else ensure_exception(vm);
            return -1;
        }
        if (r == 0) break;
        if (vm->fatal || vm->exhausted) {
            throw_fatal(vm);
            return -1;
        }
    }
    if (vm->fatal || vm->exhausted) {
        throw_fatal(vm);
        return -1;
    }
    JSValue v = get(vm, result);
    if (JS_IsPromise(v) && JS_PromiseState(vm->cx, v) == JS_PROMISE_REJECTED) {
        // The caller reports a returned promise's rejection as this turn's
        // exception; marking it handled keeps it out of detached reports.
        JS_PromiseMarkAsHandled(vm->cx, v);
        JS_Throw(vm->cx, JS_PromiseResult(vm->cx, v));
        return -1;
    }
    return 0;
}

Ref bsh_js_raise(VM *vm, const char *s, size_t n) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (!JS_HasException(vm->cx)) {
        if (n != 0 && !s) {
            JS_ThrowTypeError(vm->cx, "missing error message");
            return EXCEPTION;
        }
        JSValue msg = JS_NewStringLen(vm->cx, s, n);
        if (JS_IsException(msg)) {
            if (vm->fatal || vm->exhausted) throw_fatal(vm);
            return EXCEPTION;
        }
        JSValue err = JS_NewTypeError(vm->cx, "%s", "");
        if (JS_IsException(err)) {
            JS_FreeValue(vm->cx, msg);
            if (vm->fatal || vm->exhausted) throw_fatal(vm);
            return EXCEPTION;
        }
        if (JS_SetPropertyStr(vm->cx, err, "message", msg) <= 0) {
            JS_FreeValue(vm->cx, err);
            if (vm->fatal || vm->exhausted) throw_fatal(vm);
            else ensure_exception(vm);
            return EXCEPTION;
        }
        JS_Throw(vm->cx, err);
    }
    return EXCEPTION;
}
Ref bsh_js_throw(VM *vm, Ref error) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (error == EXCEPTION || error >= vm->count) {
        JS_ThrowTypeError(vm->cx, "invalid exception value");
        return EXCEPTION;
    }
    JS_Throw(vm->cx, dup_ref(vm, error));
    return EXCEPTION;
}
uint32_t bsh_js_failed(VM *vm) {
    return JS_HasException(vm->cx);
}
Ref bsh_js_error(VM *vm) {
    if (vm->fatal || vm->exhausted) {
        if (JS_HasException(vm->cx)) JS_FreeValue(vm->cx, JS_GetException(vm->cx));
        return FATAL_ERROR;
    }
    if (!JS_HasException(vm->cx)) return UNDEFINED;
    return hold(vm, JS_GetException(vm->cx));
}

uint32_t bsh_js_fatal(VM *vm) {
    return vm && (vm->fatal || vm->exhausted) ? 1 : 0;
}

uint32_t bsh_js_take_fatal(VM *vm) {
    if (!vm || (!vm->fatal && !vm->exhausted) || vm->fatal_taken) return 0;
    vm->fatal_taken = 1;
    return 1;
}

size_t bsh_js_fatal_message(VM *vm, char *out, size_t n) {
    if (!vm || (!vm->fatal && !vm->exhausted)) return 0;
    size_t len = strlen(vm->fatal_message);
    if (len <= n && len && out) memcpy(out, vm->fatal_message, len);
    return len;
}

uint32_t bsh_js_pending_rejections(VM *vm) {
    return vm ? (uint32_t)vm->rejection_count : 0;
}

uint32_t bsh_js_rejection_dropped(VM *vm) {
    return vm ? (uint32_t)vm->rejection_dropped : 0;
}

void bsh_js_clear_rejections(VM *vm) {
    if (!vm || !vm->cx) return;
    clear_rejections(vm);
}

uint32_t bsh_js_take_rejections(VM *vm) {
    if (!vm || !vm->cx) return 0;
    clear_report_reasons(vm);
    if (vm->fatal || vm->exhausted) {
        clear_pending_rejections(vm);
        return 0;
    }
    uint32_t count = 0;
    for (size_t i = 0; i < vm->rejection_count; i++) {
        JS_FreeValue(vm->cx, vm->rejections[i].promise);
        vm->report_reasons[count++] = vm->rejections[i].reason;
    }
    vm->rejection_count = 0;
    vm->report_count = count;
    vm->report_index = 0;
    return count;
}

Ref bsh_js_next_rejection(VM *vm) {
    if (!vm || !vm->cx) return UNDEFINED;
    if (vm->fatal || vm->exhausted) {
        clear_rejections(vm);
        return UNDEFINED;
    }
    if (vm->report_index >= vm->report_count) {
        vm->report_count = 0;
        vm->report_index = 0;
        return UNDEFINED;
    }
    JSValue reason = vm->report_reasons[vm->report_index];
    vm->report_reasons[vm->report_index] = JS_UNDEFINED;
    vm->report_index++;
    if (vm->report_index == vm->report_count) {
        vm->report_count = 0;
        vm->report_index = 0;
    }
    return hold(vm, reason);
}

static void free_descriptor(VM *vm, JSPropertyDescriptor *desc) {
    JS_FreeValue(vm->cx, desc->value);
    JS_FreeValue(vm->cx, desc->getter);
    JS_FreeValue(vm->cx, desc->setter);
    desc->value = desc->getter = desc->setter = JS_UNDEFINED;
}

/// Own property descriptor shaped like `Object.getOwnPropertyDescriptor`, but
/// read through QuickJS directly instead of an app-replaceable global. A
/// Proxy's trap still runs, and a missing property returns `undefined`.
Ref bsh_js_own_descriptor(VM *vm, Ref obj, Ref key) {
    if (fatal_blocked(vm)) return EXCEPTION;
    if (JS_HasException(vm->cx)) return EXCEPTION;
    JSAtom atom = JS_ValueToAtom(vm->cx, get(vm, key));
    if (!atom) return fail(vm);
    JSPropertyDescriptor desc;
    desc.flags = 0;
    desc.value = desc.getter = desc.setter = JS_UNDEFINED;
    int found = JS_GetOwnProperty(vm->cx, &desc, get(vm, obj), atom);
    JS_FreeAtom(vm->cx, atom);
    if (found < 0) return fail(vm);
    if (found == 0) return UNDEFINED;
    if (fatal_blocked(vm)) {
        free_descriptor(vm, &desc);
        return EXCEPTION;
    }
    JSValue out = JS_NewObject(vm->cx);
    if (JS_IsException(out)) {
        free_descriptor(vm, &desc);
        return fail(vm);
    }
    int accessor = (desc.flags & (JS_PROP_GETSET | JS_PROP_HAS_GET | JS_PROP_HAS_SET)) != 0;
    int ok = 1;
    if (accessor) {
        JSValue getter = desc.getter;
        desc.getter = JS_UNDEFINED;
        if (JS_DefinePropertyValueStr(vm->cx, out, "get", getter, JS_PROP_C_W_E) <= 0) ok = 0;
        if (ok) {
            JSValue setter = desc.setter;
            desc.setter = JS_UNDEFINED;
            if (JS_DefinePropertyValueStr(vm->cx, out, "set", setter, JS_PROP_C_W_E) <= 0) ok = 0;
        }
    } else if (ok) {
        JSValue value = desc.value;
        desc.value = JS_UNDEFINED;
        if (JS_DefinePropertyValueStr(vm->cx, out, "value", value, JS_PROP_C_W_E) <= 0) ok = 0;
        if (ok && JS_DefinePropertyValueStr(vm->cx, out, "writable",
                JS_NewBool(vm->cx, (desc.flags & JS_PROP_WRITABLE) != 0), JS_PROP_C_W_E) <= 0) ok = 0;
    }
    if (ok && JS_DefinePropertyValueStr(vm->cx, out, "enumerable",
            JS_NewBool(vm->cx, (desc.flags & JS_PROP_ENUMERABLE) != 0), JS_PROP_C_W_E) <= 0) ok = 0;
    if (ok && JS_DefinePropertyValueStr(vm->cx, out, "configurable",
            JS_NewBool(vm->cx, (desc.flags & JS_PROP_CONFIGURABLE) != 0), JS_PROP_C_W_E) <= 0) ok = 0;
    free_descriptor(vm, &desc);
    if (vm->fatal || vm->exhausted) {
        JS_FreeValue(vm->cx, out);
        throw_fatal(vm);
        return EXCEPTION;
    }
    if (!ok) {
        JS_FreeValue(vm->cx, out);
        return fail(vm);
    }
    return hold(vm, out);
}
