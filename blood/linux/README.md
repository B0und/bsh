# bsh.linux — GTK4 host for Native Shell

`bsh.linux` runs a compiled Native Shell JavaScript bundle in a native GTK4
window. `bsh.linux.main` takes one argument, the path to the bundle:

```sh
bsh-linux /path/to/bundle.js
```

## Scope

- **Incremental tree application.** The worker sends only the renderer's
  `Batch.items` deltas (`Create`, `Insert`, `Remove`, `Delete`, `Style`, `Text`,
  `Press`, `Pointer`, `MaxLines`, `TestId`, `Label`, `Frame`). The GTK main
  thread consumes them into `UiState` (`render.blood`) and touches only the
  affected native widgets (`adapter.blood`). Empty batches do no widget or CSS
  work. Widgets keep their stable node-id identity across batches, detached
  nodes stay owned until `Delete`, and only changed node styles are added to
  the cached per-node stylesheet.
- **Native widgets and text.** Containers are `GtkFixed`, text is `GtkLabel`
  with Pango attributes for color, size, weight, italic, letter spacing, line
  height, alignment, wrapping and max lines/ellipsis, `Scroll` is a basic
  `GtkScrolledWindow` with a `GtkFixed` content box, and `Input` is a basic
  `GtkEntry`. Background, border, radius, opacity, `display: none` and clipping
  are applied through prefixed per-node CSS classes (labels/containers) and
  GTK widget visibility/overflow.
- **Threads and queues.** GTK and all widget state stay on the main thread.
  A C-started pthread runs the QuickJS `Engine` and never calls GTK. Main-thread
  commands use a bounded POD ring (64 entries) guarded by a mutex/condvar.
  Worker replies use a bounded `std.sync.Channel` (capacity 16, blocking
  producer backpressure); batches are one message each and only non-empty
  batches are sent after the initial reply. The worker publishes a reply and
  wakes the GTK main context with a thread-safe GLib idle source; the main
  loop blocks in GLib rather than spinning. The one-shot startup value (bundle
  source plus the only reply `Sink`) crosses to the worker through a `std.hot`
  shared box. GTK events use a bounded ring (256 entries).
- **Clock and timers.** The worker reads the native monotonic clock
  (`bsh_linux_monotonic_us`) and calls `Engine.advance(elapsed_ms)` as time
  passes. Its command wait is a `pthread_cond_timedwait` bounded by a 16 ms
  tick on the same monotonic clock, so timers and animation frames advance
  without polling the GTK main loop. The GTK thread never waits for JavaScript
  during input, resize or painting; on close it posts `CMD_SHUTDOWN`, keeps
  draining replies, and joins the worker only after the worker has reported
  `Closed` and finished.
- **Press hit testing.** Presses are hit-tested in `render.blood` from the
  incremental state (innermost pressable node, clipping and `pointerEvents`
  rules), accounting for the current native scroll offsets of `Scroll`
  ancestors. The matched node id is posted to the worker and dispatched with
  `Engine.press(id)`.
- **Disposal.** Removed widgets are detached without being destroyed until
  `Delete`; deleted subtrees are freed descendants-first. `View.dispose` frees
  every live widget before the surface closes, and graceful close returns the
  worker result and destroys the window. Errors print to stderr and exit 1.

The C file (`gtk_host.c`) is deliberately only an ABI bridge: opaque per-surface
and per-widget handles, GTK object ownership, bounded queues, the monotonic
clock and pthread wrapper, and small Pango/CSS setters. It has no global mutable
state.

## Known gaps and remaining engine API dependencies

`bsh.js.Engine` currently exposes only `open`, `eval`, `press(id)`,
`resize(viewport)`, `advance(millis)` and `close`. The host does not invent
results for APIs the engine does not provide yet:

- **No timer/frame next-deadline query.** The worker advances `Engine.advance`
  at a bounded 16 ms monotonic cadence while waiting for commands, instead of
  sleeping exactly until the next timer or animation frame. An engine API that
  reports the next due timer/frame would remove those idle wakeups.
- **No scroll route.** `Scroll` renders as a basic native `GtkScrolledWindow`
  and native scrolling works visually; hit testing reads GTK's current scroll
  offsets. The engine receives no scroll offset/content-size callbacks and JS
  cannot drive or observe scrolling yet, so `scrollTo`, sticky cells, snap,
  indicators and JS `onScroll` semantics are pending an engine scroll API.
- **No input route.** `Input` renders as a basic `GtkEntry`; engine props for
  value/placeholder/editing/`onChange`/caret/selection and a native-to-engine
  text edit route are missing, so edits are local to the widget and are not
  synchronized with JS. Multi-line text views, IME and spell checking await the
  engine input API.
- **Only primary-button press and window resize/close events are routed.**
  Pointer move/enter/leave/up, wheel, keyboard, focus, accessibility actions
  and touch are not forwarded. The engine has no press-down/up, hover, key,
  scroll or text routes to receive them.
- **Kinds without native views.** `Image`, `Overlay`, `Canvas`, `List` and
  other non-rendered kinds behave as containers/plain layout nodes; images,
  canvas drawing, shadows, transforms, z-index ordering, animations other than
  timer-driven engine changes, focus, keyboard/IME and accessibility are not
  implemented in this GTK host.
- **Text metrics.** GTK/Pango provide the visual glyphs from the renderer's
  layout frames and spans, but GTK does not measure layout and Pango metrics
  may differ slightly from the engine's measurements/clipping.
- **Event and command ring overflows.** Dropped GTK events are counted and
  reported on exit; command-queue drops are counted in C but not yet reported.
  Reply delivery is bounded by the channel capacity and blocks the worker when
  full, never the GTK thread.
- **Single surface.** Every surface adds a display-wide CSS provider; the host
  opens one surface and prefixes classes with the surface handle.
- **Worker traps.** `bsh_linux_worker_entry` is a `@c_fn` needed because
  `bsh.js.Native` is not shareable in this workspace. Uncaught worker traps end
  the worker and are reported as an error by the main loop; JS exceptions in
  turns are caught and reported as errors.

## Build and verify

`linux` is a member of `blood/workspace.blood`. The GTK4 development headers
and libraries are required (`gtk4` 4.12+ for
`gtk_css_provider_load_from_string`; this checkout was written against GTK
4.24). Blood 0.0.25 `Link` metadata is a static allowlist with no pkg-config
field or variable interpolation, so the manifest lists the system-prefix
`pkg-config --cflags gtk4` include paths, including the Debian/Ubuntu
multiarch `glib-2.0` path. Alternate prefixes need a compiler/tooling hook:
add `pkg_config: ["gtk4"]` to `Link` parsing and merge
`pkg-config --cflags/--libs` in `native_link`/`native` (or wrap Clang through
`BLOOD_CC` to append those flags for `gtk_host.c`); keep the static list as
the default fallback so direct `blood build bsh.linux.main` still works.

From the `blood/` directory:

```sh
blood check linux/
blood test linux/
blood lint linux/*.blood
blood build bsh.linux.main -o bsh-linux
./bsh-linux /path/to/bundle.js
```

Real GTK behavior tests run the built host under private Xvfb displays
(`Xvfb`, `xdotool`, `libX11` and ImageMagick `import` are required):

```sh
python3 linux/gtk_integration_tests.py --host /path/to/bsh-linux
```

To produce the bundle from the repo's counter example with the CLI:

```sh
blood build bsh.cli.main -o /tmp/bsh-cli
/tmp/bsh-cli build examples/counter/App.tsx --esbuild compiler/.nsh/esbuild -o /tmp/bundle.js
./bsh-linux /tmp/bundle.js
```

Set `BSH_LINUX_TRACE=1` to print batch/item/widget-update counts and apply
timing on stderr at exit. For headless validation on an X11-only display, unset
`WAYLAND_DISPLAY` and set `GDK_BACKEND=x11` before launching under Xvfb.
