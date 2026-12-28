# Working on the Blood rewrite

This page covers files under `blood/`. The root [AGENTS.md](../AGENTS.md) still
applies for scope, API naming and compatibility, English comments, documentation,
the design record, delivery and performance rules. Keep the Rust comparison build
and cross-language source fixtures intact; implement the replacement under
`blood/` as described in [REWRITE.md](REWRITE.md).

## Worker workflow

Blood is a separate toolchain from Rust. For Blood changes, run Blood checks,
tests, lint and builds yourself and iterate until they pass. This is the explicit
exception to the root subagent rule against running tests for Blood work; the
Rust restriction remains: do not run `cargo build`, `cargo test`, `cargo clippy`
or `cargo xtask` for Blood work (at most an occasional targeted `cargo check`
when matching Rust behavior requires inspecting Rust).

Install Blood 0.0.25 and put it on `PATH`. From `blood/`:

```sh
python3 prepare.py
blood check core/color.blood
blood test core -k color --show-output
blood lint core/color.blood
```

`prepare.py` prepares the pinned native sources and esbuild, then runs
`blood pkg fetch` so `package.lock` has verified provenance receipts in the
active Blood cache. The fetch needs `blood` on `PATH`; when it is missing,
`prepare.py` skips it with a warning and prints the follow-up command. In a
fresh cache, run `prepare.py` (or `blood pkg fetch`) before `blood check`; a
custom `XDG_CACHE_HOME` needs its own fetch.

On this shared Linux host, opt in once by wrapping any Blood command or
`verify.py` subcommand with `verify.py run --`:

```sh
cd blood
export PATH=/tmp/bsh-sdk:$PATH
python3 verify.py run -- blood check core/color.blood
python3 verify.py run -- python3 verify.py targeted base
python3 verify.py run -- python3 verify.py full
```

`run` holds one shared build lock for the whole command, checks `MemAvailable`
after acquiring the lock, applies the Linux memory cgroup cap and sets a
disk-backed `TMPDIR`. Never nest it inside `flock`, `systemd-run` or another
`run`; pass `full` or `targeted` directly inside it. Low memory exits 75;
command failures propagate. Ordinary commands stay portable on other hosts.

`check`, `test` and `lint` compile what they need, so there is no separate
compile step. Use a file or package and `-k` for quick feedback, then run the
whole workspace and the relevant builds before handing off. See
[README.md](README.md) for prerequisites, full verification, CLI counter checks
and script issues.

- Run Blood commands one at a time; concurrent invocations against the same
  checkout or cache can interfere.
- Full-workspace verbs parse every member. An unrelated in-progress parse/load
  error blocks even focused commands. Do not edit another owner's files; isolate
  the packages you need with `verify.py targeted <package...>` (inside the
  guarded `run` on the shared host), which copies the dependency closure and
  keeps only reachable `package.lock` entries, or wait for the unrelated error
  to clear. `targeted` stages the temporary workspace under `<tmp>/blood` next
  to `<tmp>/examples/counter` and `<tmp>/tests/compat`, so compiler tests resolve
  the counter and compatibility fixtures; do not copy packages or `.nsh` trees
  into scratch directories by hand. For a focused loop without manual copies,
  stage tracked files from a clean ref and overlay only your working files, for
  example:
  `verify.py targeted js --base HEAD --overlay js/reactive.blood --verb test
  --blood-arg js/reactive_tests.blood --blood-arg=-k --blood-arg memo`.
  `--base` copies the selected packages from the Git ref plus the working
  `.nsh` caches; `--overlay` (repeatable) replaces listed `blood/` files;
  `--verb` (repeatable) limits verbs; `--blood-arg` (repeatable) adds arguments
  to each selected verb. The temporary workspace is removed afterwards.
- When changing `verify.py`, `prepare.py` or the shared guard, run
  `python3 blood/test_tooling.py` (standard-library unit tests, no Blood
  binary needed) as well as the guarded checks affected by the change.
- `unit_check.py` holds the public API of the migrated `core` modules
  (`geometry`, `input`, `measure`) to typed units: `verify.py full` runs it,
  and `python3 blood/unit_check.py` checks it alone. Bare floats that are
  genuinely unitless (times, scale factors, ratios) are listed with a reason in
  `blood/core/unitless.txt`; lengths, angles and fractions use the types from
  `core/units.blood`.
- `python3 verify.py full` must pass before handoff when the workspace is healthy.
  When changing CLI, compiler, JS or renderer paths, also run the CLI counter
  check from [README.md](README.md#cli-and-reference-bundle). Report concrete
  validation gaps rather than claiming unverified platform or parity coverage.
- Update progress in `coverage.py` (`MANUAL_PROGRESS`) and regenerate
  [COVERAGE.md](COVERAGE.md) from the repository root with
  `python3 blood/coverage.py --check --write-markdown`; do not edit the generated
  inventory by hand.
