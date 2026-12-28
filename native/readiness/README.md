# One Blood app across GTK, Android and web

Run `python3 native/readiness/status.py` from the repository root to check
[the log](evidence.tsv) and print the latest evidence offline. Success means
the log is valid. **Open** means no current proof. Read each cell against
its recorded revision. A worktree result is provisional.

The native workspace pins Blood 0.0.25 and upstream UI
`427981f4d5a53da52eaa1f70b75170bd23c2de46`. Each platform builds the
same typed `ui.App` source. Browser glue is allowed. All app decisions
belong in Blood.

## Engineering pilot

| Check | Evidence needed |
| --- | --- |
| counter | Compile `native/counter/counter.blood`. Exercise typed messages and keyed pointer input in Scene tests. |
| consumer | Dispatch both messages from a separate package importing the public Counter. |
| backend | A separate consumer gets stable IDs, roles, styles and geometry through public APIs without SDK patches or private hooks. Record missing data and fallback decisions. |
| gtk, android, sdk-linux, sdk-droid, wasm | For each target build that Counter from a clean checkout. Record source and artifact hashes, toolchain and command. No TSX, QuickJS, JS preparation or Rust generation. For GTK and Android Views verify dependencies and actual launch exclude a second GPU host. For upstream SDK hosts record the actual renderer. For Wasm verify upstream ui.web and its matching JS adapter. |

## App behavior

Target prefixes identify the host. `gtk-` and `views-` require real GTK4
widgets and Android Views. `sdk-` accepts upstream Linux or Android hosts
for the same behavioral checks. Record the precise host, renderer and
editor implementation. A passing SDK run leaves widget-specific proof
open. `ui.web-` uses upstream browser glue and HTML controls.

Keep x64 GTK under Xvfb as a diagnostic. Check Omarchy ARM64 GTK4 with
native Wayland input separately. Record Android API, ABI and any emulator
translation. Use a separate physical ARM64 phone. Force WebGPU and Canvas2D
independently and record the actual renderer, browser and OS.

| Check | Observe on the named target |
| --- | --- |
| install | Launch the delivered package outside the checkout or load the deployed web files. Capture a usable first screen. |
| counter | Press +1 twice then −1 twice. Observe 0 → 1 → 2 → 1 → 0. Check focus, Tab, Shift+Tab and keyboard activation exactly once. |
| tree | Inspect one accessibility projection for roles, names, values, order and duplicate controls. Check web HTML controls, headings, lists, selection and find-in-page limits. |
| reader | Operate with Orca on Wayland, TalkBack on Android or a named browser screen reader. Record actual speech, including the minus sign, and any missing live update. A tree dump alone cannot pass. |
| prepend | Start with five editable rows. Insert then prepend during active composition. Verify stable row identity, caret, selection, Unicode, clipboard, focus traversal, reading order and no double actions. Check resize, rotation, Back and late events after removal. |
| scale | Same workload at 100 and 1,000 rows. Edit and scroll. Record hardware, sample count, touched rows, layouts and time, allocations, p50/p95 edit and frame latency, memory and stale-row checks. |
| tasks | Package the same Blood Tasks app with 1,000 rows. Check rapid edits, repeated Add and keyboard submit, scrolling, detail, Done, IME dismissal before Back, route restoration, focus and state on resume or rotation. Restart resets state. Recheck accessibility with real users' input paths. |

## Update after each run

Append one tab-separated row per observation. Use the date, full source
commit (base for `worktree`), scope, target and check as printed above.
Record the command or reproducible steps, environment, actual result and
portable evidence reference or digest. Keep binaries and private paths
outside the log. Use `partial` for limited proof, `blocked` for a known
obstacle, `pass` for a complete check at a pinned `commit`, and `open` to
invalidate a stale result. Rerun the report. Compare the same app revision
across targets before claiming readiness.

## Initial worktree snapshot

These SHA-256 values identify the **unstyled** Counter before visual changes.
The app source matched in the Scene, consumer and Android probe snapshots.
The consumer used `ui.FakeShell` and dispatched Increase then Decrease.
The projection hash is from the Android staging directory.

| File | SHA-256 |
| --- | --- |
| counter/counter.blood | `309572f839f9eb5f794a5cf340d998e11aaf6748608edecfbbb8e24672ad6d88` |
| counter/counter_tests.blood | `28dbea642843213c6a44467e02bc2679d21ffbcdef89b6d046bd428d673572a5` |
| consumer/consumer_tests.blood | `293ae98e9cc809af4078ed6972c612bf58aeb844cc4170d033558c36b6e0c9bf` |
| projection/projection.blood | `aa92f0125533683bbbfb3b1e4b8e3b9823ffad9626eb77883df8bb5d1840adfa` |
| counter.apk | `01108477127679e98c409eadc52a24439c3779063e9d80ac8e1ee787a03c3a4a` |

## Historical controls excluded from the log

- [Earlier renderer tests](../../blood/core/renderer_tests.blood) cover core
  commits and incremental updates. They do not execute the typed app.
- Prior GTK and Android evidence includes the JS-driven counter under Xvfb and on a translated Android
  emulator. Neither exercised this native projection.
- [The browser fixture](../../blood/web/browser.test.mjs) changed count in
  JavaScript and drove a separate DOM mounter. It cannot verify ui.web.
