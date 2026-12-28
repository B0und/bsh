# bsh.linux — GTK4 host for Native Shell

`bsh.linux` runs a compiled Native Shell JavaScript bundle in a native GTK4
window. `bsh.linux.main` takes one argument, the path to the bundle:

```sh
bsh-linux /path/to/bundle.js
```

It creates the surface, loads the bundle through a dedicated `bsh.js.Engine`
worker, applies the renderer tree to native GTK widgets, routes primary-button
presses back to `Engine.press(id)`, and forwards window resizes to
`Engine.resize(viewport)`.

## Scope

- **Blood owns tree behavior.** `render.blood` converts a `bsh.render.Tree` into
  a stable-id snapshot (attached nodes only, font inheritance, resolved text
  spans, CSS, hit testing). `adapter.blood` reconciles snapshots onto GTK views
  keyed by tree node id and synthesizes `bsh_linux_*` calls.
- **Native views and text.** Containers are `GtkFixed`; text is `GtkLabel`
  with Pango attributes for color, size, weight, italic, letter spacing, line
  height, alignment, wrapping, max lines and ellipsis. Background, border,
  radius, opacity, `display: none` and clipping are applied via a
  surface-prefixed CSS class per node.
- **Threads and queues.** GTK and all widget state stay on the main thread.
  A C-started pthread runs the QuickJS `Engine` and never calls GTK. The main
  thread sends commands through a bounded POD ring (64 entries) guarded by a
  mutex/condvar; the worker publishes snapshots, errors and close notices into
  a bounded `std.sync.Channel` (capacity 8, blocking producer backpressure) and
  wakes the GTK main context with a thread-safe idle source. The one-shot
  startup value (bundle source plus the only reply `Sink`) crosses to the
  worker through a `std.hot` shared box. GTK events use a bounded ring (256
  entries). `bsh_linux_worker_entry` is a `@c_fn` because `bsh.js.Native` is
  not exposed as `shareable` in this workspace.
- **Disposal.** Removed widgets are freed descendants-first so finalizing a
  container never destroys a child still tracked by the Blood view map. Graceful
  close asks the worker to stop, joins it, releases the reply channel and
  destroys the window; errors are printed to stderr and exit with status 1.

The C file (`gtk_host.c`) is deliberately only an ABI bridge: opaque per-surface
and per-widget handles, GTK object ownership, a small number of Pango/CSS
setters, the bounded queues and the pthread wrapper. It has no global mutable
state.

## Known gaps and limitations

- Snapshots are sent after every `Engine` batch that changes the tree; the
  adapter reconciles the full snapshot instead of consuming `Batch.items`
  incrementally. `Batch.items.len()` is only used to skip empty post-action
  snapshots.
- GTK does not measure layout: frames come from the renderer's layout, while
  GTK/Pango provide the visual text glyphs and may differ slightly in metrics
  and clipping.
- Only `Root`/container widgets and `Text` labels are rendered as native views.
  `Scroll`/`Input`/`Image`/`Overlay`/`Canvas`/`List` behave as plain containers
  or labels; scrolling, editing, images, drawing, shadows, transforms, focus,
  keyboard/IME, accessibility and z-index stacking (hit testing follows child
  order) are not implemented.
- Only primary-button presses and window resize/close are forwarded. Timers are
  not scheduled, so `Engine.advance` is currently not called.
- Event and command ring overflows drop entries; dropped GTK events are counted
  and reported on exit, while command-queue drops are not reported. Reply
  delivery is bounded by the channel capacity and blocks the worker when full.
- Every surface adds a display-wide CSS provider; the host currently opens one
  surface, and classes are prefixed with the surface handle so multiple
  surfaces in one process would not collide by class name.
- `Engine` work runs on a pthread entry that traps like a normal Blood program
  if an uncaught trap occurs (failures are caught and reported as `JsError`).

## Build and verify

`linux` is a member of `blood/workspace.blood`. The GTK4 development headers
and libraries are required (`gtk4` 4.12+ for
`gtk_css_provider_load_from_string`; this checkout was written against GTK
4.24). The manifest's include flags list the usual `/usr/include/...` and
`/usr/lib/<arch>` locations; adjust `c_flags` if GTK is installed elsewhere.

From the `blood/` directory:

```sh
blood check linux/
blood test linux/
blood lint linux/*.blood
blood build bsh.linux.main -o bsh-linux
./bsh-linux /path/to/bundle.js
```

To produce the bundle from the repo's counter example with the CLI:

```sh
blood build bsh.cli.main -o /tmp/bsh-cli
/tmp/bsh-cli build examples/counter/App.tsx --esbuild compiler/.nsh/esbuild -o /tmp/bundle.js
./bsh-linux /tmp/bundle.js
```

For headless validation on an X11-only display, unset `WAYLAND_DISPLAY` and set
`GDK_BACKEND=x11` before launching under Xvfb.
