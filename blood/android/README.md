# Native Shell Android mount bridge

`bsh.android` translates a committed Blood shadow tree and its incremental
`bsh.render.Batch` into the input for the existing Java Android runtime. The
fixture builds a pressable counter button. The cross-compiled fixture writes a
packet to standard output. It does not open a window or run the full app.

## Integrating a surface

1. Register `"android"` in the Blood workspace. Keep one `Encoder.new()` with
   each `bsh.render.Tree`. After each successful `Tree.commit`, call
   `encoder.encode(tree, batch)?` before advancing the tree. The encoder tracks
   mounted IDs because the renderer can delete a subtree in one item while
   Android releases state per ID. On failure discard that surface's tree and
   encoder together. No partial packet is returned.
2. Include `BloodMount.java` and generated `BloodWire.java` with
   `crates/nsh-platform-android/java/com/longbridge/nsh`. A future JNI adapter
   should pass `Encoded.ops` and `Encoded.layouts` as byte arrays in one engine
   thread call to `BloodMount.submit(view, ops, layouts, density, seq)`. The
   first array is Mounter's original little-endian stream. The second holds
   UTF-8 labels with UTF-16 run ends and point dimensions. Java builds the
   corresponding Android Layout objects using TextLayouts before calling
   NshView.submit. Only the test executable adds a 32-bit little-endian byte
   count before the ops and concatenates the two arrays.
3. Connect the engine's existing sequence, lifetime, input and frame callbacks
   before running the native host. Press masks request events from Java.
   Dispatch back to Blood, native text measurement during layout, JNI bindings,
   lifecycle management, shared library packaging and APK launch remain open.

The supported subset covers View and Text, hierarchy changes, frames, solid
paint, radii, borders, opacity, clipping, system font spans, and press masks.
Other view kinds, extra mount variants, and unsupported paint or text options
checked in `batch.blood` fail encoding. The encoder trusts validated renderer
batches. It cannot detect styles the renderer never emits. Text uses the
renderer’s approximate measurements, assumes no text padding or border, and
has no attachments or interactive spans.

## Verification

Run from `blood/` with Blood 0.0.25, JDK 21, SDK platform 36, and an ARM64
Android NDK such as 27.1.12297006. Set `JAVA_HOME`, `ANDROID_HOME` and
`ANDROID_NDK_HOME` to those installations. On the shared Linux host use the
[build guard](../AGENTS.md) once around each heavy command.

```sh
python3 android/generate.py --check
blood check android
blood lint android
blood test android
mkdir -p .nsh
blood build bsh.android.main -o .nsh/android-fixture
python3 -B android/test_host.py .nsh/android-fixture
blood build bsh.android.main --target aarch64-linux-android -o .nsh/android-fixture-arm64
readelf -lW .nsh/android-fixture-arm64
```

Regenerate the two wire files with `python3 android/generate.py` when the Rust
definitions change. The generator checks the Java opcodes, press index and
actual text span strides. The host test separately compiles the real Java
runtime against android.jar and runs the adapter on a JVM with doubles for
TextLayouts and NshView, checking all emitted fixture words and malformed
layout tables. Device testing still needs native rendering, actual taps,
screenshots, and checks for layout and lifecycle behavior.
