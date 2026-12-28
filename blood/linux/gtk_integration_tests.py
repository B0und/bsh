#!/usr/bin/env python3
"""GTK host integration tests on a private Xvfb display.

Usage:
    python3 blood/linux/gtk_integration_tests.py --host /path/to/bsh-linux

Requires Xvfb, xdotool, libX11 and ImageMagick's `import` (used to read back
pixels from the private display). Each test starts and stops its own Xvfb and
bsh-linux process, using only the private display server.
"""

import argparse
import ctypes
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import time


STARTUP_TIMEOUT = 8.0
EXIT_TIMEOUT = 5.0

BUNDLE_COMMON = (
    'import { append, component, element, insert, prop, setup } from "nsh:rt";\n'
    'import { mount, signal } from "nsh";\n'
    'import { Window } from "nsh/desktop";\n'
    'setup(null, null, null, null, "{\\"id\\":\\"gtk.test\\",\\"name\\":\\"Gtk\\",'
    '\\"version\\":null,\\"build\\":null,\\"development\\":true}");\n'
)


def bundle_timer():
    return BUNDLE_COMMON + (
        "function App() {\n"
        '  const root = element("view");\n'
        '  prop(root, "style", { flex: 1 });\n'
        "  const version = signal(0);\n"
        "  setInterval(() => version.update((v) => v + 1), 250);\n"
        '  const label = element("text");\n'
        '  prop(label, "testID", "label");\n'
        '  insert(label, () => "count:" + version());\n'
        "  append(root, label);\n"
        "  return root;\n"
        "}\n"
        'mount(() => component(Window, { id: "main", get children() { return App; } }));\n'
    )


def bundle_reparent():
    return BUNDLE_COMMON + (
        "function App() {\n"
        '  const root = element("view");\n'
        '  prop(root, "style", { flex: 1 });\n'
        '  const a = element("view");\n'
        '  prop(a, "style", { position: "absolute", left: 0, top: 0, width: 420, height: 600 });\n'
        '  const b = element("view");\n'
        '  prop(b, "style", { position: "absolute", left: 0, top: 0, width: 420, height: 600 });\n'
        '  const block = element("view");\n'
        '  prop(block, "testID", "block");\n'
        '  prop(block, "style", { position: "absolute", left: 100, top: 100, width: 80, height: 80, backgroundColor: "#ff0000" });\n'
        "  append(a, block);\n"
        "  append(root, a);\n"
        "  append(root, b);\n"
        "  setTimeout(() => { append(b, block); }, 1200);\n"
        "  return root;\n"
        "}\n"
        'mount(() => component(Window, { id: "main", get children() { return App; } }));\n'
    )


def bundle_scroll_reparent():
    return BUNDLE_COMMON + (
        "function App() {\n"
        '  const root = element("view");\n'
        '  prop(root, "style", { flex: 1 });\n'
        '  const scroll = element("scroll");\n'
        '  prop(scroll, "style", { position: "absolute", left: 0, top: 0, width: 200, height: 200 });\n'
        '  const child = element("view");\n'
        '  prop(child, "style", { position: "absolute", left: 10, top: 10, width: 100, height: 50, backgroundColor: "#00ff00" });\n'
        "  append(scroll, child);\n"
        "  append(root, scroll);\n"
        "  setTimeout(() => { append(root, child); }, 700);\n"
        "  return root;\n"
        "}\n"
        'mount(() => component(Window, { id: "main", get children() { return App; } }));\n'
    )


class Xvfb:
    def __init__(self):
        if shutil.which("Xvfb") is None:
            raise AssertionError("Xvfb is required")
        read_fd, write_fd = os.pipe()
        self.process = subprocess.Popen(
            [
                "Xvfb",
                "-displayfd",
                str(write_fd),
                "-screen",
                "0",
                "1024x768x24",
                "-nolisten",
                "tcp",
            ],
            pass_fds=(write_fd,),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        os.close(write_fd)
        data = b""
        deadline = time.monotonic() + 5.0
        while b"\n" not in data and time.monotonic() < deadline:
            ready, _, _ = select.select([read_fd], [], [], 0.1)
            if ready:
                chunk = os.read(read_fd, 64)
                if not chunk:
                    break
                data += chunk
            if self.process.poll() is not None:
                break
        os.close(read_fd)
        if b"\n" not in data:
            error = b""
            if self.process.poll() is None:
                self.process.terminate()
            try:
                error = self.process.stderr.read() or b""
            except Exception:
                pass
            raise AssertionError(f"Xvfb did not start: {data!r} {error!r}")
        self.number = int(data.splitlines()[0].strip())
        self.display = f":{self.number}"

    def close(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=2)


class Host:
    def __init__(self, host_path, bundle_path, display, directory):
        self.env = os.environ.copy()
        self.env["DISPLAY"] = display
        self.env["GDK_BACKEND"] = "x11"
        self.env["BSH_LINUX_TRACE"] = "1"
        self.env.pop("WAYLAND_DISPLAY", None)
        self.log_path = os.path.join(directory, "host.log")
        self.log = open(self.log_path, "w+", encoding="utf-8")
        self.process = subprocess.Popen(
            [host_path, bundle_path],
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=self.log,
            close_fds=True,
        )
        self.window = None
        self.directory = directory

    def trace(self):
        if not self.log.closed:
            self.log.flush()
        try:
            with open(self.log_path, "r", encoding="utf-8", errors="replace") as handle:
                return handle.read()
        except OSError:
            return ""

    def wait_window(self, timeout=STARTUP_TIMEOUT):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise AssertionError(
                    f"host exited early with {self.process.returncode}: {self.trace()}"
                )
            result = subprocess.run(
                ["xdotool", "search", "--onlyvisible", "--pid", str(self.process.pid)],
                env=self.env,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            ids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
            if ids:
                self.window = ids[0]
                return self.window
            time.sleep(0.03)
        raise AssertionError(f"GTK window did not appear: {self.trace()}")

    def resize(self, width, height):
        lib = ctypes.CDLL("libX11.so.6")
        lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        lib.XOpenDisplay.restype = ctypes.c_void_p
        lib.XResizeWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_uint, ctypes.c_uint]
        lib.XFlush.argtypes = [ctypes.c_void_p]
        lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        display = lib.XOpenDisplay(self.env["DISPLAY"].encode())
        assert display, "could not open the private X11 display"
        try:
            lib.XResizeWindow(display, int(self.window), width, height)
            lib.XFlush(display)
        finally:
            lib.XCloseDisplay(display)

    def wait_trace(self, pattern, timeout=STARTUP_TIMEOUT, start=0):
        regex = re.compile(pattern)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            text = self.trace()[start:]
            match = regex.search(text)
            if match:
                return match
            if self.process.poll() is not None:
                raise AssertionError(
                    f"host exited early with {self.process.returncode}: {self.trace()}"
                )
            time.sleep(0.03)
        raise AssertionError(f"trace did not match {pattern!r}: {self.trace()}")

    def send_delete_window(self):
        lib = ctypes.CDLL("libX11.so.6")
        lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
        lib.XOpenDisplay.restype = ctypes.c_void_p
        lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        lib.XInternAtom.restype = ctypes.c_ulong
        lib.XSendEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_long,
            ctypes.c_void_p,
        ]
        lib.XSendEvent.restype = ctypes.c_int
        lib.XFlush.argtypes = [ctypes.c_void_p]
        lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
        display = lib.XOpenDisplay(self.env["DISPLAY"].encode())
        assert display, "could not open the private X11 display"
        try:
            protocols = lib.XInternAtom(display, b"WM_PROTOCOLS", 0)
            delete = lib.XInternAtom(display, b"WM_DELETE_WINDOW", 0)
            event = ctypes.create_string_buffer(192)
            struct.pack_into(
                "<i4xQI4xQQQi4x5Q",
                event,
                0,
                33,  # ClientMessage
                0,
                0,
                display,
                int(self.window),
                protocols,
                32,
                delete,
                0,
                0,
                0,
                0,
            )
            lib.XSendEvent(display, int(self.window), 0, 0, event)
            lib.XFlush(display)
        finally:
            lib.XCloseDisplay(display)

    def close(self):
        if self.process.poll() is None:
            self.send_delete_window()
            try:
                self.process.wait(timeout=EXIT_TIMEOUT)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=2)
        code = self.process.returncode
        if not self.log.closed:
            self.log.close()
        return code

    def kill(self):
        if self.process.poll() is None:
            self.process.kill()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        if not self.log.closed:
            self.log.close()


def capture_ppm(display_env, window):
    result = subprocess.run(
        ["import", "-window", str(window), "-depth", "8", "ppm:-"],
        env=display_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode != 0:
        raise AssertionError(f"import failed: {result.stderr.decode('utf-8', 'replace')}")
    data = result.stdout
    if not data.startswith(b"P6"):
        raise AssertionError(f"unexpected screenshot format: {data[:32]!r}")
    index = 2
    tokens = []
    while len(tokens) < 3:
        while index < len(data) and data[index : index + 1].isspace():
            index += 1
        if data[index : index + 1] == b"#":
            while index < len(data) and data[index : index + 1] != b"\n":
                index += 1
            continue
        start = index
        while index < len(data) and not data[index : index + 1].isspace():
            index += 1
        tokens.append(int(data[start:index]))
    index += 1
    width, height, maxval = tokens
    if maxval != 255:
        raise AssertionError(f"unexpected PPM max value {maxval}")
    pixels = data[index:]
    if len(pixels) < width * height * 3:
        raise AssertionError("truncated PPM screenshot")
    return width, height, pixels


def red_bounds(width, height, pixels):
    min_x, min_y = width, height
    max_x, max_y = -1, -1
    count = 0
    for y in range(height):
        row = y * width * 3
        for x in range(width):
            offset = row + x * 3
            r = pixels[offset]
            g = pixels[offset + 1]
            b = pixels[offset + 2]
            if r > 200 and g < 80 and b < 80:
                count += 1
                if x < min_x:
                    min_x = x
                if y < min_y:
                    min_y = y
                if x > max_x:
                    max_x = x
                if y > max_y:
                    max_y = y
    if count == 0:
        return None
    return min_x, min_y, max_x, max_y


def write_bundle(directory, name, source):
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(source)
    return path


def parse_summary(trace):
    match = re.search(
        r"bsh-linux trace:.*?frames=(\d+).*?scroll=(\d+).*?viewport=([0-9.]+)x([0-9.]+) root=([0-9.]+)x([0-9.]+)",
        trace,
    )
    if not match:
        raise AssertionError(f"missing trace summary: {trace}")
    return {
        "frames": int(match.group(1)),
        "scroll": int(match.group(2)),
        "viewport": (float(match.group(3)), float(match.group(4))),
        "root": (float(match.group(5)), float(match.group(6))),
    }


def with_host(host_path, bundle, directory, display, name):
    path = write_bundle(directory, name, bundle)
    host = Host(host_path, path, display, directory)
    return host


def test_resize_viewport(host_path, directory, xvfb):
    host = with_host(host_path, bundle_timer(), directory, xvfb.display, "resize.js")
    try:
        host.wait_window()
        host.wait_trace(r"bsh-linux batch 1:")
        before = len(host.trace())
        host.resize(640, 700)
        host.wait_trace(r"bsh-linux resize 640(?:\.0)?x700(?:\.0)?", start=before)
        resize_at = len(host.trace())
        host.wait_trace(r"bsh-linux batch ", start=resize_at)
        time.sleep(0.15)
        code = host.close()
        trace = host.trace()
        assert code == 0, f"resize: host exited with {code}: {trace}"
        summary = parse_summary(trace)
        assert summary["viewport"] == (640.0, 700.0), (
            f"resize: UiState viewport reset to {summary['viewport']}: {trace}"
        )
        assert summary["root"] == (640.0, 700.0), (
            f"resize: root frame reset to {summary['root']}: {trace}"
        )
    finally:
        host.kill()
    print("ok: GTK resize keeps the new UiState viewport and root frame across batches")


def test_reparent_unchanged_frame(host_path, directory, xvfb):
    host = with_host(host_path, bundle_reparent(), directory, xvfb.display, "reparent.js")
    try:
        host.wait_window()
        host.wait_trace(r"bsh-linux batch 1:")
        before = capture_ppm(host.env, host.window)
        before_bounds = red_bounds(*before)
        assert before_bounds is not None, "reparent: red block not visible before move"
        assert before_bounds[0] >= 95 and before_bounds[1] >= 95, (
            f"reparent: red block not at expected initial frame: {before_bounds}"
        )
        host.wait_trace(r"bsh-linux batch 2:")
        time.sleep(0.15)
        after = capture_ppm(host.env, host.window)
        after_bounds = red_bounds(*after)
        assert after_bounds is not None, "reparent: red block not visible after move"
        assert after_bounds[0] >= 95 and after_bounds[1] >= 95, (
            "reparent: unchanged relative frame was not reapplied after reparent "
            f"(block moved to {after_bounds[0]},{after_bounds[1]}): {host.trace()}"
        )
        code = host.close()
        assert code == 0, f"reparent: host exited with {code}: {host.trace()}"
    finally:
        host.kill()
    print("ok: GTK reparent reapplies the unchanged relative frame")


def test_reparent_invalidates_old_scroll_chain(host_path, directory, xvfb):
    host = with_host(
        host_path,
        bundle_scroll_reparent(),
        directory,
        xvfb.display,
        "scroll.js",
    )
    try:
        host.wait_window()
        host.wait_trace(r"bsh-linux batch 1:")
        host.wait_trace(r"bsh-linux batch 2:")
        time.sleep(0.15)
        code = host.close()
        trace = host.trace()
        assert code == 0, f"scroll reparent: host exited with {code}: {trace}"
        summary = parse_summary(trace)
        assert summary["scroll"] >= 2, (
            "scroll reparent: old scroll-chain extent was not invalidated "
            f"(scroll_updates={summary['scroll']}): {trace}"
        )
    finally:
        host.kill()
    print("ok: GTK reparent invalidates the old scroll-chain extent")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="path to a built bsh-linux binary")
    parser.add_argument("--filter", default="", help="run only tests whose name contains this")
    args = parser.parse_args()
    for tool in ("Xvfb", "xdotool", "import"):
        if shutil.which(tool) is None:
            print(f"FAIL: required tool {tool!r} is not on PATH", file=sys.stderr)
            return 1
    tests = [
        ("resize", test_resize_viewport),
        ("reparent", test_reparent_unchanged_frame),
        ("scroll", test_reparent_invalidates_old_scroll_chain),
    ]
    with tempfile.TemporaryDirectory(prefix="bsh-gtk-test-") as directory:
        for name, test in tests:
            if args.filter and args.filter not in name:
                continue
            xvfb = Xvfb()
            try:
                test(args.host, directory, xvfb)
            finally:
                xvfb.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        sys.exit(1)
