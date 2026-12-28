// Minimal browser host ABI for bsh.web (Blood 0.0.25 wasm32-unknown-unknown).
//
// This module owns only what JavaScript must own: loading the Wasm module,
// copying UTF-8/bytes across linear memory, and applying the mount batch and
// two events to real DOM nodes. State, validation, layout, diffing and batch
// output stay in Blood (`web/*.blood`).

const encoder = new TextEncoder();
const decoder = new TextDecoder("utf-8", { fatal: true });

export async function loadWeb(source) {
  let module;
  if (source instanceof WebAssembly.Module) {
    module = source;
  } else if (source instanceof ArrayBuffer || ArrayBuffer.isView(source)) {
    module = await WebAssembly.compile(source);
  } else if (typeof Response !== "undefined" && source instanceof Response) {
    if (!source.ok) throw new Error(`could not load wasm response: ${source.status}`);
    module = await WebAssembly.compile(await source.arrayBuffer());
  } else {
    const url = source instanceof URL ? source.href : String(source);
    const response = await fetch(url);
    if (!response.ok) throw new Error(`could not load ${url}: ${response.status}`);
    module = await WebAssembly.compile(await response.arrayBuffer());
  }
  const instance = await WebAssembly.instantiate(module, {});
  const wasm = instance.exports;
  if (typeof wasm.__wasm_call_ctors === "function") wasm.__wasm_call_ctors();
  return new WebRuntime(wasm);
}

class WebRuntime {
  constructor(wasm) {
    this.wasm = wasm;
    this.protocolVersion = wasm.bsh_web_protocol_version() >>> 0;
  }

  _memory() {
    return new Uint8Array(this.wasm.memory.buffer);
  }

  _withBytes(bytes, call) {
    if (bytes.length === 0) return call(0, 0);
    const ptr = this.wasm.blood_alloc(bytes.length, 1) >>> 0;
    if (ptr === 0) throw new RangeError("bsh.web: wasm allocation failed");
    try {
      this._memory().set(bytes, ptr);
      return call(ptr, bytes.length);
    } finally {
      this.wasm.blood_free(ptr, bytes.length);
    }
  }

  _withString(text, call) {
    return this._withBytes(encoder.encode(text), call);
  }

  _readBuffer(lenFn, writeFn) {
    const length = lenFn() >>> 0;
    if (length === 0) return "";
    const ptr = this.wasm.blood_alloc(length, 1) >>> 0;
    if (ptr === 0) throw new RangeError("bsh.web: wasm allocation failed");
    try {
      const written = writeFn(ptr, length) >>> 0;
      return decoder.decode(this._memory().slice(ptr, ptr + written));
    } finally {
      this.wasm.blood_free(ptr, length);
    }
  }

  /** Open one rendering surface; width/height are CSS pixels. */
  open(width, height) {
    const handle = this.wasm.bsh_web_open(width, height);
    if (handle === 0n) throw new RangeError("bsh.web: invalid viewport");
    return new WebSurface(this, handle);
  }
}

// Typed style object -> style property packet consumed by stylewire.blood.
// The packet covers every `bsh.render.StyleValue` variant: number, string,
// boolean, null, list and object. Semantic validation lives in Blood's
// `bsh.render.Style.set`.
const STYLE_LIMITS = Object.freeze({
  entries: 1024,
  keyBytes: 256,
  textBytes: 65536,
  items: 1024,
  depth: 32,
});

function encodeStyleValue(value, depth) {
  if (depth > STYLE_LIMITS.depth) {
    throw new RangeError("bsh.web: style value nesting is too deep");
  }
  if (typeof value === "number") {
    const payload = new Uint8Array(8);
    new DataView(payload.buffer).setFloat64(0, value, true);
    return { tag: 0, payload };
  }
  if (typeof value === "string") {
    const text = encoder.encode(value);
    if (text.length > STYLE_LIMITS.textBytes) {
      throw new RangeError("bsh.web: style text too long");
    }
    const payload = new Uint8Array(4 + text.length);
    new DataView(payload.buffer).setUint32(0, text.length, true);
    payload.set(text, 4);
    return { tag: 1, payload };
  }
  if (typeof value === "boolean") {
    return { tag: 2, payload: new Uint8Array([value ? 1 : 0]) };
  }
  if (value === null) {
    return { tag: 5, payload: new Uint8Array(0) };
  }
  if (Array.isArray(value)) {
    if (value.length > STYLE_LIMITS.items) {
      throw new RangeError("bsh.web: too many style list items");
    }
    const items = value.map(item => encodeStyleValue(item, depth + 1));
    let length = 4;
    for (const item of items) length += 1 + item.payload.length;
    const payload = new Uint8Array(length);
    new DataView(payload.buffer).setUint32(0, items.length, true);
    let at = 4;
    for (const item of items) {
      payload[at++] = item.tag;
      payload.set(item.payload, at);
      at += item.payload.length;
    }
    return { tag: 3, payload };
  }
  if (typeof value === "object") {
    const proto = Object.getPrototypeOf(value);
    if (proto !== Object.prototype && proto !== null) {
      throw new TypeError("bsh.web: style object value must be a plain object");
    }
    const fields = [];
    for (const [key, fieldValue] of Object.entries(value)) {
      if (fieldValue === undefined) continue;
      const keyBytes = encoder.encode(key);
      if (keyBytes.length === 0 || keyBytes.length > STYLE_LIMITS.keyBytes) {
        throw new RangeError(`bsh.web: invalid style object key ${JSON.stringify(key)}`);
      }
      const encoded = encodeStyleValue(fieldValue, depth + 1);
      fields.push({ keyBytes, tag: encoded.tag, payload: encoded.payload });
    }
    if (fields.length > STYLE_LIMITS.items) {
      throw new RangeError("bsh.web: too many style object fields");
    }
    let length = 4;
    for (const field of fields) {
      length += 2 + field.keyBytes.length + 1 + field.payload.length;
    }
    const payload = new Uint8Array(length);
    const view = new DataView(payload.buffer);
    view.setUint32(0, fields.length, true);
    let at = 4;
    for (const field of fields) {
      view.setUint16(at, field.keyBytes.length, true);
      at += 2;
      payload.set(field.keyBytes, at);
      at += field.keyBytes.length;
      payload[at++] = field.tag;
      payload.set(field.payload, at);
      at += field.payload.length;
    }
    return { tag: 4, payload };
  }
  throw new TypeError("bsh.web: unsupported style value");
}

export function encodeStylePacket(style) {
  if (style === null || typeof style !== "object" || Array.isArray(style)) {
    throw new TypeError("bsh.web: style must be a plain object");
  }
  const proto = Object.getPrototypeOf(style);
  if (proto !== Object.prototype && proto !== null) {
    throw new TypeError("bsh.web: style must be a plain object");
  }
  const entries = [];
  let length = 4;
  for (const [key, value] of Object.entries(style)) {
    if (value === undefined) continue;
    const keyBytes = encoder.encode(key);
    if (keyBytes.length === 0 || keyBytes.length > STYLE_LIMITS.keyBytes) {
      throw new RangeError(`bsh.web: invalid style key ${JSON.stringify(key)}`);
    }
    const encoded = encodeStyleValue(value, 0);
    entries.push({ keyBytes, tag: encoded.tag, payload: encoded.payload });
    length += 2 + keyBytes.length + 1 + encoded.payload.length;
  }
  if (entries.length > STYLE_LIMITS.entries) {
    throw new RangeError("bsh.web: too many style entries");
  }
  const out = new Uint8Array(length);
  const view = new DataView(out.buffer);
  view.setUint32(0, entries.length, true);
  let at = 4;
  for (const { keyBytes, tag, payload } of entries) {
    view.setUint16(at, keyBytes.length, true);
    at += 2;
    out.set(keyBytes, at);
    at += keyBytes.length;
    out[at++] = tag;
    out.set(payload, at);
    at += payload.length;
  }
  return out;
}

export class WebSurface {
  constructor(runtime, handle) {
    this.runtime = runtime;
    this.wasm = runtime.wasm;
    this.handle = handle;
    this.closed = false;
  }

  _live() {
    if (this.closed) throw new Error("bsh.web: surface is closed");
    return this.handle;
  }

  close() {
    this._live();
    const status = this.wasm.bsh_web_close(this.handle) >>> 0;
    if (status === 0) this.closed = true;
    return status;
  }

  create(id, kind) {
    return this.runtime._withString(kind, (p, n) =>
      this.wasm.bsh_web_create(this._live(), id >>> 0, p, n) >>> 0);
  }

  style(id, style) {
    const packet = encodeStylePacket(style);
    return this.runtime._withBytes(packet, (p, n) =>
      this.wasm.bsh_web_style(this._live(), id >>> 0, p, n) >>> 0);
  }

  text(id, content) {
    return this.runtime._withString(content, (p, n) =>
      this.wasm.bsh_web_text(this._live(), id >>> 0, p, n) >>> 0);
  }

  press(id, enabled) {
    return this.wasm.bsh_web_press(this._live(), id >>> 0, enabled ? 1 : 0) >>> 0;
  }

  testId(id, value) {
    return this.runtime._withString(value, (p, n) =>
      this.wasm.bsh_web_test_id(this._live(), id >>> 0, p, n) >>> 0);
  }

  label(id, value) {
    return this.runtime._withString(value, (p, n) =>
      this.wasm.bsh_web_label(this._live(), id >>> 0, p, n) >>> 0);
  }

  maxLines(id, count) {
    return this.wasm.bsh_web_max_lines(this._live(), id >>> 0, count >>> 0) >>> 0;
  }

  pointer(id, value) {
    return this.runtime._withString(value, (p, n) =>
      this.wasm.bsh_web_pointer(this._live(), id >>> 0, p, n) >>> 0);
  }

  insert(parent, child, before = 0) {
    return this.wasm.bsh_web_insert(
      this._live(), parent >>> 0, child >>> 0, before >>> 0) >>> 0;
  }

  remove(parent, child) {
    return this.wasm.bsh_web_remove(this._live(), parent >>> 0, child >>> 0) >>> 0;
  }

  delete(id) {
    return this.wasm.bsh_web_delete(this._live(), id >>> 0) >>> 0;
  }

  commit() {
    return this.wasm.bsh_web_commit(this._live()) >>> 0;
  }

  discard() {
    return this.wasm.bsh_web_discard(this._live()) >>> 0;
  }

  resize(width, height) {
    return this.wasm.bsh_web_resize(this._live(), width, height) >>> 0;
  }

  pressEvent(id) {
    return this.wasm.bsh_web_press_event(this._live(), id >>> 0) >>> 0;
  }

  pendingLength() {
    return this.wasm.bsh_web_pending_len(this._live()) >>> 0;
  }

  takeBatch() {
    const text = this.runtime._readBuffer(
      () => this.wasm.bsh_web_batch_len(this._live()),
      (p, n) => this.wasm.bsh_web_batch_write(this._live(), p, n));
    return text === "" ? [] : JSON.parse(text);
  }

  takeEvent() {
    const text = this.runtime._readBuffer(
      () => this.wasm.bsh_web_event_len(this._live()),
      (p, n) => this.wasm.bsh_web_event_write(this._live(), p, n));
    return text === "" ? null : JSON.parse(text);
  }

  takeError() {
    return this.runtime._readBuffer(
      () => this.wasm.bsh_web_error_len(this._live()),
      (p, n) => this.wasm.bsh_web_error_write(this._live(), p, n));
  }
}

/**
 * Apply Blood's mount batches to real browser DOM nodes. `root` is the
 * surface container (Blood root id 1). `onEvent` receives press events after
 * they cross the Wasm boundary; `onError` receives validation/render errors.
 */
export function mountDom(root, surface, { onEvent, onError } = {}) {
  const doc = root.ownerDocument ?? document;
  root.classList.add("nsh-root");
  const sheet = doc.createElement("style");
  sheet.dataset.bshWeb = "";
  sheet.textContent = [
    ".nsh-root{position:relative;overflow:hidden;}",
    ".nsh-v{position:absolute;box-sizing:border-box;}",
    ".nsh-run{position:absolute;white-space:pre;line-height:normal;}",
    ".nsh-box-none{pointer-events:none;}",
    ".nsh-box-none > *{pointer-events:auto;}",
    ".nsh-box-only > *{pointer-events:none;}",
  ].join("");
  doc.head.append(sheet);

  const views = new Map();
  const rootState = {
    el: root, kind: "root", styleName: null, events: new Set(), props: {},
    runs: [], clickBound: false,
  };
  views.set(1, rootState);
  const defined = new Set();

  const stateOf = id => {
    const state = views.get(id);
    if (!state) throw new Error(`bsh.web: unknown node ${id}`);
    return state;
  };
  const defineClass = (name, css) => {
    if (defined.has(name)) return;
    defined.add(name);
    sheet.textContent += `.${name}.${name}{${css}}`;
  };
  const applyVp = (state, patch) => {
    state.props = { ...state.props, ...patch };
    const props = state.props;
    if ("testID" in patch) {
      if (props.testID == null) delete state.el.dataset.testid;
      else state.el.dataset.testid = String(props.testID);
    }
    if ("maxLines" in patch) {
      if (props.maxLines == null) delete state.el.dataset.maxLines;
      else state.el.dataset.maxLines = String(props.maxLines);
    }
    if ("pointerEvents" in patch) {
      const pe = props.pointerEvents;
      state.el.classList.toggle("nsh-box-none", pe === "box-none");
      state.el.classList.toggle("nsh-box-only", pe === "box-only");
      if (pe === "auto" || pe == null) state.el.style.pointerEvents = "";
      else state.el.style.pointerEvents = "none";
      if (pe == null) delete state.el.dataset.pointerEvents;
      else state.el.dataset.pointerEvents = pe;
    }
  };

  const mounter = {
    apply(batch) {
      for (const item of batch) {
        const method = this[`op_${item[0]}`];
        if (!method) throw new Error(`bsh.web: unknown mount item ${item[0]}`);
        method.call(this, item);
      }
      return batch.length;
    },
    op_css([, name, css]) {
      defineClass(name, css);
    },
    op_c([, id, kind]) {
      const el = doc.createElement("div");
      el.className = "nsh-v";
      el.dataset.nodeId = String(id);
      el.dataset.kind = kind;
      views.set(id, {
        el, kind, styleName: null, events: new Set(), props: {},
        runs: [], clickBound: false,
      });
    },
    op_i([, parentId, childId, beforeId]) {
      const parent = stateOf(parentId).el;
      const child = stateOf(childId).el;
      const before = beforeId == null ? null : stateOf(beforeId).el;
      parent.insertBefore(child, before && before.parentNode === parent ? before : null);
    },
    op_r([, id]) {
      const el = stateOf(id).el;
      if (el.parentNode) el.parentNode.removeChild(el);
    },
    op_d([, id]) {
      const state = views.get(id);
      if (!state) return;
      if (state.el.parentNode) state.el.parentNode.removeChild(state.el);
      views.delete(id);
    },
    op_f([, id, x, y, w, h]) {
      const state = stateOf(id);
      Object.assign(state.el.style, {
        left: `${x}px`, top: `${y}px`, width: `${w}px`, height: `${h}px`,
      });
      state.frame = [x, y, w, h];
    },
    op_s([, id, className]) {
      const state = stateOf(id);
      state.styleName = className;
      state.el.className = className ? `nsh-v ${className}` : "nsh-v";
    },
    op_t([, id, cx, cy, w, h, runs, styles]) {
      const state = stateOf(id);
      const el = state.el;
      while (state.runs.length < runs.length) {
        const span = doc.createElement("span");
        span.className = "nsh-run";
        el.append(span);
        state.runs.push(span);
      }
      while (state.runs.length > runs.length) {
        state.runs.pop().remove();
      }
      const styleList = styles ?? [];
      for (let i = 0; i < runs.length; i++) {
        const [x, y, text, styleIndex, start] = runs[i];
        const span = state.runs[i];
        const className = styleList[styleIndex];
        const nextClass = className ? `nsh-run ${className}` : "nsh-run";
        if (span.className !== nextClass) span.className = nextClass;
        if (span.textContent !== text) span.textContent = text;
        span.style.left = `${cx + (x ?? 0)}px`;
        span.style.top = `${cy + (y ?? 0)}px`;
        if (start != null) span.dataset.start = String(start);
      }
    },
    op_e([, id, events]) {
      const state = stateOf(id);
      state.events = new Set(events);
      if (!state.clickBound && state.events.has("onPress")) {
        state.clickBound = true;
        state.el.addEventListener("click", () => {
          if (!state.events.has("onPress")) return;
          const status = surface.pressEvent(id);
          if (status !== 0) {
            onError?.(status, surface.takeError());
            return;
          }
          onEvent?.(surface.takeEvent());
        });
      }
    },
    op_vp([, id, props]) {
      applyVp(stateOf(id), props);
    },
    op_al([, id, label]) {
      const el = stateOf(id).el;
      if (label == null) el.removeAttribute("aria-label");
      else el.setAttribute("aria-label", String(label));
    },
    state(id) {
      return views.get(id);
    },
  };
  return mounter;
}
