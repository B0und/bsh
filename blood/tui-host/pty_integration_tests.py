#!/usr/bin/env python3
"""Real-PTY lifecycle tests for a built bsh-tui host.

Usage:
    python3 blood/tui-host/pty_integration_tests.py --host /path/to/bsh-tui

The host runs on private pseudoterminals only; no shell or user terminal is
touched. Tests cover signals during asynchronous bundle startup, signals while
the host is closing with a full terminal output queue, and terminal resizes.
"""

import argparse
import fcntl
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time


INIT_DELAY_MS = 900
STARTUP_TIMEOUT = 6.0
EXIT_TIMEOUT = 6.0
READY_TIMEOUT = 5.0


def bundle_source(init_delay_ms=0):
    delay = ""
    if init_delay_ms > 0:
        delay = (
            f"const __start = Date.now();\n"
            f"while (Date.now() - __start < {init_delay_ms}) {{}}\n"
        )
    return (
        'import { append, component, element, insert, prop, setup } from "nsh:rt";\n'
        'import { mount } from "nsh";\n'
        'import { Window } from "nsh/desktop";\n'
        'setup(null, null, null, null, "{\\"id\\":\\"pty.test\\",\\"name\\":\\"Pty\\",'
        '\\"version\\":null,\\"build\\":null,\\"development\\":true}");\n'
        + delay
        + "function App() {\n"
        '  const root = element("view");\n'
        '  prop(root, "style", { flex: 1 });\n'
        '  const label = element("text");\n'
        '  insert(label, () => "PTY-READY");\n'
        "  append(root, label);\n"
        "  return root;\n"
        "}\n"
        'mount(() => component(Window, { id: "main", get children() { return App; } }));\n'
    )


def write_bundle(directory, name, source):
    path = os.path.join(directory, name)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(source)
    return path


class PtyHost:
    def __init__(self, host, bundle, rows=24, cols=80):
        self.master, self.slave = pty.openpty()
        fcntl.ioctl(
            self.slave,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", rows, cols, 0, 0),
        )
        tty = os.ttyname(self.slave)
        # A separate open file description keeps the probe nonblocking without
        # changing the blocking mode the host inherits for stdin/stdout.
        self.probe = os.open(tty, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        self.original = termios.tcgetattr(self.probe)
        for fd in (self.master, self.slave, self.probe):
            fcntl.fcntl(fd, fcntl.F_SETFD, fcntl.FD_CLOEXEC)
        os.set_blocking(self.master, False)
        self.process = subprocess.Popen(
            [host, bundle],
            stdin=self.slave,
            stdout=self.slave,
            stderr=subprocess.PIPE,
            start_new_session=True,
            close_fds=True,
        )
        self.output = bytearray()

    def close_pty_parent(self):
        for fd_name in ("master", "slave", "probe"):
            if hasattr(self, fd_name):
                fd = getattr(self, fd_name)
                setattr(self, fd_name, None)
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def drain(self):
        if self.master is None:
            return
        try:
            data = os.read(self.master, 8192)
        except BlockingIOError:
            return
        except OSError as exc:
            if exc.errno == 5:  # EIO: the slave side went away.
                return
            raise
        if data:
            self.output.extend(data)

    def read_until(self, needle, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.drain()
            if needle in self.output:
                return True
            if self.process.poll() is not None:
                self.drain()
                return needle in self.output
            ready, _, _ = select.select([self.master], [], [], 0.02)
            if ready:
                self.drain()
        self.drain()
        return needle in self.output

    def signal(self, signum):
        os.kill(self.process.pid, signum)

    def wait(self, timeout, drain=True):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if drain:
                self.drain()
            code = self.process.poll()
            if code is not None:
                if drain:
                    while True:
                        before = len(self.output)
                        self.drain()
                        if len(self.output) == before:
                            break
                return code
            ready, _, _ = select.select(
                [self.master] if drain and self.master is not None else [], [], [], 0.02
            )
            if ready:
                self.drain()
        raise AssertionError(f"host did not exit within {timeout:.1f}s")

    def termios_restored(self):
        restored = termios.tcgetattr(self.probe)
        original = self.original
        pending_in = getattr(termios, "PENDIN", 0)
        if (restored[3] & ~pending_in) != (original[3] & ~pending_in):
            return False, f"lflag {restored[3]:#x} != {original[3]:#x}"
        for index, name in ((0, "iflag"), (1, "oflag"), (2, "cflag")):
            if restored[index] != original[index]:
                return False, f"{name} {restored[index]:#x} != {original[index]:#x}"
        return True, ""

    def cleanup(self):
        if self.process.poll() is None:
            try:
                self.process.kill()
            except ProcessLookupError:
                pass
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        self.close_pty_parent()


def assert_restored(host, label):
    ok, detail = host.termios_restored()
    assert ok, f"{label}: terminal was not restored ({detail})"
    text = bytes(host.output)
    assert b"\x1b[?1049l" in text, f"{label}: alternate screen was not left: {text[-300:]!r}"
    assert b"\x1b[?25h" in text, f"{label}: cursor was not shown: {text[-300:]!r}"


def output_queue_pending(host):
    data = fcntl.ioctl(host.master, termios.FIONREAD, b"\0\0\0\0")
    return struct.unpack("i", data)[0]


def fill_output_queue(host):
    # Writing to the slave fills the master read queue through the tty flip
    # buffer, which flushes asynchronously and can accept part of a large write
    # before reporting EAGAIN. Keep topping up with single bytes and wait for
    # the queue to stop growing so a blocking restoration write cannot fit into
    # a transient gap.
    payloads = (b"x" * 4096, b"x")
    deadline = time.monotonic() + 2.0
    last = -1
    settled = 0
    while time.monotonic() < deadline:
        wrote = False
        for payload in payloads:
            try:
                while True:
                    os.write(host.probe, payload)
                    wrote = True
            except BlockingIOError:
                pass
        pending = output_queue_pending(host)
        if wrote or pending != last:
            last = pending
            settled = 0
            time.sleep(0.01)
            continue
        settled += 1
        if settled >= 5:
            return
        time.sleep(0.01)
    raise AssertionError("PTY output queue did not fill")


def test_signal_during_startup(host_path, directory):
    bundle = write_bundle(
        directory, "startup.js", bundle_source(init_delay_ms=INIT_DELAY_MS)
    )
    for signum, name in (
        (signal.SIGINT, "SIGINT"),
        (signal.SIGTERM, "SIGTERM"),
        (signal.SIGHUP, "SIGHUP"),
    ):
        host = PtyHost(host_path, bundle)
        try:
            assert host.read_until(b"\x1b[?1049h", STARTUP_TIMEOUT), (
                f"{name} startup: enter sequence not seen; stderr="
                f"{host.process.stderr.read()} output={bytes(host.output)!r}"
            )
            host.signal(signum)
            code = host.wait(EXIT_TIMEOUT)
            assert code == 0, (
                f"{name} startup: host exited with {code}, expected clean shutdown; "
                f"stderr={host.process.stderr.read()!r}"
            )
            assert_restored(host, f"{name} startup")
        finally:
            host.cleanup()
    print(f"ok: signals during startup restore the terminal ({INIT_DELAY_MS} ms init)")


def test_signal_while_closing(host_path, directory):
    bundle = write_bundle(directory, "closing.js", bundle_source())
    for signum, name in (
        (signal.SIGINT, "SIGINT"),
        (signal.SIGTERM, "SIGTERM"),
        (signal.SIGHUP, "SIGHUP"),
    ):
        host = PtyHost(host_path, bundle)
        try:
            assert host.read_until(b"PTY-READY", READY_TIMEOUT), (
                f"{name} close: host did not draw; stderr={host.process.stderr.read()!r}"
            )
            # Let the initial frame drain before exercising the closing phase.
            time.sleep(0.1)
            fill_output_queue(host)
            host.signal(signum)
            time.sleep(0.2)
            assert host.process.poll() is None, (
                f"{name} close: host exited before terminal restoration could write"
            )
            # The watcher closed before Session.restore used to let this second
            # signal kill the process while the restoration write was blocked.
            host.signal(signum)
            time.sleep(0.1)
            code = host.wait(EXIT_TIMEOUT)
            assert code == 0, (
                f"{name} close: host exited with {code}, expected clean shutdown; "
                f"stderr={host.process.stderr.read()!r}"
            )
            assert_restored(host, f"{name} close")
        finally:
            host.cleanup()
    print("ok: signals while closing restore the terminal")


def test_resize(host_path, directory):
    bundle = write_bundle(directory, "resize.js", bundle_source())
    host = PtyHost(host_path, bundle, rows=24, cols=80)
    try:
        assert host.read_until(b"PTY-READY", READY_TIMEOUT), (
            f"resize: host did not draw; stderr={host.process.stderr.read()!r}"
        )
        before = len(host.output)
        fcntl.ioctl(
            host.probe,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", 30, 100, 0, 0),
        )
        deadline = time.monotonic() + READY_TIMEOUT
        repainted = False
        while time.monotonic() < deadline:
            host.drain()
            if b"PTY-READY" in bytes(host.output[before:]):
                repainted = True
                break
            if host.process.poll() is not None:
                break
            time.sleep(0.02)
        assert repainted, (
            "resize: host did not repaint after PTY winsize changed; "
            f"stderr={host.process.stderr.read()!r}"
        )
        host.signal(signal.SIGTERM)
        code = host.wait(EXIT_TIMEOUT)
        assert code == 0, f"resize: host exited with {code}; stderr={host.process.stderr.read()!r}"
        assert_restored(host, "resize")
    finally:
        host.cleanup()
    print("ok: terminal resize repaints and still exits cleanly")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="path to a built bsh-tui binary")
    parser.add_argument("--filter", default="", help="run only tests whose name contains this")
    args = parser.parse_args()
    tests = [
        ("startup", test_signal_during_startup),
        ("closing", test_signal_while_closing),
        ("resize", test_resize),
    ]
    with tempfile.TemporaryDirectory(prefix="bsh-tui-pty-") as directory:
        for name, test in tests:
            if args.filter and args.filter not in name:
                continue
            test(args.host, directory)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        sys.exit(1)
