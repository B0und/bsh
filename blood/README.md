# Native Shell in Blood

This is the first executable part of the [framework rewrite](REWRITE.md). The desktop example implements [the counter](../examples/counter/App.tsx) directly in Blood. Its two buttons update a signed count and show the last five values, newest first. The existing Rust toolchain remains the way to run TSX applications.

Use [Blood 0.0.25](https://github.com/anomalyco/blood/releases/tag/v0.0.25). From the repository root run

```sh
cd blood
blood test
blood check
blood lint
blood build bsh.counter.main -o bsh
./bsh
```

The tests include a headless scene that activates both buttons. A desktop window also needs the [native UI dependencies](https://github.com/anomalyco/blood/blob/427981f4d5a53da52eaa1f70b75170bd23c2de46/pkg/ui/README.md#add-it-to-a-project). On Linux these include wgpu-native v29, a Vulkan driver, and the Wayland, XCB, xkbcommon, FreeType, HarfBuzz and Fontconfig development files. A headless build can pass tests and still exit with code 2 when opening a window.

## Linux with an unpacked wgpu-native SDK

Blood 0.0.25 can reject headers outside the locked UI package when a compiler wrapper points to a temporary SDK. For this configuration, use the matching Blood source workspace and its documented `wgpu-clang` wrapper. The following runs from this directory and creates a temporary checkout. It copies the app sources unchanged and resolves UI as a workspace member.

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

The lockfile pins the UI sources. If changing compiler versions, check the UI revision and the native callback declaration together.
