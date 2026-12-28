# Native Shell bundle bytecode

Build the single-module QuickJS asset from a bundled ES module. From the
prepared Blood workspace, with `bytecode` in the workspace members, run
these commands through the [shared host guard](../README.md#shared-linux-host-guard)
when on the shared Linux host.

```sh
python3 bytecode/generate.py --check
blood check bytecode
blood lint bytecode
blood test bytecode
blood build bsh.cli.main -o bsh
blood build bsh.bytecode.main -o bsh-bytecode
./bsh --esbuild "$PWD/compiler/.nsh/esbuild" build ../examples/counter/App.tsx -o bundle.js
./bsh-bytecode bundle.js -o bundle.nshc
```

To check an existing output, add `--verify VERSION` with the producer's
bytecode version. Verification compares the entire output to a fresh build
without decoding bytes from disk or overwriting the file. The command exits
with an error for a different version, changed contents or invalid source.

The output is the raw QuickJS module for the host's `bundle.nshc` resource.
`--release` strips function source and debug info, retaining locations for
dynamic import resolution. It does not minify the input or build split chunks.
The compiler accepts static imports of the modules registered by Blood's
engine. Export linking is the host's responsibility. The module compiler never
evaluates the entry or loads code from disk for its imports.

Run `python3 bytecode/generate.py` after changing the reference bytecode version,
entry name, QuickJS pin or Blood module registrations. The writer uses the
QuickJS linked by `bsh.js`, checks its engine and bytecode versions, and reads
back only the module it just produced. The package header uses
`bsh.bytecode.BYTECODE_VERSION`. For signed packages the receiver must verify
the package and select source on an incompatible version. The raw asset has
no signature or revision field. Only ship it through trusted app resources.

To cross-check the writer, compile an entry with `nsh build`, pass the
resulting `bundle.js` to `bsh-bytecode` with the same release setting and
compare the two `bundle.nshc` files with `cmp`. This isolates serialization
from differences between the JSX compilers. It does not exercise a device.
