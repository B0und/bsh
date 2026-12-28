# Native Shell in Blood

This is the first executable part of the [framework rewrite](REWRITE.md). The
desktop example implements [the counter](../examples/counter/App.tsx) directly in
Blood. Its two buttons update a signed count and show the last five values, newest
first. The existing Rust toolchain remains the way to run TSX applications.

## Prerequisites and bootstrap

Install [Blood 0.0.25](https://github.com/anomalyco/blood/releases/tag/v0.0.25)
and put `blood` on `PATH`. Blood's Linux build needs glibc 2.27+, Clang 16+ and a
Haswell/Zen-or-newer CPU; this repository also needs Python 3 and a C compiler.

From a clean checkout, prepare the pinned native dependencies once:

```sh
python3 blood/prepare.py
```

`prepare.py` uses the Python standard library only. It reuses verified local
archives or Cargo's cache when present, and otherwise downloads tree-sitter,
QuickJS sources and esbuild 0.27.4 with pinned checksums. It is idempotent and
leaves complete prepared directories untouched.

Additional native libraries apply only to the packages that link them:

- `bsh.package` needs the `libsodium` development library.
- `bsh.linux` needs GTK4 4.12+ development headers and libraries (Pango,
  HarfBuzz, Cairo, GDK Pixbuf, Graphene, GLib and GIO). Its manifest lists
  standard include paths; adjust `c_flags` if GTK is installed elsewhere.
- The standalone Blood UI counter window needs the
  [Blood native UI dependencies](https://github.com/anomalyco/blood/blob/427981f4d5a53da52eaa1f70b75170bd23c2de46/pkg/ui/README.md#add-it-to-a-project):
  on Linux, wgpu-native v29, a Vulkan driver, and the Wayland, XCB, xkbcommon,
  FreeType, HarfBuzz and Fontconfig development files. A headless build can pass
  tests and still exit with code 2 when opening a window.

## Quick edit loop

Run from `blood/`. `check`, `test` and `lint` compile what they need, so no
separate compile step is required.

```sh
blood check core/color.blood
blood test core -k color --show-output
blood lint core/color.blood
```

- Use a file or package path and `-k <substring>` while iterating. Full-workspace
  commands parse every member, so another worker's in-progress parse error can
  block even focused commands.
- Run Blood commands one at a time. Parallel invocations in one checkout can
  interfere with generated state and test verdicts.
- To isolate unrelated load errors, use `python3 verify.py targeted <package...>`
  from `blood/`. It copies the selected packages and their workspace dependencies
  and keeps only the reachable `package.lock` entries for external dependencies,
  omitting `package.lock` when none are selected. Keep `blood/` files in place;
  the copy is only for verification.

### Shared Linux host guard

On the shared Linux host, opt in by wrapping any Blood command or `verify.py`
subcommand in `verify.py run --`. The wrapper takes one shared build lock, checks
`MemAvailable` (at least 6 GiB) after acquiring it, applies the 3 GiB memory cap
with no swap through `systemd-run --user --scope`, and sets a disk-backed
`TMPDIR` at `~/.cache/bsh-port/tmp`:

```sh
cd blood
export PATH=/tmp/bsh-sdk:$PATH
python3 verify.py run -- blood check core/color.blood
python3 verify.py run -- python3 verify.py targeted base
```

From the repository root, pass the runner as the command:

```sh
python3 blood/verify.py run -- python3 blood/verify.py full
```

Do not nest `run` inside `flock`, `systemd-run`, or another `run`; the wrapped
command already inherits the single lock and cgroup scope. Low memory exits 75
without running the command, and command failures propagate unchanged. Ordinary
`verify.py full`, `targeted` and `cli` usage stays portable and does not require
the guard.

## Full verification

From the repository root, with Blood on `PATH`:

```sh
python3 blood/verify.py full
```

`full` runs `blood check`, `blood lint` and `blood test` in `blood/`, then builds
`bsh.cli.main` to `blood/bsh` when the CLI entry exists. Equivalently, from
`blood/`:

```sh
blood check && blood lint && blood test
blood build bsh.cli.main -o /tmp/bsh-cli
blood build bsh.counter.main -o /tmp/bsh-counter
blood build bsh.linux.main -o /tmp/bsh-linux
blood build bsh.tui.host.main -o /tmp/bsh-tui
```

Current lint findings are advice-only and do not fail the run; warnings and
errors do. `verify.py full` was verified with 417 workspace tests passing before
later in-progress edits landed.

`verify.py targeted <package...>` runs check, lint and test in a temporary
workspace containing the named packages and their workspace dependencies. It
copies only the reachable `package.lock` entries for external dependencies of
the selected packages and omits `package.lock` when none are selected, so
subsets such as `targeted base` and `targeted core compiler` do not inherit the
locked `ui` entry. Selecting `counter` keeps the locked `ui` tree, and extra
workspace edges such as `cli` to `compiler`/`js`, `tui-host` to `tui`/`js` and
`tui` to `js` are followed transitively.

## CLI and reference bundle

Build the CLI and exercise the TSX counter headlessly:

```sh
cd blood
blood build bsh.cli.main -o bsh
export BSH_ESBUILD="$PWD/compiler/.nsh/esbuild"
./bsh build ../examples/counter/App.tsx -o /tmp/bundle.js
./bsh test ../examples/counter/App.tsx --trace --press +1 --press +1 --press '−1'
./bsh test /tmp/bsh-original/bundle.js --trace
```

`BSH_ESBUILD` must be an absolute path or a command on `PATH`; `--esbuild PATH`
may also be passed explicitly. The reference bundle is the counter bundle built
from the Rust toolchain; it is not checked in. Provide one with `--reference` or
set `BSH_REFERENCE_BUNDLE`. To check both entries at open, `+1`, `+1`, `−1`
for value, recent history order and stable button identities, run from the
repository root:

```sh
python3 blood/verify.py cli --reference /tmp/bsh-original/bundle.js
```

This verifies the headless counter path and does not compare mount item counts,
timings, pixels or native windows with the Rust trace.

## Standalone counter window

The standalone Blood UI path is separate from the Native Shell CLI path:

```sh
cd blood
blood test
blood build bsh.counter.main -o /tmp/bsh-counter
/tmp/bsh-counter
```

Its tests include a headless scene that activates both buttons. Opening the
window requires the native UI dependencies above.

### Linux with an unpacked wgpu-native SDK

Blood 0.0.25 can reject headers outside the locked UI package when a compiler
wrapper points to a temporary SDK. For this configuration, use the matching
Blood source workspace and its documented `wgpu-clang` wrapper. The following
runs from `blood/` and creates a temporary checkout. It copies the app sources
unchanged and resolves UI as a workspace member.

```sh
sdk=$(mktemp -d)
git clone --depth 1 --branch v0.0.25 https://github.com/anomalyco/blood.git "$sdk"
mkdir "$sdk/apps/bsh" "$sdk/apps/bsh-counter"
cp core/*.blood "$sdk/apps/bsh/"
cp counter/*.blood "$sdk/apps/bsh-counter/"
sed '/source: .Blood/d; /allow_callbacks:/d' counter/package.blood > "$sdk/apps/bsh-counter/package.blood"
(cd "$sdk" && BLOOD_CC=/absolute/path/to/wgpu-clang blood build bsh.counter.main -o "$sdk/counter")
"$sdk/counter"
```

The lockfile pins the UI sources. If changing compiler versions, check the UI
revision and the native callback declaration together.

## Current scope and unverified areas

Local Blood sources and tests now exist for core values, color, geometry/units,
transforms, list diff, text editing, input/keyboard, layout/styles/Tailwind,
scroll, renderer scene/measure/animation, reactive drafts, the compiler
(parser/lower/bundle), QuickJS runtime/engine/dom, base helpers, testing
discovery, package format/keys, the CLI, the Linux GTK4 adapter and portable TUI
pieces. The CLI headless counter check and standalone Blood counter scene pass in
the documented setup.

Unverified or incomplete:

- [COVERAGE.md](COVERAGE.md) records no completed migration area: only the counter
  experiment and in-progress drafts. Rust suite parity, generated artifact
  comparison and exit checks are not recorded.
- The standalone counter bypasses JSX, QuickJS, the Native Shell renderer and
  native view backends. Its tests prove only that Blood UI path.
- The CLI headless path exercises the Blood compiler, QuickJS runtime and
  renderer on the counter only; it does not establish full TSX compatibility,
  mount-batch/performance parity or desktop window behavior.
- [linux/README.md](linux/README.md) lists GTK adapter gaps (plain containers for
  several view kinds, no scrolling/editing/images/focus/keyboard/IME/accessibility
  parity, timers not scheduled, full snapshot reconciliation). No GTK parity,
  screenshot or input evidence is recorded here.
- [tui/README.md](tui/README.md) lists the TUI boundary: reusable adapter
  pieces in `bsh.tui` plus the `bsh.tui.host` raw-mode terminal host for
  pointer presses, resizes and Ctrl+C/Ctrl+Q quit with terminal restoration;
  keyboard/scroll/paste application events and capability queries remain
  unwired.
- Apple/iOS, Windows, Android, web, GPUI, full component/base coverage, packages
  and updater behavior, and real-host benchmarks remain unverified.
