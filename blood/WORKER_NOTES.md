# Tooling slowdown investigation — 2026-12-28

## Evidence collected

- T3 terminal activity only, from the local bsh project (68 terminal threads
  reviewed, including the latest completed worker threads) and the linked
  Omarchy environment. Activity has completion timestamps only; lock wait,
  compile time and model time cannot be separated from it.
- Local activity counts across the sample: 1,335 command executions, 84 failed
  commands (6.3%), 6 error items, 3 server-shutdown notices. Recurring
  signatures: `load`/`check` rejected definitions in 25 threads; scratch/copy
  commands 42 occurrences in 15 threads; manual `flock`/shared-lock commands 39
  occurrences in 11 threads; 5 hand-written low-memory guards.
- Gaps between consecutive activity updates >=45s: 80 total (45–60s: 14,
  60–120s: 24, 120–300s: 17, 300–600s: 4, >600s: 21). Most >600s gaps are idle
  parent turns or the provider outage, not compiler time.
- Provider failures: four threads died at 10:13 with OpenCode Go 5-hour usage
  limit reached; one WebSocket 1006 at 09:54; one ECONNRESET at 09:57; three
  turns cancelled at 13:55 when the T3 server shut down.
- Other worker threads: terminal worker removed all 14 `unwired_export`
  warnings in commit `7699a830d1bb...` (without disabling lint; full verified
  with 469 tests); later workers split scoped js/compiler/base work. Omarchy
  verification found fresh-cache `blood check` failing with missing package
  provenance receipt; `blood pkg fetch` fixed it and left `package.lock`
  unchanged.

## Findings, likelihoods and fixes

1. **High — `verify.py targeted core compiler` could not find repository
   fixtures.** Initially missing `examples/counter/App.tsx`; later added
   compiler asset tests also referenced `tests/compat/cases` (409 files, 2.9 MB).
   Reproduced on frozen `snapshot-third-batch`: 285 picked, 284 passed, 1 failed
   in 9.53s; current compiler targeted test failed 5/28 before the fix. Fixed by
   staging `<tmp>/blood` beside `<tmp>/examples/counter` and `<tmp>/tests/compat`.
2. **High — fresh Blood caches lacked `package.lock` provenance receipts.**
   Fresh `XDG_CACHE_HOME`: `blood check core/color.blood` failed in 0.049s;
   cold `blood pkg fetch` 8.89s, warm 0.024s; next check passed in 1.61s.
   `prepare.py` now runs `blood pkg fetch` (skips with actionable warning when
   Blood is absent; fails clearly on fetch failure).
3. **Medium — manual scratch copies were still needed to isolate from
   concurrent edits.** `verify.py targeted` now supports `--base REF`,
   `--overlay PATH...`, `--verb check|lint|test`, and `--blood-arg ARG...`:
   stage selected packages from a Git ref plus working `.nsh` caches, overlay
   selected working files, run focused commands, and remove the temp workspace.
   Validated on real repo: `targeted compiler --base HEAD` passed all verbs in
   3.29s; focused `js` reactive test passed in 10.42s. Direct current
   `targeted compiler --verb test` passes in 2.78s.
4. **Medium — full workspace was blocked by integration drift.** After the
   compiler worker expanded `bsh.compiler.bundle` needs to include
   `std.sys.Env`/`std.sys.Fs`, `blood/cli/main.blood` `bundle_source` was missing
   those needs, refusing workspace check/lint/build. Added both; guarded
   `verify.py full` now passes end-to-end (check, lint, test, CLI build) in
   86.61s.
5. **Medium — provider quota, socket and server-shutdown failures** (counts
   above) and **whole-workspace parse semantics** remain external blockers. No
   blanket retries or swallowed errors were added; isolation is available via
   targeted options.
6. **Medium — manual lock/cgroup guards duplicated across workers.** The shared
   `verify.py run` guard is canonical and preserves `MemAvailable >= 6 GiB`,
   `MemoryHigh=2304M`, `MemoryMax=3G`, `MemorySwapMax=0`, TMPDIR scratch and exit
   75/status propagation; covered by tests.
7. **Low/resolved by another worker — 14 `unwired_export` warnings.** Fixed in
   `7699a830d1bb...`; lint remains enabled and clean.

## Files changed

- `blood/verify.py`: fixture staging (`examples/counter`, `tests/compat`),
  targeted `--base`/`--overlay`/`--verb`/`--blood-arg`, dynamic `read_members`,
  staged fixture layout.
- `blood/prepare.py`: `prepare_packages()` runs `blood pkg fetch` and reports
  failures; docstring updated.
- `blood/AGENTS.md`: receipt, fixture/overlay workflow, no manual scratch copies,
  and tooling test instructions.
- `blood/cli/main.blood`: `bundle_source` declares `std.sys.Fs` and
  `std.sys.Env` needed by the updated compiler bundle service.
- `blood/test_tooling.py`: 15 standard-library unit tests for lock subsetting,
  targeted layout/fixtures/base/overlay/verbs/args, prepare fetch behavior,
  arm64/x64 mapping and guard semantics.
- `blood/WORKER_NOTES.md`: this report.

## Validation (guarded via `verify.py run --`)

- `python3 blood/test_tooling.py`: 15/15 OK (0.039s).
- `verify.py full --timeout 300`: check/lint/test/CLI build all passed,
  86.61s.
- `targeted compiler --base HEAD` (all verbs): passed, 3.29s.
- `targeted compiler --verb test` on current tree: passed, 2.78s.
- `targeted js --base HEAD --verb test --blood-arg js/reactive_tests.blood
  --blood-arg=-k --blood-arg memo`: passed, 10.42s.
- Fresh `XDG_CACHE_HOME` prepare: `prepare.py` 11.84s cold including receipt
  fetch, then `blood check core/color.blood` passed in 1.74s; warm prepare
  0.068s. `package.lock` unchanged.
- Earlier frozen snapshot targeted compiler: failed 1/285 before fixture fix
  (9.53s), passed after (9.36s).

## Remaining blockers / parent suggestions

- External provider quota/socket failures and T3 server restarts cannot be fixed
  in repo tooling; no retries were added.
- Concurrent uncommitted worker edits can temporarily block full workspace
  checks; use `targeted --base HEAD --overlay ...` for isolated work and rerun
  `verify.py full` once edits settle. Changes here remain uncommitted as
  required; no Cargo, push or commit was run.
- On clean hosts run `python3 blood/prepare.py` with Blood on `PATH`; for a
  custom `XDG_CACHE_HOME`, run it inside that environment.
