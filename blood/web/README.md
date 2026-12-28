# bsh.web — browser rendering boundary for Blood

`bsh.web` is a Blood 0.0.25 `wasm32-unknown-unknown` boundary around the
headless `bsh.render.Tree` renderer, aimed at the browser backing of Native
Shell. It owns the shadow tree, typed input validation, layout, choice of
mount items and incremental batch encoding. The only JavaScript is a small
host ABI (`host.js`) that copies bytes across linear memory, applies mount
items to real DOM nodes and forwards a press event; no tree, layout or style
decision is made there.

The package lives under `blood/web/`. The committed branch contains only this
package; add `"web"` to `blood/workspace.blood` when integrating it with the
Blood rewrite.

## Build and verify

From a checkout that contains the Blood workspace (core `bsh` package plus
this `web` member):

```sh
blood check web
blood test web
blood lint web
blood build bsh.web --target wasm32-unknown-unknown --emit cdylib -o web/bsh-web.wasm
node web/browser.test.mjs
```

The browser test starts a local HTTP server, opens `web.wasm` and `host.js` in
headless Chromium, renders a small counter, clicks its button through a real
DOM event, checks that the click crosses Wasm as a validated press event, and
checks the incremental text update and resize relayout in the live DOM. It
also exercises invalid style input, transactional renderer rejection, press
rejection on a non-pressable node and class/style output. Set `CHROMIUM` to
select another Chromium executable; otherwise `chromium` on `PATH` is used.

On this ARM64 environment, run heavy Blood/Chromium commands serially under
the shared lock and memory cap, for example:

```sh
TMPDIR=$HOME/.cache/bsh-port/tmp \
XDG_CACHE_HOME=$HOME/.cache/bsh-port/tmp/xdg-cache \
flock $HOME/.cache/bsh-port/build.lock \
systemd-run --user --scope --quiet \
  -p MemoryMax=3G -p MemoryHigh=2304M -p MemorySwapMax=0 -- \
  $HOME/.cache/bsh-port/sdk/blood test web
```

No Rust build is involved.

## Architecture

- `Session` (`main.blood`) holds one `bsh.render.Tree`, its viewport, a
  `Vec<bsh.render.Op>` staging queue, a `ClassTable`, and output buffers for
  the latest mount batch, press event and error. Sessions live in
  `std.hot` boxes; JavaScript receives an opaque `u64` handle. Multiple
  sessions can coexist in one Wasm instance.
- Every exported staging call is a typed native operation:
  `bsh_web_create(id, kind)`, `bsh_web_style(id, packet)`,
  `bsh_web_text(id, text)`, `bsh_web_press(id, enabled)`,
  `bsh_web_test_id`, `bsh_web_label`, `bsh_web_max_lines`,
  `bsh_web_pointer`, `bsh_web_insert(parent, child, before)`,
  `bsh_web_remove(parent, child)`, `bsh_web_delete(id)`. Input is converted
  into `bsh.render.Op`; invalid kinds/pointers/UTF-8/style values are
  rejected before staging and return a non-zero status with an error buffer.
  `bsh_web_discard` drops a pending batch.
- `bsh_web_commit` calls `bsh.render.Tree.commit(ops, viewport)`.
  `Tree.commit` validates the whole operation list before touching the tree,
  folds text, lays out and returns only changed `bsh.render.Mount` items. The
  staging queue is cleared on either success or failure; failed validation
  leaves the tree bit-for-bit unchanged. `bsh_web_resize` sets the viewport
  and commits a relayout (the pending batch is included if any).
- `bsh_web_press_event(id)` validates that a live attached node accepts
  presses (recorded from `Mount::Press` state in the tree) and returns a
  `{"type":"press","id":N}` event in the event buffer. This is the inbound
  event boundary; the host/controller decides what operation to stage next.
- Output is copied through caller-allocated Wasm memory:
  `bsh_web_batch_len`/`bsh_web_batch_write`,
  `bsh_web_event_len`/`bsh_web_event_write`,
  `bsh_web_error_len`/`bsh_web_error_write`. All exports use only numbers,
  booleans, opaque handles and byte slices; no browser value handles are
  needed. The module exports its `memory`, `blood_alloc`, `blood_free` and
  `__wasm_call_ctors`. It imports nothing.
- Status values are exported in `protocol.blood`: `0` ok, `1` invalid
  session, `2` invalid input, `3` style error, `4` render error, `5` not
  pressable. Callers read the error string for the diagnostic.
  `bsh_web_protocol_version()` returns `1`.

## Typed style packet

`bsh_web_style(session, id, bytes)` accepts a flat list of style properties
so one invalid property rejects the whole style operation without partial
writes. All integers are little-endian:

```
u32 entry_count                    (<= 1024)
entry*:
  u16 key_len                      (1..=256)
  key bytes                        (UTF-8)
  value:
    u8 value_kind
      0 = number: f64 (8 bytes)
      1 = text: u32 byte_len (<= 65536) + UTF-8 bytes
      2 = bool: u8 0 or 1
      3 = list: u32 item_count (<= 1024) + item*
      4 = object: u32 field_count (<= 1024) +
                  (u16 key_len (1..=256) + UTF-8 key bytes + value)*
      5 = null: no payload
    value bytes (list/object items are tagged values, recursively, depth <= 32)
```

Keys and values are decoded in Blood and applied with
`bsh.render.Style.set(key, StyleValue)` from core Blood, so the same property
names and validation as the renderer are used, including the list, object and
null `StyleValue` forms used by transforms, shadows, gradients and resets.
`host.js` packs JS numbers, strings, booleans, nulls, arrays and plain objects
into this packet; it does not interpret style semantics. Truncated packets,
invalid UTF-8, unknown tags, entry/key/text/item/depth limits, unknown
properties and trailing bytes are rejected. `Session` stores no partial style
on failure.

## Mount-batch output and protocol reuse

Batch items are JSON arrays, encoded in Blood from `bsh.render.Mount` in
`batch.blood`:

| Item | Shape | Source |
| --- | --- | --- |
| create | `["c", id, kind]` | NSH `encode.rs` / `nsh.js` (same short name and kind names) |
| insert | `["i", parent, child, before|null]` | NSH protocol |
| remove | `["r", id]` | NSH protocol |
| delete | `["d", id]` | NSH protocol |
| frame | `["f", id, x, y, w, h]` | NSH protocol |
| class definition | `["css", name, css]` | NSH shared class protocol (`nsh-` + 8 hex FNV-1a of CSS text) |
| style | `["s", id, class, null]` | NSH protocol (border/tint/transform slots are null here) |
| text | `["t", id, cx, cy, w, h, runs, styles, null, null, null]` | NSH `t` shape: runs `[x, y, text, styleIndex, start]`, `styles` class names |
| events | `["e", id, ["onPress"]]` or `["e", id, []]` | NSH event-name list |
| view props | `["vp", id, {"testID": ...}]` etc. | NSH `vp` op, but a partial patch merged by the host |
| label | `["al", id, label]` | NSH protocol |

The serializer emits the same `css`-before-first-use class scheme as
`crates/nsh-platform-web/src/encode.rs`, so style classes are shared across
nodes and batches without a parallel style protocol. It does not define or
copy the old numeric `nsh_browser_call` operation table (300..318): input is
typed named exports into Blood, and mount output keeps the existing NSH
browser-facing short names and field order. Blood's `Kind` maps to the
existing kind strings (`view`, `text`, `scroll`, `input`, `image`, `canvas`);
`overlay` and `list` are extensions where NSH has no same-named kind.
`host.js` dispatches by `op_<name>` exactly like `nsh.js`'s `Player` mounter.

Important deviations from the full Rust web mounter (documented, not hidden):

- `vp` is a partial merge (`host.js` keeps prior props) rather than a full
  `ViewProps` replacement, because `bsh.render` emits test id, line limit and
  pointer events as separate mount items.
- `t`'s run positions are computed by Blood using the headless measurement's
  0.55 * font-size advance on one line. Wrapping, bidi run ordering, caret
  metrics, selection, accessibility labels on runs and `maxLines` clipping are
  not implemented; `maxLines` is surfaced as a DOM data attribute only.
- No `uncss`/release is emitted, so a session's shared CSS class table keeps
  classes for its lifetime.
- `s` does not implement NSH's border overlay, tint, transforms, shadows,
  gradients or transitions. Blood's current `Style` only carries layout,
  font/paint, background/border/radius/opacity/clip/z-index fields.
- `op_r` detaches a node and `op_d` deletes it, matching NSH semantics; a
  detached node can be inserted again.

## Browser host (`host.js`)

`loadWeb(source)` compiles/instantiates the module (bytes, module, URL or
`Response` path), calls `__wasm_call_ctors()` and returns a runtime with
`open(width, height)`. A `WebSurface` exposes the typed operations, `commit`,
`resize`, `pressEvent`, `discard`, `takeBatch`, `takeEvent`, `takeError`,
`pendingLength` and `close`.

`mountDom(root, surface, { onEvent, onError })` creates a real DOM tree under
`root` (treated as Blood root id `1`), injects a base stylesheet, applies
batch items, updates text span nodes in place for incremental `t` items, and
attaches a click listener when `e` enables `onPress`. On a click it calls
`surface.pressEvent(id)`; on success it passes the decoded event to `onEvent`.
A controller can then stage new ops (`surface.text(...)`), `commit()`,
`takeBatch()` and apply the returned batch. This is the exact path exercised
by `browser.test.mjs`.

## Integration steps

1. Add `"web"` to the `members` list in `blood/workspace.blood` and run
   `blood check web && blood test web && blood lint web`.
2. Build `bsh.web` for `wasm32-unknown-unknown` with `--emit cdylib` (memory
   is exported by default; no custom linker flags are required). Check the
   export list contains `bsh_web_*`, `memory`, `blood_alloc`, `blood_free`
   and `__wasm_call_ctors`.
3. In the browser page, import `loadWeb` and `mountDom` from `host.js` (or
   port the same thin ABI calls into the eventual Blood browser host),
   open a surface with the container's CSS size, and mount it on the page.
4. Wire the future Blood engine/app output to the typed `WebSurface` calls:
   each engine operation should become the matching typed call, then one
   `commit()` per turn, then apply `takeBatch()` items to the DOM. Route DOM
   press events through `pressEvent()` and dispatch the returned event to
   the native/Blood handler; its resulting ops produce the next incremental
   batch.
5. The host container (`root`) supplies the surface's CSS size; Blood root id `1` has no frame/style item of its own and is treated as the positioned container for id `1`'s children.
6. For parity work, reuse the `c`/`i`/`r`/`d`/`f`/`css`/`s`/`t`/`e`/`vp`/`al`
   names and CSS-class protocol as above, and compare batch items against
   `nsh test --trace` / `browser-check.py` fixtures. Replace `host.js`'s text
   approximation and partial `vp` handling with the full mounter once the
   Blood layout engine exposes line-run geometry and text props.
7. Run `node web/browser.test.mjs <built wasm>` in CI (Chromium is the only
   runtime dependency of the test harness), and keep the Blood tests in
   `web_tests.blood` as the fast validation checks.

## Known browser limitations

- This package is a rendering boundary, not an app runtime: there is no
  JSX/TSX compiler, reactive graph, module loader, DOM API bridge, fetch,
  storage, timer or socket layer here. App state/controllers in the test are
  driven by the caller; putting them in Blood is the next layer.
- Only primary pointer presses via a DOM `click` are routed. Hover/focus/
  blur/keyboard/IME/input/scroll/touch/gesture events, `EventPayload` data
  other than the validated press id, and the full NSH event mask are not
  implemented.
- Text is DOM text spans with Blood's approximate horizontal run offsets;
  browser font measurement, line breaking, RTL/bidi, cursive joining,
  selection, copy and IME are not equal to the full Rust web runtime.
- Images, canvas, WebView, video, shaders, GPU views, overlays/modals,
  scrolling, virtualization, animation graph, transitions, spring layout
  animation and native animation handoff are not rendered by this subset;
  their tree kinds (if created) are plain containers in `host.js`.
- Accessibility is limited to `aria-label` from `Mount::Label` and
  `data-testid` from `TestId`; roles, focus order and live regions are not
  driving DOM behavior.
- Style decoding accepts the current Blood core `StyleValue` schema
  (number, text, bool, list, object and null) and validates it with
  `Style.set`. The CSS serializer still renders the original field subset:
  flex/grid display, direction/wrap/alignment, gaps, padding/margin/inset,
  sizes, aspect ratio, font metrics/colors/alignment, background, border,
  radius, opacity, clip and z-index. Transforms, shadows, gradients, filters,
  blend modes, background images, transitions and CSS variable-driven tokens
  are parsed into `Style` but not serialized to browser CSS yet.
- Host byte slices must point to valid Wasm memory for their declared length
  (the JavaScript wrapper allocates with `blood_alloc` and frees after each
  call). Malformed contents inside a valid slice are rejected as errors; an
  invalid pointer can still trap the Wasm instance, as with any raw ABI.
- The class table and text run styles persist for a session lifetime; there
  is no class-release GC. Batches are JSON strings, not a compact binary
  encoding, and the host reparses them per commit.
