# bsh.tui

Portable Native Shell terminal adapter pieces in Blood, depending on `bsh`.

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

## Known boundary

Implemented: terminal cell buffering and wide-cell safety, clipped tree
painting with relative coordinates, span color/weight/italic styling, color
quantization, diffed ANSI with SGR and synchronized update framing, key/mouse/
paste/focus byte decoding including kitty CSI-u and SGR/X10 mouse, and startup
reply/capability detection without reading process state.

Left out: the full terminal-look palette/surfaces and state bands, borders and
rounded corners, overlays/menus/dialogs, scroll bars, images/canvas and kitty
graphics output, hyperlinks, selection/clipboard, Unicode wrapping/ellipsis and
alignment, engine/mount integration, and the raw-mode alternate-screen host
session and restoration. `PaintReport` counts ignored border/radius/z-index/
alignment/opacity inputs so callers can see what a tree asked for.
