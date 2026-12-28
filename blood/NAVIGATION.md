# Finding a Native Shell port

Start at the repository root. Read the [Rust map](../docs/dev/repository-map.md)
for ownership and [coverage inventory](COVERAGE.md) for missing work and exit
checks. The table below points to current implementations and tests. A match
doesn't establish parity.

## Find a change and its tests in one pass

These Bash searches read source directly. They work during builds, before SDK
setup and with incomplete edits. Use the resulting line numbers to read just
the relevant blocks (`rg -n -A 15` also prints the next 15 lines). Keep Blood
CLI queries such as `blood map` and `blood guide` under the shared host guard.

```sh
rg -n 'fn (selectors_parse|parse\(s: &str\))|fn resolve\(&self, selector:|fn Selector\.(parse|resolve)\(|^test "selectors ' \
  crates/nsh-testing/src/{selector,screen}.rs blood/testing/selector.blood

rg -n 'fn (Cx.eval|rx_(enter|leave)_owner|Cx.call_owned_batched)|^Ref bsh_js_eval|^test "(owners run|a rejected module)' \
  blood/js/{vm,reactive,reactive_tests,services}.blood blood/js/quickjs_bridge.c
```

The first query returned the same seven locations as four separate searches
for Rust parsing, Rust resolution, Blood methods and Blood tests. That saves
three commands per lookup. For syntax examples, include inline `test` blocks
alongside sibling `*_tests.blood` files.

## Rust to Blood

Read the left column under `crates/nsh-<crate>/src/` and the right under
`blood/`. Bare Blood filenames omit `.blood`.

| Rust crate and source | Blood entry points and tests |
|---|---|
| `js` · `lib.rs`, `host.rs`, `error.rs` | `js/vm` defines `Cx`, `Native`, `Cx.eval`, `JsError` and inline VM tests. Follow `bsh_js_eval` into `js/quickjs_bridge.c`. Handles belong to the current turn. |
| `js` · `reactive.rs`, `dom.rs`, `state.rs` | `js/reactive` has `rx_enter_owner`, `rx_leave_owner` and `rx_clean_owner`. Follow callbacks into `js/services` (`Cx.call_owned_batched`) and nodes into `js/dom`. Start with `js/reactive_tests`, `js/dom_tests`. |
| `engine` · `lib.rs` and `js` · `console.rs`, `timers.rs`, `env.rs` | Follow `Engine.eval`, `Engine.advance` and `Engine.press` in `js/engine` to `js/services` and `js/env`. Each has a sibling test file. Check `core/runtime/` in Rust for module specs. |
| `core` · `input.rs`, `keyboard.rs`, `scroll.rs` | `core/input` (`FocusState.tab_next`, `press_focus`), `core/keyboard`, `core/scroll`, `core/input_tests`, `core/scroll_tests`. For control behavior see `base/controls_input` and `base/controls_tests`. |
| `core` · `style.rs`, `tailwind/`, `core/layout_tree.rs`, `core/commit.rs` | `js/props` and `core/tailwind` feed style work. See `core/style` (`Style.set`), `core/style_extra*`, `core/layout` (`Tree.layout`, inline tests), `core/renderer` (`Tree.commit`) and `core/renderer_tests`. |
| `testing` · `selector.rs`, `screen.rs`, `duration.rs` | `testing/selector` combines `Selector.parse`, `Selector.resolve` over `bsh.render.Tree`, durations and inline tests. See `testing/compat_tests` and [fixture triage](COMPAT.md). |
| `package` · `package.rs`, `trust.rs`, `../tests/trust.rs` | `package/format`, `format2`, `signed`, `trust`, `verified` (`verify_package_for_host`) and sibling tests. For updates, start in Rust `updater` · `delta.rs`, `install.rs`, `apk.rs` and `engine` · `updates.rs`. The update installer is still missing in Blood. |
| `bundler` · `jsx.rs`, `compile.rs`, `bundle.rs`, `standard_tests.rs` | `compiler/parser` and `parser.c`, `lower`, `resolve`, `assets`, `bundle`. Start with `compiler/lower_tests`, `bundle_tests` and `cli/main` (`bundle_source`). |
| `platform-linux` · `mount.rs`, `input.rs`, `gtk_test.rs` and `platform-tui` · `surface.rs`, `input.rs` | [GTK](linux/README.md) · `linux/adapter`, `bridge`, `gtk_host.c`, `engine_tests`, `gtk_integration_tests.py`. [Terminal](tui/README.md) · `tui/surface`, `input`, `tui_tests`, `tui-host/`. |
| `platform-web`, `platform-android` · `encode.rs` | [Web](web/README.md) · `web/batch`, `host.js`, `web_tests`, `browser.test.mjs`. Android · `android/batch` (`encode`), `android/generate.py` for generated wire identifiers. Check [workspace membership](workspace.blood) before assuming coverage. |

## Two reusable test patterns

In `namespace bsh.js`, [the rejected module test](js/vm.blood) checks a
`JsError` and proves the next evaluation succeeds. `Cx.eval` returns no JS
value. Read the global through `Native` while the turn is open.

```blood
test "a rejected module reports its error and the next turn can run" {
    provide { Native } {
        let .Some(cx) = Native.open(16 << 20, 1 << 20) else { assert false; return }
        defer Native.close(cx)
        Native.begin(cx, 2000)
        defer Native.end(cx)
        let result = try cx.eval("throw new Error('test error')")
        let .Err(err) = result else { assert false; return }
        assert err.message.contains("test error")
        cx.eval("globalThis.value = 42")?
        assert Native.numeric(cx, Native.get(cx, Native.global(cx), "value")) == 42.0
    }
}
```

[The compiler's bundle function](compiler/bundle.blood) declares
`needs { std.sys.Process, std.sys.Fs, std.sys.Env, Parser }`. Carry the
requirements through callers such as [bundle_source](cli/main.blood).
[The empty path test](compiler/bundle_tests.blood) supplies test providers
without spawning esbuild. Its first assertion is enough to check the wiring.

```blood
    provide { std.sys.Process.Test, std.sys.MemFs, std.sys.Env.Empty, Parser } {
        let tool_message: str = try {
            let _ = bundle("", "App.tsx")?
            ""
        } catch {
            BundleError { message } => message
        }
        assert tool_message.contains("executable path is empty")
    }
```

## From lookup to a focused test

Use Blood 0.0.25 and the [package prerequisites](README.md#prerequisites-and-bootstrap).
On a local machine with its own SDK and cache, run `python3 blood/prepare.py`
once, then `(cd blood && blood test js/vm.blood -k 'a rejected module')`.
Prepare again when switching to a fresh cache so the lockfile receipts exist.

On shared Omarchy, use the installed SDK and disk scratch. Run preparation
only when needed. Keep one guard around each command, including setup.

```sh
export PATH=/tmp/bsh-sdk:$PATH TMPDIR="$HOME/.cache/bsh-port/tmp"
cd blood
python3 verify.py run -- python3 prepare.py
python3 verify.py run -- blood test js/vm.blood -k 'a rejected module'
python3 verify.py run -- blood test compiler/bundle_tests.blood -k 'bundle rejects empty'
```

For unrelated workspace failures, isolation and handoff checks, follow
[the worker workflow](AGENTS.md#worker-workflow).
