# Native Shell rewrite in Blood

The goal is to replace the implementation across the repository while keeping existing apps, packages and hosts working. Keep Rust at commit `73a65255a7e7efd6df5344f8e415e7b1a46295f0` as the comparison build. Retain the source fixtures in their original languages so that compatibility can be tested after the rewrite.

## Current boundary

The [Blood package](counter/package.blood) runs a native counter written directly in Blood. It exercises explicit typed subscriptions, batched writes and a bounded history. Blood's UI toolkit supplies the window, layout and drawing for this experiment. This path bypasses JSX, QuickJS, the Native Shell renderer and its native view backends. Passing its tests proves none of those interfaces yet.

## Order of work

Each row names a unit of ownership. Independent rows may run concurrently once their inputs exist. A row is complete only after its exit check passes on the replacement implementation.

| Unit | Inputs | Work and exit check |
| --- | --- | --- |
| A. Reference fixtures | Existing checkout | Capture reference trees, events, errors, mount items and traces from `nsh-testing` and the CLI. Start with [counter](../tests/compat/examples/counter.txt), then desktop, gallery and hopper. Record platform, compiler and fixture revision alongside each result. |
| B. Core values | Rust unit cases | Port `nsh-core` units, geometry, color, transforms, text indices, keyed list changes and IDs. Compare boundaries, rounding, repeated keys, malformed inputs and slot reuse against Rust. |
| C. Reactivity | Rust graph tests | Implement dynamic dependency tracking, memos, owners, cleanup, contexts and scheduling. Test diamonds, nested batches, re-entrant disposal, stale handles and cycle limits against [the original suite](../crates/nsh-core/src/reactive/tests.rs). |
| D. Renderer | A, B, C | Port the shadow tree, properties, styles, Tailwind, flex/grid layout, text measurements, images, canvas, animation, scrolling, virtualization and mount batches. Replay operations through both headless hosts. Require identical frames, text and ordered changes, including empty commits. |
| E. App compiler and bindings | A | Replace `nsh-bundler`, `nsh-macros` and binding generation. Keep one spec for JSX lowering, declarations, host props, events, native registrations and encoded operations. Compare generated artifacts and run the original bundler fixtures. |
| F. Packages and updates | A | Port `nsh-package` and `nsh-updater` with established signature verification libraries. Cross-read format 1, check source fallback for bytecode mismatches and reject invalid signatures, revoked keys and unauthorized updates before execution. |
| G. Runtime | C, D, E, F | Port `nsh-js`, `nsh-engine` and `nsh-i18n`. Bind QuickJS on native and the browser engine on web. Verify the module registry, globals, `nsh:rt`, stable errors, quotas, permissions, per-surface teardown and event ordering with unchanged TSX. |
| H. Components | D, G | Move `nsh-base` controls, focus, accessibility, overlays, forms, lists, editor, document, terminal, diff and dock in independently testable groups. Compare keyboard, pointer, IME and accessibility behavior and both gallery themes. |
| I. Hosts | D, G | Split by backend using the matrix below. Port `nsh-extra` capabilities and `nsh-gpu` against their actual hosts. Run real input and capture screenshots on each target. |
| J. Toolchain | E, F, G, I | Replace `nsh-cli`, `nsh-dev`, `nsh-testing` and `xtask`. Check project creation, builds, dev reload, test drivers, debugging, signing, packaging, distribution and self-update using the CLI integration fixtures and clean installations. |
| K. Distribution | H, I, J | Migrate examples, website demos, scripts, skills, English and Chinese docs, CI and release artifacts. Run the existing compatibility corpus, Rust consumer fixtures and new Blood equivalents against installed builds. Verify rollback to the previous distribution before changing defaults. |

## Host matrix

| Owner | Scope and evidence |
| --- | --- |
| Linux | GTK platform, host and app. Exercise the counter, desktop windows, input and scrolling. A Blood UI GPU window alone cannot satisfy GTK parity. |
| Apple | Shared Apple layer, AppKit and UIKit platforms, both hosts and apps. Build the iOS SDK and run the embedding example as well as the standalone apps. |
| Windows | Win32 platform, host, app, packaging and input. Compare DirectWrite text and window lifecycle. |
| Android | Native views, generated JNI maps, SDK, shrinking rules and embedding example. Check lifecycle and event payloads on a device or emulator. |
| Web | Browser runtime, DOM operations, WebAssembly compiler and website. Run [web tests](../tests/web/) and compare gallery interactions. |
| Terminal | TUI platform and host. Replay keyboard, resize and screen output fixtures. |
| GPUI | Separate embedding workspace and host. Preserve [embedding scope](../docs/dev/gpui.md#scope) and exercise the embedding example. |

## Next integration milestone

1. Produce a reference trace for the existing counter and an event-by-event expected state table. Use the same input sequence for the Blood app.
2. Add a headless Blood mount target with stable node IDs. Check that the first click updates the number and history without remounting the buttons.
3. Feed that target from the unchanged TSX counter through the compiler and runtime. Compare the rendered tree, callback sequence, item counts and timing with the reference.
4. Replace the experimental GPU adapter with the Linux native view adapter for that path. Repeat the input script and compare screenshots and frame timings.

## Release gates

- Keep the original CLI as the default until each supported path passes. Ship compatibility adapters for public Rust, Swift, Java and JavaScript callers where the language boundary remains observable.
- Run the commands in [verification](../AGENTS.md#verification) for touched Rust targets. Run Blood tests, checks, lint and builds independently. Track generated protocol differences in CI and compare both outputs, since the current [compatibility record](../docs/dev/compatibility.md) has no frozen release.
- Compare hot paths with [performance baselines](../docs/dev/performance.md). For desktop startup, frame scheduling and scrolling, collect before and after jank runs on each affected desktop.
- Keep a working reference build and package fixtures until a replacement has passed its tests. Remove superseded internals only after all callers have moved. Record core decisions in the private design repository when access is available.

## Counter reference

Run `./target/debug/nsh test examples/counter --trace` from the repository root after `cargo build -p nsh-cli`. The table records the Linux debug run at the revision above. The timings are one observation, useful for identifying the workload. Compare timings only on equivalent builds and hardware.

| Event | Value | Recent values, newest first | Rust operations | Mount items | Nodes | Commit time |
| --- | ---: | --- | ---: | ---: | ---: | ---: |
| Open | 0 | Empty | 50 | 50 | 15 | 850 µs |
| +1 | 1 | 1 | 10 | 7 | 18 | 265 µs |
| +1 | 2 | 2, 1 | 10 | 8 | 21 | 248 µs |
| −1 | 1 | 1, 2, 1 | 10 | 9 | 24 | 244 µs |

[Blood's scene test](counter/counter_tests.blood) activates the same controls by key. Each additional history row adds one Blood UI node. Native Shell's corresponding row adds three nodes. The two renderers count different objects, so the numbers cannot establish a performance improvement.
