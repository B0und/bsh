# bsh.tui

Portable Native Shell terminal adapter pieces in Blood, depending on `bsh`.
The reusable library is the `bsh.tui` package; the runnable terminal host is
the sibling `bsh.tui.host` package in [`../tui-host/`](../tui-host/).

## API map

- `color.blood`: `Rgb`, `Color`, `ColorDepth`, `Color.from_rgb`,
  `Color.from_hsla` (xterm 256/16 quantization from `palette.rs`).
- `cells.blood`: `CellSize`, `Rect`, `CellStyle`, `Cell`, `Buffer`,
  `Buffer.write_glyph`, `Buffer.write_text`, `Buffer.fill`, grapheme width
  helpers (`scalar_width`, `grapheme_width`, `text_width`).
- `ansi.blood`: `diff_ansi`, `AnsiTerminal`, `AnsiOptions`.
- `input.blood`: `KeyModifiers`, `MouseButton`, `MouseKind`, `MouseInput`,
  `Input`, streaming `Decoder` (`feed`, `flush`, `pending`, `in_paste`).
- `terminal.blood`: `Replies`, `Environment`, `TerminalCapabilities`,
  `parse_color`, `parse_replies`, `capabilities`, `keyboard_protocol`,
  `synchronized_output`.
- `paint.blood`: `PaintOptions`, `PaintReport`, `Buffer.paint_tree` walking
  `bsh.render.Tree` with relative frames, clipping, span styles and wide
  glyphs. `supported_features()` and `missing_features()` state this port's
  boundary explicitly.
- `hit.blood`: `press_target_at` press hit testing over a laid-out
  `bsh.render.Tree` (display, pointerEvents, clipping, last-painted-first
  children and `onPress`).
- `session.blood`: `enter_sequence`, `leave_sequence`, `SessionState`,
  `Session` raw-mode and alternate-screen lifecycle including error-path
  restoration and idempotent teardown.
- `surface.blood`: per-surface host owning one `bsh.js.Engine`, bounded cell
  grid, `Buffer`, `AnsiTerminal`, input `Decoder` and frame clock.
  `Surface.open`/`eval`/`feed`/`tick`/`resize`/`render` drive presses,
  timers and incremental output; nothing is shared between surfaces.
- `../tui-host/main.blood`: runnable `bsh.tui.host.main` host. It reads one
  bundle file, checks for a terminal, enables raw mode and alternate screen
  with mouse, paste and focus modes, decodes input through the adapter, presses
  hit targets via `Engine.press`, follows terminal resizes, advances
  `Engine.advance` on a 16 ms clock, writes diffed synchronized ANSI frames,
  and restores the terminal on normal exit, Ctrl+C/Ctrl+Q, signals, I/O errors
  and JavaScript failures. Errors are printed to stderr after restoration.

`bsh-tui` requires a terminal on stdin and stdout. Pointer presses are
translated from Cell centers using the adapter's 8 × 16 point cell size;
Ctrl+C or Ctrl+Q exits. Mouse wheel, motion, keyboard app events, paste and
focus forwarding, terminal capability queries, text selection and clipboard
are not wired to the engine yet. `bsh.js.Engine` currently exposes `press`,
`resize`, `advance` and `eval` only, so key/scroll/paste application events
remain a boundary until the engine API grows them.

## Running

The standalone host lives in the `bsh.tui.host` package:

```sh
blood build bsh.tui.host.main -o bsh-tui
./bsh-tui /path/to/bundle.js
```

## Known boundary

Implemented: terminal cell buffering and wide-cell safety, clipped tree
painting with relative coordinates, span color/weight/italic styling, color
quantization, diffed ANSI with SGR and synchronized update framing, key/mouse/
paste/focus byte decoding including kitty CSI-u and SGR/X10 mouse, startup
reply/capability detection without reading process state, session setup and
restoration, and the runnable per-surface host loop.

Left out: the full terminal-look palette/surfaces and state bands, borders and
rounded corners, overlays/menus/dialogs, scroll bars, images/canvas and kitty
graphics output, hyperlinks, selection/clipboard, Unicode wrapping/ellipsis and
alignment, keyboard/scroll/paste event forwarding to the engine, and terminal
capability queries. `PaintReport` counts ignored border/radius/z-index/
alignment/opacity inputs so callers can see what a tree asked for.
