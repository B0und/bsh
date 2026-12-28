#!/usr/bin/env python3
"""Compatibility triage driver for the Blood rewrite (Python 3 standard library only).

Runs the checked-in `tests/compat/` example scripts and domain case apps
against Blood's `bsh` CLI (Tree dump + supported script steps), and, when
available, against the original `target/debug/nsh` test runner. Unsupported
script steps are counted explicitly; they never silently pass.

Scratch files (generated reference test apps) live under `--scratch`
(default: `$TMPDIR`, else `$HOME/.cache/bsh-port/tmp`, else the system temp dir)
and are removed after each run. The driver never grants live network to the
reference runner.

Examples:
  python3 blood/compat.py
  python3 blood/compat.py --suite examples --json
  python3 blood/compat.py --suite all --targets layout,desktop --no-reference
  python3 blood/compat.py --write-compat

On a shared machine, wrap the whole run in one lock and run it sequentially:

  flock "$HOME/.cache/bsh-port/build.lock" python3 blood/compat.py
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BLOOD_DIR = Path(__file__).resolve().parent
EXAMPLES_DIR = ROOT / "tests" / "compat" / "examples"
CASES_DIR = ROOT / "tests" / "compat" / "cases"
COMPAT_MD = BLOOD_DIR / "COMPAT.md"

ASSERT_VERBS = {"expect", "absent"}
OTHER_ASSERTION_VERBS = {
    "prop", "noprop", "style", "nostyle", "frame", "origin",
    "drawing", "nodrawing", "animated", "listens", "statusbar", "log",
}
ACTION_VERBS = {
    "tap", "back", "wait", "scroll", "type", "key", "event",
    "touch", "keyboard", "tray", "pixelratio", "state",
}
PRECONDITION_VERBS = {"viewport", "platform", "fontscale"}
METADATA_VERBS = {"covers"}
SUPPORTED_ASSERTION_VERBS = ASSERT_VERBS | {
    "frame", "prop", "noprop", "style", "nostyle", "listens",
}
HARNESS_START = "BSH_COMPAT_START "
HARNESS_LINE = "BSH_COMPAT_LINE "
HARNESS_DONE = "BSH_COMPAT_DONE "
HARNESS_PROTOCOL = 1

REQUIRED_ACTIVE_TARGETS = (
    "examples/counter",
    "examples/desktop",
    "examples/gallery",
    "examples/hopper",
    "cases/android",
    "cases/base",
    "cases/browser",
    "cases/core",
    "cases/desktop",
    "cases/events",
    "cases/layout",
    "cases/macos",
    "cases/modules",
    "cases/paint",
    "cases/props",
    "cases/terminal",
    "cases/web",
)
DEFERRED_TARGETS = ("cases/windows",)
EXPECTED_ACTIVE_TARGETS = 17
EXPECTED_DEFERRED_TARGETS = 1
EXPECTED_ACTIVE_TEXT_ASSERTIONS = 3043
EXPECTED_ACTIVE_OTHER_ASSERTIONS = 2805
EXPECTED_DEFERRED_TEXT_ASSERTIONS = 8
EXPECTED_DEFERRED_OTHER_ASSERTIONS = 16
EXPECTED_ACTIVE_COVERS = 2074
EXPECTED_DEFERRED_COVERS = 11
# Assertions that pass on the exact baseline commit; a gate run must keep
# them passing even without an external baseline JSON file.
KNOWN_PASSING = {
    "examples/counter": (
        (0, "expect", "Current value"),
        (1, "expect", "Recent values: 0"),
        (3, "expect", "Recent values: 1"),
        (5, "expect", "Recent values: 2"),
        (7, "expect", "Recent values: 3"),
        (8, "expect", "• 2"),
    ),
}
CRASH_CATEGORIES = {
    "timeout",
    "process.crash",
    "harness.malformed",
    "snapshot.malformed",
    "output.malformed",
    "compat.script",
}

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
DUMP_LINE_RE = re.compile(
    r'^(?P<indent> *)(?P<kind>[A-Za-z]+) #(?P<id>\d+) '
    r'frame=(?P<x>-?(?:\d+(?:\.\d*)?|\.\d+)),'
    r'(?P<y>-?(?:\d+(?:\.\d*)?|\.\d+)) '
    r'(?P<w>-?(?:\d+(?:\.\d*)?|\.\d+))x'
    r'(?P<h>-?(?:\d+(?:\.\d*)?|\.\d+)) '
    r'label="(?P<label>(?:\\.|[^"\\])*)"(?P<rest>.*)$'
)
DUMP_ATTR_RE = re.compile(
    r'\s+(?P<key>[A-Za-z_][A-Za-z0-9_]*)(?:="(?P<quoted>(?:\\.|[^"\\])*)"|=(?P<bare>\S+))'
)
NODE_RE = DUMP_LINE_RE
UNESCAPE = {'"': '"', "\\": "\\", "n": "\n", "r": "\r", "t": "\t"}

MINIMAL_REPROS = {
    "runtime.module": {
        "title": "Missing JS module `nsh/base` (and other nsh/* modules)",
        "code": (
            'import { View, mount } from "nsh";\n'
            'import { Input } from "nsh/base";\n'
            'mount(() => <View><Input /></View>);\n'
        ),
        "observed": "bsh: JavaScript evaluation failed: ReferenceError: could not load module 'nsh/base'",
    },
    "bundle.resolve": {
        "title": "Bundler does not resolve standard modules / nsh config resolution",
        "code": (
            'import process from "process";\n'
            'import { View, mount } from "nsh";\n'
            'mount(() => <View>{String(process.cwd)}</View>);\n'
        ),
        "observed": 'bsh: esbuild failed ... Could not resolve "process"',
    },
    "bundle.loader": {
        "title": "Bundler has no asset loaders (fonts, audio, images, wasm)",
        "code": (
            'import font from "./font.woff2";\n'
            'import { View, mount } from "nsh";\n'
            'mount(() => <View>{font}</View>);\n'
        ),
        "observed": 'bsh: esbuild failed ... No loader is configured for ".woff2" files',
    },
    "runtime.export": {
        "title": "Registered modules are missing released exports",
        "code": (
            'import { View, mount, platform, colorScheme } from "nsh";\n'
            'import { currentWindow, Menu, titleBar } from "nsh/desktop";\n'
            'mount(() => <View>{platform.os}{colorScheme()}{titleBar().height}</View>);\n'
        ),
        "observed": "bsh: JavaScript evaluation failed: SyntaxError: Could not find export 'platform' in module 'nsh' (also currentWindow/Menu/titleBar in nsh/desktop)",
    },
    "runtime.prop": {
        "title": "Host elements reject common released props instead of accepting them",
        "code": (
            'import { View, mount } from "nsh";\n'
            'mount(() => <View class="x" desktop={{ windowDrag: true }} onLayout={() => {}} />);\n'
        ),
        "observed": "bsh: JavaScript evaluation failed: Unknown property: class (same for classList, desktop, onLayout, role, hitSlop, activeStyle)",
    },
}

RECOMMENDATIONS = """\
1. **Keep the counter gate and grow the oracle (A / test-harness).** `examples/counter` is the only
   end-to-end passing sample: 6/6 fixture checks pass in Blood and the original runner. Keep
   `blood/compat.py` as the repeatable triage gate. Extend it next with the remaining assertion
   verbs (`prop`/`style`/`frame`/`drawing`/`animated`/`listens`/`statusbar`) by reading the
   Blood tree and the original runner's layout/style/accessibility APIs. Independent, no Blood
   runtime code needed; it turns blocked steps into measurable work.
2. **Fix bundling/resolution so app entries reach the JS (E / compiler-bindings).** Align Blood's
   esbuild invocation with the original bundler: standard-module resolution (`process`, etc.),
   asset loaders (`.woff*`, `.ttf`, `.wav`, images, `.wasm`) and `nsh.json` resolve/aliases.
   This unblocks `gallery` and the `layout` domain before runtime work and is independently
   testable against the existing app/fixture tree.
3. **Fill the module/export and host-prop surface of the JS engine (G / js-runtime).** First
   register every released export of `nsh`, `nsh/desktop` and `nsh:rt` (`platform`,
   `colorScheme`, `currentWindow`, `Menu`, `titleBar`, `windows`, `Application`, ...), then add
   `nsh/base` (or split its controls/layout slice into H work). Also make host prop handling
   accept every released prop (`class`, `classList`, `desktop`, `onLayout`, `role`,
   `hitSlop`, `activeStyle`, accessibility props) and validate implementation instead of
   throwing `Unknown property`. This blocks `desktop`, `hopper`, `gallery` and every case domain
   after their bundle builds.
4. **Port renderer styles/layout and compare fixtures (D / core-renderer, plus B/C).** The
   current style decoder accepts some unsupported styles without a parity oracle; once apps
   launch, enable `frame`/`style`/`prop` script checks against the original `nsh` runner so
   layout, Tailwind, text and paint discrepancies are caught rather than hidden.
5. **Replace the experimental GPU Linux adapter with the GTK/native-view path (I / platform-linux).**
   Headless `bsh` passing the counter does not prove GTK rendering/input parity; do this after
   the headless renderer/compiler path has meaningful fixture coverage.
"""


class CompatError(Exception):
    pass


def is_executable(path: Path) -> bool:
    return path.is_file() and (os.name == "nt" or os.access(path, os.X_OK))


def find_tool(arg, env_name, default_paths):
    value = arg or os.environ.get(env_name)
    if value:
        path = Path(value)
        if not path.is_absolute():
            path = (Path.cwd() / path).resolve()
        if not is_executable(path):
            raise CompatError(f"{env_name or 'tool'} is not executable: {path}")
        return path
    for path in default_paths:
        if is_executable(path):
            return path.resolve()
    return None


def check_memory(min_gib: float) -> None:
    if min_gib <= 0:
        return
    try:
        info = Path("/proc/meminfo").read_text(encoding="utf-8")
    except OSError:
        return
    match = re.search(r"^MemAvailable:\s+(\d+)\s+kB$", info, re.M)
    if not match:
        return
    avail_gib = int(match.group(1)) / (1024 * 1024)
    if avail_gib < min_gib:
        raise CompatError(
            f"MemAvailable is {avail_gib:.2f} GiB (< {min_gib:g} GiB required); "
            "wait for memory to free before running heavy compatibility commands"
        )


def scratch_root(arg: str | None) -> Path:
    if arg:
        root = Path(arg).expanduser().resolve()
    elif os.environ.get("TMPDIR"):
        root = Path(os.environ["TMPDIR"]).expanduser().resolve()
    else:
        candidate = Path.home() / ".cache" / "bsh-port" / "tmp"
        root = candidate if candidate.exists() else Path(tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    return root


def parse_script(path: Path):
    steps = []
    text = path.read_text(encoding="utf-8")
    for lineno, raw in enumerate(text.splitlines()):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        verb = parts[0]
        arg = parts[1].strip() if len(parts) > 1 else ""
        steps.append({"line": lineno, "verb": verb, "arg": arg, "raw": line})
    return steps


def script_stats(steps):
    text_by_verb = Counter(s["verb"] for s in steps if s["verb"] in ASSERT_VERBS)
    text_assertions = sum(text_by_verb.values())
    other = Counter(
        s["verb"] for s in steps if s["verb"] in OTHER_ASSERTION_VERBS
    )
    other_assertions = sum(other.values())
    actions = Counter(s["verb"] for s in steps if s["verb"] in ACTION_VERBS)
    preconditions = Counter(
        s["verb"] for s in steps if s["verb"] in PRECONDITION_VERBS
    )
    covers = sum(1 for s in steps if s["verb"] in METADATA_VERBS)
    unknown = Counter(
        s["verb"] for s in steps
        if s["verb"] not in ASSERT_VERBS
        and s["verb"] not in OTHER_ASSERTION_VERBS
        and s["verb"] not in ACTION_VERBS
        and s["verb"] not in PRECONDITION_VERBS
        and s["verb"] not in METADATA_VERBS
    )
    return {
        "lines": len(steps),
        "assertions": text_assertions,
        "text_assertions": text_assertions,
        "text_assertions_by_verb": dict(text_by_verb),
        "other_assertions": dict(other),
        "other_assertions_total": other_assertions,
        "assertions_total": text_assertions + other_assertions,
        "unsupported_assertions": dict(other),
        "unsupported_assertions_total": other_assertions,
        "actions": dict(actions),
        "actions_total": sum(actions.values()),
        "preconditions": dict(preconditions),
        "preconditions_total": sum(preconditions.values()),
        "metadata_covers": covers,
        "unknown_verbs": dict(unknown),
    }


def initial_options(steps):
    """Leading platform/fontscale/viewport steps and their parsed options."""
    opts = {"width": 390, "height": 844}
    applied_lines = {}
    seen_non_precondition = False
    for step in steps:
        verb = step["verb"]
        if verb in METADATA_VERBS:
            continue
        if verb not in PRECONDITION_VERBS:
            seen_non_precondition = True
            break
        arg = step["arg"]
        if verb == "viewport":
            parts = arg.split()
            if len(parts) == 2 and all(p.isdigit() for p in parts):
                opts["width"], opts["height"] = int(parts[0]), int(parts[1])
                applied_lines[step["line"]] = {"verb": verb, "value": [opts["width"], opts["height"]]}
            else:
                applied_lines[step["line"]] = {"verb": verb, "invalid": True}
        elif verb == "platform":
            opts["platform"] = arg.strip()
            applied_lines[step["line"]] = {"verb": verb, "value": arg.strip()}
        elif verb == "fontscale":
            try:
                opts["font_scale"] = float(arg.strip())
                applied_lines[step["line"]] = {"verb": verb, "value": opts["font_scale"]}
            except ValueError:
                applied_lines[step["line"]] = {"verb": verb, "invalid": True}
    return opts, applied_lines


def discover_targets(suite: str, name_filter):
    targets = []
    if suite in ("examples", "all"):
        for script in sorted(EXAMPLES_DIR.glob("*.txt")):
            name = script.stem
            entry = ROOT / "examples" / name / "App.tsx"
            targets.append({
                "id": f"examples/{name}",
                "kind": "example",
                "name": name,
                "entry": entry.relative_to(ROOT).as_posix(),
                "entry_abs": str(entry),
                "script": script.relative_to(ROOT).as_posix(),
                "script_abs": str(script),
                "deferred": f"examples/{name}" in DEFERRED_TARGETS,
            })
    if suite in ("cases", "all"):
        for app in sorted(CASES_DIR.iterdir()):
            if not app.is_dir():
                continue
            entry = app / "App.tsx"
            script = app / "script.txt"
            if not entry.is_file() or not script.is_file():
                continue
            targets.append({
                "id": f"cases/{app.name}",
                "kind": "case",
                "name": app.name,
                "entry": entry.relative_to(ROOT).as_posix(),
                "entry_abs": str(entry),
                "script": script.relative_to(ROOT).as_posix(),
                "script_abs": str(script),
                "deferred": f"cases/{app.name}" in DEFERRED_TARGETS,
            })
    if name_filter:
        wanted = {item.strip() for item in name_filter.split(",") if item.strip()}
        if wanted:
            targets = [
                t for t in targets
                if t["id"] in wanted or t["name"] in wanted
            ]
    return targets


def unescape_dump(value: str) -> str:
    if "\\" not in value:
        return value
    return re.sub(r'\\(["\\nrt])', lambda m: UNESCAPE[m.group(1)], value)


class SnapshotError(CompatError):
    pass


def _snapshot_bounds_intersect(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    if aw <= 0 or ah <= 0 or bw <= 0 or bh <= 0:
        return False
    return ax < bx + bw and ax + aw > bx and ay < by + bh and ay + ah > by


def _snapshot_bounds_intersect_bounds(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    x0, y0 = max(ax, bx), max(ay, by)
    x1, y1 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    return (x0, y0, max(0.0, x1 - x0), max(0.0, y1 - y0))


def _parse_dump_attrs(rest, lineno):
    attrs = {}
    pos = 0
    while pos < len(rest):
        match = DUMP_ATTR_RE.match(rest, pos)
        if not match:
            raise SnapshotError(
                f"malformed snapshot line {lineno}: unexpected trailing data {rest[pos:]!r}"
            )
        key = match.group("key")
        value = match.group("quoted")
        if value is not None:
            value = unescape_dump(value)
            quoted = True
        else:
            value = match.group("bare")
            quoted = False
        if key in attrs:
            raise SnapshotError(f"malformed snapshot line {lineno}: duplicate {key} attribute")
        if key in ("test_id", "text"):
            if not quoted:
                raise SnapshotError(
                    f"malformed snapshot line {lineno}: {key} must be quoted"
                )
            attrs[key] = value
        elif key in ("pressable", "clip", "hidden", "visible"):
            if quoted or value not in ("true", "false"):
                raise SnapshotError(
                    f"malformed snapshot line {lineno}: {key} must be true or false"
                )
            attrs[key] = value == "true"
        elif key == "display":
            if not quoted or value not in ("none", "flex", "grid"):
                raise SnapshotError(
                    f"malformed snapshot line {lineno}: invalid display value"
                )
            attrs[key] = value
        elif key == "opacity":
            if quoted:
                raise SnapshotError(
                    f"malformed snapshot line {lineno}: opacity must be a number"
                )
            try:
                number = float(value)
            except ValueError as exc:
                raise SnapshotError(
                    f"malformed snapshot line {lineno}: invalid opacity"
                ) from exc
            if not math.isfinite(number):
                raise SnapshotError(
                    f"malformed snapshot line {lineno}: invalid opacity"
                )
            attrs[key] = number
        else:
            raise SnapshotError(
                f"malformed snapshot line {lineno}: unknown attribute {key!r}"
            )
        pos = match.end()
    return attrs


def parse_tree_snapshot(text: str, width: float = 390.0, height: float = 844.0):
    """Parse `bsh test`'s tree dump strictly, or raise SnapshotError.

    The parser both reconstructs parent-relative frames in the surface's
    coordinates and applies the visibility rules of Rust `screen.rs`
    `Screen::shown`/`Screen::texts`: hidden subtrees, empty frames, views
    clipped by `overflow: hidden` ancestors and views outside the viewport do
    not contribute texts. An empty, truncated or garbled dump is an error, not
    an empty text list.
    """
    if not isinstance(text, str) or not text.strip():
        raise SnapshotError("empty tree snapshot")
    if not (math.isfinite(width) and math.isfinite(height) and width > 0 and height > 0):
        raise SnapshotError(f"invalid snapshot viewport: {width}x{height}")
    nodes = {}
    order = []
    stack = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = ANSI_RE.sub("", raw).rstrip("\r")
        match = DUMP_LINE_RE.match(line)
        if not match:
            raise SnapshotError(
                f"malformed snapshot line {lineno}: {raw[:120]!r}"
            )
        indent = match.group("indent")
        if len(indent) % 2:
            raise SnapshotError(
                f"malformed snapshot line {lineno}: odd indentation"
            )
        depth = len(indent) // 2
        node_id = int(match.group("id"))
        if node_id < 1:
            raise SnapshotError(f"malformed snapshot line {lineno}: invalid node id")
        if node_id in nodes:
            raise SnapshotError(
                f"malformed snapshot line {lineno}: duplicate node id #{node_id}"
            )
        while stack and stack[-1][0] >= depth:
            stack.pop()
        if depth > len(stack):
            raise SnapshotError(
                f"malformed snapshot line {lineno}: skipped tree depth"
            )
        if depth == 0 and order:
            raise SnapshotError(
                f"malformed snapshot line {lineno}: multiple root nodes"
            )
        parent = stack[-1][1] if stack else None
        try:
            x = float(match.group("x"))
            y = float(match.group("y"))
            w = float(match.group("w"))
            h = float(match.group("h"))
        except ValueError as exc:
            raise SnapshotError(
                f"malformed snapshot line {lineno}: invalid frame"
            ) from exc
        if not all(math.isfinite(v) for v in (x, y, w, h)) or w < 0 or h < 0:
            raise SnapshotError(
                f"malformed snapshot line {lineno}: invalid frame"
            )
        attrs = _parse_dump_attrs(match.group("rest"), lineno)
        if parent is not None:
            parent_abs_x, parent_abs_y = nodes[parent]["abs"][:2]
        else:
            parent_abs_x, parent_abs_y = 0.0, 0.0
        abs_bounds = (parent_abs_x + x, parent_abs_y + y, w, h)
        node = {
            "id": node_id,
            "kind": match.group("kind"),
            "label": unescape_dump(match.group("label")),
            "parent": parent,
            "x": x,
            "y": y,
            "w": w,
            "h": h,
            "abs": abs_bounds,
            "test_id": attrs.get("test_id", ""),
            "pressable": attrs.get("pressable", False),
            "text": attrs.get("text") if "text" in attrs else None,
            "clip": attrs.get("clip", False),
            "hidden_flag": attrs.get("hidden", False)
            or attrs.get("visible") is False
            or attrs.get("display") == "none",
        }
        nodes[node_id] = node
        order.append(node_id)
        stack.append((depth, node_id))
    if not order:
        raise SnapshotError("empty tree snapshot")
    visible_texts = []
    hidden_state = {}
    clip_for_children = {}
    inside_text_state = {}
    viewport_clip = (0.0, 0.0, float(width), float(height))
    for node_id in order:
        node = nodes[node_id]
        parent = node["parent"]
        if parent is None:
            parent_hidden = False
            node_clip = viewport_clip
            ancestor_text = False
        else:
            parent_hidden = hidden_state[parent]
            node_clip = clip_for_children[parent]
            ancestor_text = inside_text_state[parent]
        hidden = parent_hidden or node["hidden_flag"]
        hidden_state[node_id] = hidden
        if node["clip"]:
            child_clip = _snapshot_bounds_intersect_bounds(node_clip, node["abs"])
        else:
            child_clip = node_clip
        clip_for_children[node_id] = child_clip
        inside_text_state[node_id] = ancestor_text or node["kind"] in ("Text", "Literal", "Input")
        shown = (
            not hidden
            and node["w"] > 0
            and node["h"] > 0
            and _snapshot_bounds_intersect(node_clip, node["abs"])
        )
        if (
            shown
            and node["kind"] in ("Text", "Input")
            and not ancestor_text
            and node["text"] is not None
        ):
            visible_texts.append(node["text"])
    return {
        "nodes": nodes,
        "order": order,
        "texts": visible_texts,
        "viewport": (float(width), float(height)),
    }


def parse_dump_texts(text: str, width: float = 390.0, height: float = 844.0):
    """Visible texts in a tree-dump snapshot (strict; raises SnapshotError)."""
    return parse_tree_snapshot(text, width, height)["texts"]


def run_command(argv, timeout, cwd=ROOT, min_mem_gib=0.0):
    check_memory(min_mem_gib)
    started = time.monotonic()

    def result(code, out, err, timed_out):
        crashed = False
        signal = None
        if isinstance(code, int):
            if code < 0:
                crashed = True
                signal = -code
            elif code >= 128:
                crashed = True
                signal = code - 128
        return {
            "code": code,
            "stdout": out,
            "stderr": err,
            "timed_out": timed_out,
            "crashed": crashed,
            "signal": signal,
            "elapsed": time.monotonic() - started,
        }

    try:
        proc = subprocess.run(
            [str(a) for a in argv],
            cwd=str(cwd),
            env=os.environ.copy(),
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
        return result(proc.returncode, proc.stdout, proc.stderr, False)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return result(None, out, err, True)


def classify_failure(proc, timeout):
    if proc["timed_out"]:
        return "timeout", f"timed out after {timeout:g}s"
    if proc.get("crashed") or (proc.get("code") is not None and proc["code"] < 0):
        sig = proc.get("signal")
        if sig is None and proc.get("code") is not None:
            sig = -proc["code"]
        return "process.crash", f"process crashed with signal {sig}"
    combined = (proc.get("stderr") or "") + "\n" + (proc.get("stdout") or "")
    lines = [line.strip() for line in combined.splitlines() if line.strip()]
    msg_lines = [line[5:].strip() if line.startswith("bsh:") else line for line in lines]
    text = "\n".join(msg_lines)

    def pick(pattern):
        for line in msg_lines:
            if re.search(pattern, line):
                return line
        return None

    def clean(line):
        return line.replace(str(ROOT) + "/", "").replace(str(ROOT), ".")[:260]

    if "script line " in text or "case isolation requires" in text:
        line = pick(r"script line |case isolation requires") or msg_lines[0] if msg_lines else "script error"
        return "compat.script", line[:260]
    if "No loader is configured" in text:
        line = pick(r"No loader is configured") or "esbuild: No loader is configured"
        return "bundle.loader", clean(line)
    if "Could not resolve" in text:
        line = pick(r"Could not resolve") or "esbuild: Could not resolve"
        return "bundle.resolve", clean(line)
    if "esbuild failed" in text:
        line = pick(r"esbuild failed") or msg_lines[0]
        return "bundle", clean(line)
    if "Invalid JavaScript or JSX" in text:
        line = pick(r"Invalid JavaScript or JSX") or "Invalid JavaScript or JSX"
        return "lower.parse", line[:260]
    if "could not load module" in text:
        line = pick(r"could not load module") or "could not load module"
        return "runtime.module", line[:260]
    if "Could not find export" in text:
        line = pick(r"Could not find export") or "Could not find export"
        return "runtime.export", line[:260]
    if "Unknown property:" in text:
        line = pick(r"Unknown property:") or "Unknown property"
        return "runtime.prop", line[:260]
    if "JavaScript evaluation failed" in text:
        line = pick(r"JavaScript evaluation failed") or "JavaScript evaluation failed"
        return "runtime.eval", line[:260]
    line = msg_lines[0] if msg_lines else "unknown failure"
    return "error", line[:260]


def bsh_argv(bsh, esbuild, entry, width, height, actions):
    argv = [
        bsh, "test", entry,
        "--esbuild", esbuild,
        "--width", str(width),
        "--height", str(height),
    ]
    for kind, value in actions:
        if kind == "press":
            argv.extend(["--press", value])
        elif kind == "advance":
            argv.extend(["--advance", value])
    return argv


def blood_selector_supported(selector: str) -> bool:
    s = selector.strip()
    if not s or " >> " in s:
        return False
    for prefix in ("span:", "parent:", "below:", "role:", "view:", "scroll:"):
        if s.startswith(prefix):
            return False
    if s.startswith(("id:", "label:", "text:")):
        return True
    return ":" not in s


class HarnessOutputError(CompatError):
    pass


def harness_argv(bsh, esbuild, entry, script, isolate_cases=False):
    argv = [
        bsh, "compat", entry,
        "--script", script,
        "--esbuild", esbuild,
    ]
    if isolate_cases:
        argv.append("--isolate-cases")
    return argv


def detect_harness(bsh, timeout, min_mem_gib):
    proc = run_command(
        [bsh, "compat", "--help"],
        min(timeout, 15.0),
        min_mem_gib=min_mem_gib,
    )
    return (
        proc["code"] == 0
        and not proc["timed_out"]
        and "--script" in (proc.get("stdout") or "")
        and "--isolate-cases" in (proc.get("stdout") or "")
    )


def _marker_json(line, prefix, lineno):
    try:
        value = json.loads(line[len(prefix):])
    except json.JSONDecodeError as exc:
        raise HarnessOutputError(
            f"malformed harness output line {lineno}: invalid JSON ({exc})"
        ) from exc
    if not isinstance(value, dict):
        raise HarnessOutputError(
            f"malformed harness output line {lineno}: expected an object"
        )
    return value


def _expected_outcome_kind(verb):
    if verb in PRECONDITION_VERBS:
        return "precondition"
    if verb in METADATA_VERBS:
        return "metadata"
    if verb in ASSERT_VERBS or verb in OTHER_ASSERTION_VERBS:
        return "assertion"
    return "action"


def parse_harness_output(stdout, expected_steps, mode, expected_engine_opens):
    """Strictly parse `bsh compat` JSONL output; malformed output is an error."""
    if not isinstance(stdout, str) or not stdout.strip():
        raise HarnessOutputError("empty harness output")
    expected_lines = {step["line"]: step for step in expected_steps}
    starts = []
    dones = []
    outcomes = {}
    phase = 0
    for lineno, raw in enumerate(stdout.splitlines(), start=1):
        line = raw.rstrip("\r")
        if not line:
            raise HarnessOutputError(f"malformed harness output line {lineno}: blank line")
        if line.startswith(HARNESS_START):
            if phase != 0:
                raise HarnessOutputError(
                    f"malformed harness output line {lineno}: misplaced start marker"
                )
            starts.append(_marker_json(line, HARNESS_START, lineno))
            phase = 1
        elif line.startswith(HARNESS_LINE):
            if phase != 1:
                raise HarnessOutputError(
                    f"malformed harness output line {lineno}: misplaced outcome"
                )
            rec = _marker_json(line, HARNESS_LINE, lineno)
            required = ("line", "kind", "verb", "status", "detail")
            if any(key not in rec for key in required):
                raise HarnessOutputError(
                    f"malformed harness outcome line {lineno}: missing fields"
                )
            if type(rec["line"]) is not int or rec["line"] < 0:
                raise HarnessOutputError(
                    f"malformed harness outcome line {lineno}: invalid line number"
                )
            for key in ("kind", "verb", "status", "detail"):
                if not isinstance(rec[key], str):
                    raise HarnessOutputError(
                        f"malformed harness outcome line {lineno}: {key} is not text"
                    )
            if "case" in rec and not isinstance(rec["case"], str):
                raise HarnessOutputError(
                    f"malformed harness outcome line {lineno}: case is not text"
                )
            step_line = rec["line"]
            if step_line in outcomes:
                raise HarnessOutputError(
                    f"malformed harness output: duplicate outcome for line {step_line}"
                )
            if step_line not in expected_lines:
                raise HarnessOutputError(
                    f"malformed harness output: unexpected outcome for line {step_line}"
                )
            expected = expected_lines[step_line]
            if rec["verb"] != expected["verb"]:
                raise HarnessOutputError(
                    f"malformed harness output: line {step_line} verb "
                    f"{rec['verb']!r}, expected {expected['verb']!r}"
                )
            expected_kind = _expected_outcome_kind(expected["verb"])
            if rec["kind"] != expected_kind:
                raise HarnessOutputError(
                    f"malformed harness output: line {step_line} kind "
                    f"{rec['kind']!r}, expected {expected_kind!r}"
                )
            allowed = {
                "assertion": {"pass", "fail", "blocked", "unsupported"},
                "action": {"pass", "fail", "blocked", "unsupported"},
                "metadata": {"skipped"},
                "precondition": {"pass", "unsupported", "blocked"},
            }[rec["kind"]]
            if rec["status"] not in allowed:
                raise HarnessOutputError(
                    f"malformed harness output: line {step_line} has invalid "
                    f"status {rec['status']!r}"
                )
            outcomes[step_line] = rec
        elif line.startswith(HARNESS_DONE):
            if phase != 1:
                raise HarnessOutputError(
                    f"malformed harness output line {lineno}: misplaced done marker"
                )
            dones.append(_marker_json(line, HARNESS_DONE, lineno))
            phase = 2
        else:
            raise HarnessOutputError(
                f"malformed harness output line {lineno}: unexpected output "
                f"{raw[:120]!r}"
            )
    if len(starts) != 1 or len(dones) != 1:
        raise HarnessOutputError(
            "malformed harness output: missing start or done marker"
        )
    if phase != 2:
        raise HarnessOutputError("malformed harness output: incomplete stream")
    missing = sorted(set(expected_lines) - set(outcomes))
    if missing:
        preview = ", ".join(str(line) for line in missing[:8])
        raise HarnessOutputError(
            f"malformed harness output: {len(missing)} missing line outcome(s): {preview}"
        )
    start, done = starts[0], dones[0]
    if start.get("version") != HARNESS_PROTOCOL or done.get("version") != HARNESS_PROTOCOL:
        raise HarnessOutputError("malformed harness output: unsupported protocol version")
    if start.get("mode") != mode or done.get("mode") != mode:
        raise HarnessOutputError(
            f"malformed harness output: mode {done.get('mode')!r}, expected {mode!r}"
        )
    if done.get("outcomes") != len(expected_steps):
        raise HarnessOutputError(
            f"malformed harness output: done outcomes {done.get('outcomes')!r}, "
            f"expected {len(expected_steps)}"
        )
    if start.get("outcomes") != len(expected_steps):
        raise HarnessOutputError(
            f"malformed harness output: start outcomes {start.get('outcomes')!r}, "
            f"expected {len(expected_steps)}"
        )
    if done.get("engine_opens") != expected_engine_opens:
        raise HarnessOutputError(
            f"malformed harness output: engine_opens {done.get('engine_opens')!r}, "
            f"expected {expected_engine_opens}"
        )
    if done.get("bundle_loads") != 1:
        raise HarnessOutputError(
            f"malformed harness output: bundle_loads {done.get('bundle_loads')!r}, expected 1"
        )
    computed = Counter()
    for rec in outcomes.values():
        kind = rec["kind"]
        status = rec["status"]
        if kind == "assertion":
            computed[f"assertions_{status}"] += 1
        elif kind == "action":
            computed[f"actions_{status}"] += 1
        elif kind == "metadata":
            computed["metadata"] += 1
        elif kind == "precondition":
            if status == "pass":
                computed["preconditions_pass"] += 1
            else:
                computed["preconditions_unsupported"] += 1
    for key in (
        "assertions_pass", "assertions_fail", "assertions_blocked",
        "assertions_unsupported", "actions_pass", "actions_fail",
        "actions_blocked", "actions_unsupported", "metadata",
        "preconditions_pass", "preconditions_unsupported",
    ):
        if done.get(key) != computed.get(key, 0):
            raise HarnessOutputError(
                f"malformed harness output: done {key} {done.get(key)!r}, "
                f"counted {computed.get(key, 0)}"
            )
    return {"start": start, "done": done, "outcomes": outcomes}


def _blocked_harness_result(launch, mode, isolate_cases, message):
    blocked_checks = {}
    actions_blocked = 0
    for step in launch.pop("_steps", []):
        if step["verb"] in ASSERT_VERBS or step["verb"] in OTHER_ASSERTION_VERBS:
            blocked_checks[step["line"]] = {
                "verb": step["verb"],
                "want": step["arg"],
                "status": "blocked",
                "detail": message,
            }
        elif step["verb"] in ACTION_VERBS:
            actions_blocked += 1
    return {
        "launch": launch,
        "harness": {
            "mode": mode,
            "isolate_cases": isolate_cases,
            "engine_opens": 0,
            "bundle_loads": 0,
            "protocol": HARNESS_PROTOCOL,
        },
        "checks": blocked_checks,
        "check_counts": count_checks(blocked_checks),
        "actions": {
            "executed": 0,
            "failed": 0,
            "blocked": actions_blocked,
            "unsupported": {},
            "unsupported_total": 0,
            "recorded": 0,
        },
        "preconditions": {},
        "metadata_acks": 0,
        "output_error": None,
    }


def run_blood_harness(
    target, steps, stats, opts, bsh, esbuild, timeout, min_mem_gib, isolate_cases,
):
    mode = "diagnostic-cases" if isolate_cases else "ordered"
    expected_opens = 1
    if isolate_cases:
        expected_opens = sum(
            1 for step in steps
            if step["verb"] == "tap" and step["arg"].startswith("id:case-")
        )
    cmd = harness_argv(
        bsh, esbuild, target["entry_abs"], target["script_abs"], isolate_cases,
    )
    proc = run_command(cmd, timeout, min_mem_gib=min_mem_gib)
    launch = {
        "ok": False,
        "category": None,
        "message": None,
        "elapsed": round(proc["elapsed"], 3),
        "returncode": proc["code"],
        "crashed": bool(proc.get("crashed")),
        "signal": proc.get("signal"),
        "timed_out": bool(proc["timed_out"]),
        "width": opts["width"],
        "height": opts["height"],
        "harness": mode,
        "_steps": steps,
    }
    if proc["timed_out"] or proc["code"] != 0:
        category, message = classify_failure(proc, timeout)
        launch["category"] = category
        launch["message"] = message
        result = _blocked_harness_result(launch, mode, isolate_cases, f"launch failed ({category})")
        return result

    try:
        parsed = parse_harness_output(
            proc["stdout"], steps, mode, expected_opens,
        )
    except HarnessOutputError as exc:
        launch["category"] = "harness.malformed"
        launch["message"] = str(exc)
        result = _blocked_harness_result(launch, mode, isolate_cases, f"malformed harness output: {exc}")
        result["output_error"] = str(exc)
        return result

    launch.pop("_steps", None)
    launch["ok"] = True
    checks = {}
    actions = Counter()
    unsupported_actions = Counter()
    preconditions = {}
    metadata_acks = 0
    case_counts = defaultdict(Counter)
    for step in steps:
        rec = parsed["outcomes"][step["line"]]
        line = step["line"]
        verb = step["verb"]
        if rec["kind"] == "assertion":
            checks[line] = {
                "verb": verb,
                "want": step["arg"],
                "status": rec["status"],
                "detail": rec["detail"],
            }
        elif rec["kind"] == "action":
            status = rec["status"]
            actions[status] += 1
            if status == "unsupported":
                unsupported_actions[verb] += 1
        elif rec["kind"] == "metadata":
            metadata_acks += 1
        elif rec["kind"] == "precondition":
            preconditions[line] = {
                "verb": verb,
                "status": rec["status"],
                "detail": rec["detail"],
            }
        case_id = rec.get("case")
        if case_id:
            cc = case_counts[case_id]
            if rec["kind"] in ("assertion", "action"):
                cc[f"{rec['kind']}_{rec['status']}"] += 1
    done = parsed["done"]
    result = {
        "launch": launch,
        "harness": {
            "mode": mode,
            "isolate_cases": isolate_cases,
            "engine_opens": done["engine_opens"],
            "bundle_loads": done["bundle_loads"],
            "outcomes": done["outcomes"],
            "protocol": done["version"],
        },
        "checks": checks,
        "check_counts": count_checks(checks),
        "actions": {
            "executed": actions.get("pass", 0),
            "failed": actions.get("fail", 0),
            "blocked": actions.get("blocked", 0),
            "unsupported": dict(unsupported_actions),
            "unsupported_total": sum(unsupported_actions.values()),
            "recorded": sum(actions.values()),
        },
        "preconditions": preconditions,
        "metadata_acks": metadata_acks,
        "output_error": None,
    }
    if isolate_cases:
        result["cases"] = {key: dict(value) for key, value in sorted(case_counts.items())}
    return result


def run_blood_legacy(target, steps, stats, opts, applied_lines, bsh, esbuild, timeout, min_mem_gib):
    launch_cmd = bsh_argv(bsh, esbuild, target["entry_abs"], opts["width"], opts["height"], [])
    launch_proc = run_command(launch_cmd, timeout, min_mem_gib=min_mem_gib)
    launch = {
        "ok": False,
        "category": None,
        "message": None,
        "elapsed": round(launch_proc["elapsed"], 3),
        "returncode": launch_proc["code"],
        "crashed": bool(launch_proc.get("crashed")),
        "signal": launch_proc.get("signal"),
        "timed_out": bool(launch_proc["timed_out"]),
        "width": opts["width"],
        "height": opts["height"],
        "harness": "legacy",
    }
    if launch_proc["code"] == 0 and not launch_proc["timed_out"]:
        launch["ok"] = True
    else:
        category, message = classify_failure(launch_proc, timeout)
        launch["category"] = category
        launch["message"] = message

    checks = {}
    actions_ok = 0
    actions_blocked = 0
    unsupported_actions = Counter()
    output_error = None
    launch_texts = []
    if launch["ok"]:
        try:
            launch_texts = parse_dump_texts(
                launch_proc["stdout"], opts["width"], opts["height"],
            )
        except SnapshotError as exc:
            launch["ok"] = False
            launch["category"] = "snapshot.malformed"
            launch["message"] = str(exc)
            output_error = str(exc)

    if not launch["ok"]:
        for step in steps:
            if step["verb"] in ASSERT_VERBS or step["verb"] in OTHER_ASSERTION_VERBS:
                checks[step["line"]] = {
                    "verb": step["verb"],
                    "want": step["arg"],
                    "status": "blocked",
                    "detail": f"launch failed ({launch['category']})",
                }
        for step in steps:
            if step["verb"] in ACTION_VERBS:
                actions_blocked += 1
        return {
            "launch": launch,
            "harness": {"mode": "legacy", "engine_opens": 0, "bundle_loads": 1},
            "checks": checks,
            "check_counts": count_checks(checks),
            "actions": {
                "executed": 0,
                "failed": 0,
                "blocked": actions_blocked,
                "unsupported": dict(unsupported_actions),
                "unsupported_total": 0,
                "recorded": 0,
            },
            "preconditions": {},
            "metadata_acks": 0,
            "output_error": output_error,
        }

    actions = []
    pending = []
    diverged = None
    snapshot_error = None
    cache = {(): launch_texts}

    def flush():
        nonlocal diverged, output_error, snapshot_error
        if not pending:
            return
        if diverged:
            for step in pending:
                checks[step["line"]] = {
                    "verb": step["verb"],
                    "want": step["arg"],
                    "status": "blocked",
                    "detail": diverged,
                }
            pending.clear()
            return
        key = tuple(actions)
        texts = cache.get(key)
        error = None
        malformed_snapshot = False
        if texts is None:
            cmd = bsh_argv(
                bsh, esbuild, target["entry_abs"],
                opts["width"], opts["height"], actions,
            )
            proc = run_command(cmd, timeout, min_mem_gib=min_mem_gib)
            if proc["timed_out"] or proc["code"] != 0:
                category, message = classify_failure(proc, timeout)
                error = f"{category}: {message}"
            else:
                try:
                    texts = parse_dump_texts(proc["stdout"], opts["width"], opts["height"])
                    cache[key] = texts
                except SnapshotError as exc:
                    error = f"snapshot.malformed: {exc}"
                    malformed_snapshot = True
                    snapshot_error = error
                    output_error = error
        if error is not None:
            for step in pending:
                checks[step["line"]] = {
                    "verb": step["verb"],
                    "want": step["arg"],
                    "status": "blocked" if malformed_snapshot else "fail",
                    "detail": error,
                }
            pending.clear()
            diverged = f"previous bsh run failed: {error}"
            return
        for step in pending:
            want = step["arg"].strip()
            present = any(text.strip() == want for text in texts)
            ok = present if step["verb"] == "expect" else not present
            detail = ""
            if not ok:
                sample = ", ".join(json.dumps(t, ensure_ascii=False) for t in texts[:8])
                detail = (
                    f"text present: {sample}" if step["verb"] == "absent"
                    else f"not in texts: {sample}"
                )
            checks[step["line"]] = {
                "verb": step["verb"],
                "want": step["arg"],
                "status": "pass" if ok else "fail",
                "detail": detail,
            }
        pending.clear()

    for step in steps:
        verb = step["verb"]
        arg = step["arg"]
        line = step["line"]

        if verb in METADATA_VERBS:
            continue

        if verb in ASSERT_VERBS:
            if diverged:
                checks[line] = {
                    "verb": verb, "want": arg,
                    "status": "blocked", "detail": diverged,
                }
            else:
                pending.append(step)
            continue

        if verb == "tap":
            flush()
            if diverged:
                blocked_sel = blood_selector_supported(arg)
                if blocked_sel:
                    actions_blocked += 1
                else:
                    unsupported_actions[verb] += 1
                    actions_blocked += 1
                continue
            if blood_selector_supported(arg):
                actions.append(("press", arg))
                actions_ok += 1
            else:
                unsupported_actions[verb] += 1
                diverged = f"unsupported tap selector at line {line + 1}: {arg}"
            continue

        if verb == "wait":
            flush()
            if diverged:
                actions_blocked += 1
                continue
            try:
                millis = int(arg.strip())
                if millis < 0:
                    raise ValueError
            except ValueError:
                unsupported_actions[verb] += 1
                diverged = f"invalid wait at line {line + 1}: {arg}"
                continue
            actions.append(("advance", str(millis)))
            actions_ok += 1
            continue

        if verb in PRECONDITION_VERBS:
            applied = applied_lines.get(line)
            if verb == "viewport" and applied and not applied.get("invalid") and not diverged:
                # The preflight run already opened with this viewport.
                continue
            if applied and not applied.get("invalid"):
                # Non-viewport initial precondition: bsh cannot set platform/fontScale.
                if not diverged:
                    diverged = f"unsupported precondition at line {line + 1}: {verb} {arg}".strip()
                continue
            flush()
            if not diverged:
                diverged = f"unsupported viewport change at line {line + 1}: {arg}".strip()
            continue

        if verb in OTHER_ASSERTION_VERBS:
            # Assertion-only step: unchecked, but it does not change app state.
            continue

        # Any remaining verb (back, scroll, event, touch, type, key, ... or unknown)
        # is an unsupported state-changing action: preserve later checks as blocked.
        flush()
        unsupported_actions[verb] += 1
        if not diverged:
            diverged = f"unsupported action at line {line + 1}: {verb} {arg}".strip()
        else:
            actions_blocked += 1

    flush()
    return {
        "launch": launch,
        "harness": {"mode": "legacy", "engine_opens": 1 + len(cache) - 1, "bundle_loads": 1},
        "checks": checks,
        "check_counts": count_checks(checks),
        "actions": {
            "executed": actions_ok,
            "failed": 0,
            "blocked": actions_blocked,
            "unsupported": dict(unsupported_actions),
            "unsupported_total": sum(unsupported_actions.values()),
            "recorded": actions_ok + actions_blocked,
        },
        "preconditions": {},
        "metadata_acks": 0,
        "output_error": output_error,
    }


def run_blood(
    target, steps, stats, opts, applied_lines, bsh, esbuild, timeout, min_mem_gib,
    harness=False, isolate_cases=False,
):
    if harness or isolate_cases:
        return run_blood_harness(
            target, steps, stats, opts, bsh, esbuild, timeout, min_mem_gib,
            isolate_cases,
        )
    return run_blood_legacy(
        target, steps, stats, opts, applied_lines, bsh, esbuild, timeout, min_mem_gib,
    )


def count_checks(checks):
    counts = Counter(entry["status"] for entry in checks.values())
    return {
        "total": len(checks),
        "pass": counts.get("pass", 0),
        "fail": counts.get("fail", 0),
        "blocked": counts.get("blocked", 0),
        "unsupported": counts.get("unsupported", 0),
    }


def js_number(value):
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def reference_selector(selector: str):
    """Selector accepted by the original nsh-test runner, or None.

    nsh-compat's `span:<text>` reaches the link/pressable span; the closest
    nsh-test selector for these fixtures is `text:<text>`, which presses the
    nearest pressable ancestor. It is a documented proxy, not full parity.
    """
    s = selector.strip()
    if s.startswith("span:"):
        return "text:" + s[len("span:"):]
    if s.startswith(("id:", "label:", "text:")):
        return s
    for prefix in ("parent:", "below:", "scroll:", "role:", "view:"):
        if s.startswith(prefix):
            return None
    if " >> " in s or ":" in s.split()[0]:
        return None
    return s


def generate_reference_js(target, steps, opts, applied_lines):
    js_opts = {}
    if opts["width"] != 390 or opts["height"] != 844:
        js_opts["width"] = opts["width"]
        js_opts["height"] = opts["height"]
    # nsh test's bare open defaults to iOS headless; the checked-in example
    # scripts (app-drawn headers, phone-size controls at 390x844) match the
    # web platform in its narrow/mobile idiom.
    js_opts["platform"] = opts.get("platform", "web")
    if "font_scale" in opts:
        js_opts["fontScale"] = opts["font_scale"]

    lines = [
        'import { open, test } from "nsh/test";\n\n',
        'test("compat-triage", async () => {\n',
        f'  const app = await open({json.dumps(target["entry_abs"])}, {json.dumps(js_opts)});\n',
        '  const __results = {};\n',
        '  let __diverged = false;\n',
        '  const __has = (s) => app.texts().some((t) => t.trim() === String(s).trim());\n',
        '  const __put = (i, status, detail) => { __results[String(i)] = { status, detail: detail || "" }; };\n',
    ]

    for step in steps:
        verb = step["verb"]
        arg = step["arg"]
        line = step["line"]
        if verb in METADATA_VERBS:
            continue
        if verb in ASSERT_VERBS:
            want = json.dumps(arg.strip())
            lines.append(f'  if (__diverged) {{\n')
            lines.append(f'    __put({line}, "blocked", "unsupported action earlier");\n')
            lines.append('  } else {\n')
            if verb == "expect":
                lines.append(
                    f'    try {{ await app.waitUntil(() => __has({want}), {{ timeout: 1000 }}); '
                    f'__put({line}, "pass", ""); }} '
                    f'catch (e) {{ __put({line}, "fail", String((e && e.message) || e)); }}\n'
                )
            else:
                lines.append(
                    f'    if (__has({want})) __put({line}, "fail", "text present"); '
                    f'else __put({line}, "pass", "");\n'
                )
            lines.append('  }\n')
            continue
        if verb in ("platform", "fontscale", "viewport") and line in applied_lines:
            applied = applied_lines[line]
            if applied.get("invalid"):
                lines.append(f'  __put({line}, "unsupported", "invalid {verb}");\n')
            else:
                lines.append(f'  __put({line}, "pass", "applied at open");\n')
            continue
        if verb == "tap":
            selector = reference_selector(arg)
            if selector is None:
                lines.append(
                    f'  __put({line}, "unsupported", {json.dumps("tap " + arg)});\n'
                    f'  if (!__diverged) __diverged = true;\n'
                )
            else:
                lines.append('  if (__diverged) {\n')
                lines.append(f'    __put({line}, "blocked", "unsupported action earlier");\n')
                lines.append('  } else {\n')
                lines.append(
                    f'    try {{ await app.press({json.dumps(selector)}); '
                    f'__put({line}, "pass", ""); }} '
                    f'catch (e) {{ __put({line}, "fail", String((e && e.message) || e)); __diverged = true; }}\n'
                )
                lines.append('  }\n')
            continue
        if verb == "back":
            lines.append('  if (__diverged) {\n')
            lines.append(f'    __put({line}, "blocked", "unsupported action earlier");\n')
            lines.append('  } else {\n')
            lines.append(
                f'    try {{ await app.back(); __put({line}, "pass", ""); }} '
                f'catch (e) {{ __put({line}, "fail", String((e && e.message) || e)); __diverged = true; }}\n'
            )
            lines.append('  }\n')
            continue
        if verb == "wait":
            try:
                millis = int(arg.strip())
                if millis < 0:
                    raise ValueError
            except ValueError:
                lines.append(f'  __put({line}, "unsupported", "invalid wait");\n')
                lines.append('  if (!__diverged) __diverged = true;\n')
                continue
            lines.append('  if (__diverged) {\n')
            lines.append(f'    __put({line}, "blocked", "unsupported action earlier");\n')
            lines.append('  } else {\n')
            lines.append(
                f'    try {{ await app.wait({millis}); __put({line}, "pass", ""); }} '
                f'catch (e) {{ __put({line}, "fail", String((e && e.message) || e)); __diverged = true; }}\n'
            )
            lines.append('  }\n')
            continue
        if verb == "viewport":
            parts = arg.split()
            if len(parts) == 2 and all(p.isdigit() for p in parts):
                lines.append('  if (__diverged) {\n')
                lines.append(f'    __put({line}, "blocked", "unsupported action earlier");\n')
                lines.append('  } else {\n')
                lines.append(
                    f'    try {{ await app.setViewport({int(parts[0])}, {int(parts[1])}); '
                    f'__put({line}, "pass", ""); }} '
                    f'catch (e) {{ __put({line}, "fail", String((e && e.message) || e)); __diverged = true; }}\n'
                )
                lines.append('  }\n')
            else:
                lines.append(f'  __put({line}, "unsupported", "invalid viewport");\n')
                lines.append('  if (!__diverged) __diverged = true;\n')
            continue
        if verb in OTHER_ASSERTION_VERBS:
            lines.append(f'  __put({line}, "unsupported", {json.dumps(verb)});\n')
            continue
        # Unsupported state-changing action (scroll, event, touch, type, key, ...)
        lines.append(f'  __put({line}, "unsupported", {json.dumps(step["raw"])});\n')
        lines.append('  if (!__diverged) __diverged = true;\n')

    lines.append('  console.log("COMPAT_RESULT " + JSON.stringify(__results));\n')
    lines.append('});\n')
    return "".join(lines)


def run_reference(target, steps, opts, applied_lines, nsh, scratch, timeout, min_mem_gib):
    if nsh is None:
        return {"ran": False, "reason": "nsh binary not available"}

    temp_dir = Path(tempfile.mkdtemp(prefix="compat-ref-", dir=str(scratch)))
    try:
        app_dir = temp_dir / "app"
        app_dir.mkdir()
        (app_dir / "nsh.json").write_text("{}\n", encoding="utf-8")
        symlink_path = app_dir / "App.tsx"
        try:
            os.symlink(target["entry_abs"], symlink_path)
        except OSError:
            shutil.copy2(target["entry_abs"], symlink_path)
        test_path = app_dir / "Compat.test.tsx"
        test_path.write_text(
            generate_reference_js(target, steps, opts, applied_lines),
            encoding="utf-8",
        )
        proc = run_command(
            [nsh, "test", str(test_path)],
            timeout,
            cwd=ROOT,
            min_mem_gib=min_mem_gib,
        )
        payload = None
        combined_output = (proc["stdout"] or "") + "\n" + (proc["stderr"] or "")
        for line in combined_output.splitlines():
            if line.startswith("COMPAT_RESULT "):
                try:
                    payload = json.loads(line[len("COMPAT_RESULT "):])
                except json.JSONDecodeError:
                    payload = None
        if payload is None:
            if proc["timed_out"]:
                category, message = "timeout", f"timed out after {timeout:g}s"
            else:
                category, message = classify_reference_failure(proc)
            checks = {}
            for step in steps:
                if step["verb"] in ASSERT_VERBS:
                    checks[step["line"]] = {
                        "verb": step["verb"], "want": step["arg"],
                        "status": "blocked", "detail": message,
                    }
            return {
                "ran": True,
                "ok": False,
                "category": category,
                "error": message,
                "elapsed": round(proc["elapsed"], 3),
                "checks": checks,
                "check_counts": count_checks(checks),
            }
        checks = {}
        action_counts = Counter()
        action_failures = []
        for step in steps:
            verb = step["verb"]
            entry = payload.get(str(step["line"]))
            if verb in ASSERT_VERBS:
                status = entry.get("status", "blocked") if entry else "blocked"
                detail = entry.get("detail", "") if entry else "missing result"
                if status == "unsupported":
                    status = "blocked"
                checks[step["line"]] = {
                    "verb": verb,
                    "want": step["arg"],
                    "status": status,
                    "detail": detail,
                }
            elif verb in ACTION_VERBS or verb in PRECONDITION_VERBS:
                status = entry.get("status", "blocked") if entry else "blocked"
                action_counts[status] += 1
                if status in ("fail", "unsupported") and len(action_failures) < 3:
                    action_failures.append({
                        "line": step["line"] + 1,
                        "verb": verb,
                        "arg": step["arg"],
                        "status": status,
                        "detail": entry.get("detail", "") if entry else "missing result",
                    })
        return {
            "ran": True,
            "ok": True,
            "elapsed": round(proc["elapsed"], 3),
            "checks": checks,
            "check_counts": count_checks(checks),
            "actions": {
                "pass": action_counts.get("pass", 0),
                "fail": action_counts.get("fail", 0),
                "blocked": action_counts.get("blocked", 0),
                "unsupported": action_counts.get("unsupported", 0),
            },
            "action_failures": action_failures,
        }
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


def classify_reference_failure(proc):
    combined = (proc.get("stderr") or "") + "\n" + (proc.get("stdout") or "")
    lines = [line.strip() for line in combined.splitlines() if line.strip()]
    interesting = [
        line for line in lines
        if not line.startswith("warn this nsh")
        and not line.startswith("✓ ")
        and not line.startswith("✗ ")
        and not line.startswith("tests ")
        and not line.startswith("COMPAT_RESULT ")
    ]
    message = (interesting[-1] if interesting else (lines[-1] if lines else "reference run failed"))[:260]
    if "Could not resolve" in combined or "Could not find" in combined:
        category = "reference.bundle"
    elif "error " in combined:
        category = "reference.error"
    else:
        category = "reference.fail"
    return category, message


def compare(blood, reference):
    if not reference.get("ran"):
        return {"ran": False}
    bchecks = blood["checks"]
    rchecks = reference["checks"]
    compared = agree_pass = blood_fail_ref_pass = blood_pass_ref_fail = both_fail = 0
    blocked_ref_pass = blocked_ref_fail = 0
    mismatches = []
    for line, r in sorted(rchecks.items()):
        b = bchecks.get(line)
        if b is None:
            continue
        bs, rs = b["status"], r["status"]
        if bs in ("pass", "fail") and rs in ("pass", "fail"):
            compared += 1
            if bs == rs == "pass":
                agree_pass += 1
            elif bs == "fail" and rs == "pass":
                blood_fail_ref_pass += 1
                mismatches.append({"line": line + 1, "want": b["want"], "blood": bs, "reference": rs,
                                   "detail": b.get("detail", "")})
            elif bs == "pass" and rs == "fail":
                blood_pass_ref_fail += 1
                mismatches.append({"line": line + 1, "want": b["want"], "blood": bs, "reference": rs,
                                   "detail": r.get("detail", "")})
            else:
                both_fail += 1
        elif bs == "blocked" and rs == "pass":
            blocked_ref_pass += 1
        elif bs == "blocked" and rs == "fail":
            blocked_ref_fail += 1
    return {
        "ran": True,
        "compared": compared,
        "agree_pass": agree_pass,
        "blood_fail_reference_pass": blood_fail_ref_pass,
        "blood_pass_reference_fail": blood_pass_ref_fail,
        "both_fail": both_fail,
        "blood_blocked_reference_pass": blocked_ref_pass,
        "blood_blocked_reference_fail": blocked_ref_fail,
        "first_mismatch": mismatches[:1],
    }


def aggregate(targets):
    total = {
        "targets": len(targets),
        "active_targets": 0,
        "deferred_targets": 0,
        "required_targets_missing": [],
        "blood_launched": 0,
        "blood_launch_failed": 0,
        "checks_total": 0,
        "checks_total_active": 0,
        "checks_total_deferred": 0,
        "checks_total_all": 0,
        "other_assertions_total": 0,
        "other_assertions_active": 0,
        "other_assertions_deferred": 0,
        "other_assertions_all": 0,
        "other_assertions_by_verb": {},
        "blood_pass": 0,
        "blood_fail": 0,
        "blood_blocked": 0,
        "blood_unsupported": 0,
        "unsupported_assertions": {},
        "unsupported_assertions_total": 0,
        "script_actions_total": 0,
        "actions_executed": 0,
        "actions_failed": 0,
        "actions_blocked": 0,
        "actions_unsupported": 0,
        "metadata_covers": 0,
        "metadata_covers_active": 0,
        "metadata_covers_deferred": 0,
        "reference_ran": 0,
        "reference_pass": 0,
        "reference_fail": 0,
        "reference_blocked": 0,
        "compared": 0,
        "agree_pass": 0,
        "blood_fail_reference_pass": 0,
        "blood_pass_reference_fail": 0,
        "both_fail": 0,
        "blood_blocked_reference_pass": 0,
        "active_target_ids": [],
        "deferred_target_ids": [],
    }
    blockers = defaultdict(lambda: {"count": 0, "targets": [], "messages": Counter()})
    active_other = Counter()
    for target in targets:
        stats = target["script_stats"]
        deferred = bool(target.get("deferred"))
        total["metadata_covers"] += stats["metadata_covers"]
        total["checks_total_all"] += stats["text_assertions"]
        total["other_assertions_all"] += stats["other_assertions_total"]
        if deferred:
            total["deferred_targets"] += 1
            total["deferred_target_ids"].append(target["id"])
            total["checks_total_deferred"] += stats["text_assertions"]
            total["other_assertions_deferred"] += stats["other_assertions_total"]
            total["metadata_covers_deferred"] += stats["metadata_covers"]
            continue
        total["active_targets"] += 1
        total["active_target_ids"].append(target["id"])
        total["checks_total"] += stats["text_assertions"]
        total["checks_total_active"] += stats["text_assertions"]
        total["other_assertions_total"] += stats["other_assertions_total"]
        total["other_assertions_active"] += stats["other_assertions_total"]
        total["metadata_covers_active"] += stats["metadata_covers"]
        active_other.update(stats["other_assertions"])
        total["script_actions_total"] += stats["actions_total"]
        blood = target["blood"]
        if blood.get("deferred"):
            continue
        if blood["launch"]["ok"]:
            total["blood_launched"] += 1
        else:
            total["blood_launch_failed"] += 1
            launch = blood["launch"]
            bucket = blockers[launch["category"] or "error"]
            bucket["count"] += 1
            bucket["targets"].append(target["id"])
            bucket["messages"][launch["message"] or ""] += 1
        counts = blood["check_counts"]
        total["blood_pass"] += counts["pass"]
        total["blood_fail"] += counts["fail"]
        total["blood_blocked"] += counts["blocked"]
        total["blood_unsupported"] += counts.get("unsupported", 0)
        actions = blood.get("actions", {})
        total["actions_executed"] += actions.get("executed", 0)
        total["actions_failed"] += actions.get("failed", 0)
        total["actions_blocked"] += actions.get("blocked", 0)
        total["actions_unsupported"] += (
            actions.get("unsupported_total")
            if "unsupported_total" in actions
            else sum(actions.get("unsupported", {}).values())
        )
        ref = target["reference"]
        if ref.get("ran"):
            total["reference_ran"] += 1
            rc = ref["check_counts"]
            total["reference_pass"] += rc["pass"]
            total["reference_fail"] += rc["fail"]
            total["reference_blocked"] += rc["blocked"]
        comp = target["comparison"]
        if comp.get("ran"):
            for key in (
                "compared", "agree_pass", "blood_fail_reference_pass",
                "blood_pass_reference_fail", "both_fail",
                "blood_blocked_reference_pass",
            ):
                total[key] += comp.get(key, 0)
    total["other_assertions_by_verb"] = dict(active_other)
    total["unsupported_assertions"] = dict(active_other)
    total["unsupported_assertions_total"] = sum(active_other.values())
    present = {target["id"] for target in targets}
    total["required_targets_missing"] = [
        target_id for target_id in REQUIRED_ACTIVE_TARGETS if target_id not in present
    ]
    total["blockers"] = {
        cat: {
            "count": data["count"],
            "targets": data["targets"],
            "messages": dict(data["messages"]),
        }
        for cat, data in sorted(blockers.items())
    }
    return total


def print_text(targets, total):
    print("Blood compatibility triage (ordered acceptance)")
    print(
        f"targets={total['targets']} active={total['active_targets']} "
        f"deferred={total['deferred_targets']} "
        f"blood_launched={total['blood_launched']} "
        f"blood_launch_failed={total['blood_launch_failed']}"
    )
    print(
        f"fixture text assertions: active={total['checks_total_active']} "
        f"deferred={total['checks_total_deferred']} "
        f"all={total['checks_total_all']}; "
        f"other assertions: active={total['other_assertions_active']} "
        f"deferred={total['other_assertions_deferred']} "
        f"all={total['other_assertions_all']}"
    )
    print(
        f"covers metadata (not assertions): active={total['metadata_covers_active']} "
        f"deferred={total['metadata_covers_deferred']} "
        f"all={total['metadata_covers']}"
    )
    print(
        f"blood checks: pass={total['blood_pass']} fail={total['blood_fail']} "
        f"blocked={total['blood_blocked']} unsupported={total['blood_unsupported']}; "
        f"actions: executed={total['actions_executed']} failed={total['actions_failed']} "
        f"blocked={total['actions_blocked']} unsupported={total['actions_unsupported']}"
    )
    print(
        f"other assertion inventory: {total['other_assertions_total']} "
        f"{total['other_assertions_by_verb']}"
    )
    print(
        f"reference checks: pass={total['reference_pass']} fail={total['reference_fail']} "
        f"blocked={total['reference_blocked']}; "
        f"compared={total['compared']} agree_pass={total['agree_pass']} "
        f"blood_fail_ref_pass={total['blood_fail_reference_pass']} "
        f"blood_pass_ref_fail={total['blood_pass_reference_fail']} "
        f"blood_blocked_ref_pass={total['blood_blocked_reference_pass']}"
    )
    print()
    for target in targets:
        if target.get("deferred"):
            print(f"{target['id']}: blood=deferred (Windows target deferred)")
            continue
        blood = target["blood"]
        launch = blood["launch"]
        status = "ok" if launch["ok"] else f"FAIL[{launch['category']}]"
        if not launch["ok"]:
            status += f" {launch['message']}"
        bc = blood["check_counts"]
        actions = blood.get("actions", {})
        harness = blood.get("harness", {})
        line = (
            f"{target['id']}: blood={status}; checks pass={bc['pass']} fail={bc['fail']} "
            f"blocked={bc['blocked']} unsupported={bc.get('unsupported', 0)}; "
            f"actions exec={actions.get('executed', 0)} fail={actions.get('failed', 0)} "
            f"blocked={actions.get('blocked', 0)} "
            f"unsupported={actions.get('unsupported_total', sum(actions.get('unsupported', {}).values()))}; "
            f"engines={harness.get('engine_opens', 0)} bundles={harness.get('bundle_loads', 0)}"
        )
        ref = target["reference"]
        if ref.get("ran"):
            rc = ref["check_counts"]
            line += (
                f"; ref pass={rc['pass']} fail={rc['fail']} blocked={rc['blocked']}"
                + (f" error={ref.get('error')}" if not ref.get("ok") else "")
            )
            comp = target["comparison"]
            if comp.get("ran"):
                line += (
                    f"; compare={comp['compared']} agree_pass={comp['agree_pass']}"
                    f" mismatches={comp['blood_fail_reference_pass'] + comp['blood_pass_reference_fail']}"
                )
        print(line)
    if total["blockers"]:
        print("\nLaunch blockers (active targets):")
        for cat, data in total["blockers"].items():
            message = next(iter(data["messages"]))
            print(f"  {cat} x{data['count']}: {message}")
            print(f"    targets: {', '.join(data['targets'])}")


def markdown_report(targets, total, command_text):
    lines = []
    lines.append("# Blood compatibility triage")
    lines.append("")
    lines.append(
        "Generated by `blood/compat.py` against the checked-in `tests/compat/` "
        "examples and case apps. Re-run with:"
    )
    lines.append("")
    lines.append("```sh")
    lines.append(command_text)
    lines.append("```")
    lines.append("")
    lines.append(
        "The driver runs Blood's `bsh test` on each app entry, evaluates the "
        "supported fixture steps (`expect`, `absent`, `tap` id/label/text, `wait`, "
        "leading `viewport`) against its tree dump, and, when `target/debug/nsh` "
        "is available, runs an equivalent generated `nsh test` script against the "
        "unchanged app entry with no live network. Steps the driver cannot check "
        "are counted explicitly; unknown outcomes never pass."
    )
    lines.append("")
    lines.append(
        "Reference baseline: examples run with `platform: \"web\"` unless the script "
        "sets `platform`, opened with default (no live) network in a temporary app "
        "directory; the reference driver supports `expect`/`absent`/tap "
        "`id`/`label`/`text`/`wait`/`back`/viewport, maps `tap span:` to `text:` "
        "as a proxy, and marks other action verbs unsupported (so gallery's "
        "reference run stops at its `scroll` step). A reference failure is a "
        "fixture/platform baseline fact, not silently attributed to Blood; compare "
        "the listed mismatches before porting behavior."
    )
    lines.append("")
    lines.append("Use one outer lock for the whole run on this shared machine:")
    lines.append("")
    lines.append("```sh")
    lines.append("flock \"$HOME/.cache/bsh-port/build.lock\" \\")
    lines.append("  systemd-run --user --scope --quiet -p MemoryHigh=2304M -p MemoryMax=3G -p MemorySwapMax=0 -- \\")
    lines.append("  bash -c 'export TMPDIR=\"$HOME/.cache/bsh-port/tmp\"; mkdir -p \"$TMPDIR\"; export PATH=\"/tmp/bsh-sdk:$PATH\"; exec python3 blood/compat.py --write-compat'")
    lines.append("```")
    lines.append("")
    lines.append("## Totals")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("| --- | ---: |")
    lines.append(f"| Targets | {total['targets']} |")
    lines.append(f"| Blood entries launched | {total['blood_launched']} |")
    lines.append(f"| Blood entries failed launch | {total['blood_launch_failed']} |")
    lines.append(f"| Fixture `expect`/`absent` assertions | {total['checks_total']} |")
    lines.append(f"| Blood assertions pass | {total['blood_pass']} |")
    lines.append(f"| Blood assertions fail | {total['blood_fail']} |")
    lines.append(f"| Blood assertions blocked | {total['blood_blocked']} |")
    lines.append(
        f"| Other fixture assertion steps unsupported by this driver | "
        f"{total['unsupported_assertions_total']} |"
    )
    lines.append(f"| Fixture action steps | {total['script_actions_total']} |")
    lines.append(f"| Fixture `covers` metadata claims | {total['metadata_covers']} |")
    lines.append(f"| Reference assertions pass | {total['reference_pass']} |")
    lines.append(f"| Reference assertions fail | {total['reference_fail']} |")
    lines.append(f"| Reference assertions blocked | {total['reference_blocked']} |")
    lines.append(f"| Assertions comparable in both runners | {total['compared']} |")
    lines.append(f"| Both pass | {total['agree_pass']} |")
    lines.append(f"| Blood fails, reference passes | {total['blood_fail_reference_pass']} |")
    lines.append(f"| Blood passes, reference fails | {total['blood_pass_reference_fail']} |")
    lines.append(f"| Blood blocked, reference passes | {total['blood_blocked_reference_pass']} |")
    lines.append("")
    lines.append("Unsupported fixture assertion steps by verb:")
    lines.append("")
    unsupported = total["unsupported_assertions"]
    if unsupported:
        lines.append("| Verb | Count |")
        lines.append("| --- | ---: |")
        for verb, count in sorted(unsupported.items(), key=lambda item: (-item[1], item[0])):
            lines.append(f"| `{verb}` | {count} |")
    else:
        lines.append("None.")
    lines.append("")
    lines.append("## Per target")
    lines.append("")
    lines.append(
        "| Target | Blood launch | Blood pass/fail/blocked | Unsupported assertions | "
        "Actions executed/blocked | Reference pass/fail/blocked | Comparison |"
    )
    lines.append("| --- | --- | ---: | ---: | ---: | ---: | --- |")
    for target in targets:
        launch = target["blood"]["launch"]
        launch_text = "ok" if launch["ok"] else f"FAIL `{launch['category']}`"
        bc = target["blood"]["check_counts"]
        blood_counts = f"{bc['pass']}/{bc['fail']}/{bc['blocked']}"
        unsupported_count = target["script_stats"]["unsupported_assertions_total"]
        actions = target["blood"].get("actions", {})
        action_text = f"{actions.get('executed', 0)}/{actions.get('blocked', 0)}"
        ref = target["reference"]
        if ref.get("ran"):
            rc = ref["check_counts"]
            ref_text = f"{rc['pass']}/{rc['fail']}/{rc['blocked']}"
            if not ref.get("ok"):
                ref_text += f" (error: `{ref.get('category')}`)"
        else:
            ref_text = "not run"
        comp = target["comparison"]
        if comp.get("ran"):
            comp_text = (
                f"pass={comp['agree_pass']}/{comp['compared']} "
                f"blood-fail={comp['blood_fail_reference_pass']} "
                f"blood-pass={comp['blood_pass_reference_fail']} "
                f"blocked-ref-pass={comp['blood_blocked_reference_pass']}"
            )
        else:
            comp_text = "—"
        lines.append(
            f"| `{target['id']}` | {launch_text} | {blood_counts} | "
            f"{unsupported_count} | {action_text} | {ref_text} | {comp_text} |"
        )
    lines.append("")
    lines.append("## Launch blockers")
    lines.append("")
    if total["blockers"]:
        for cat, data in total["blockers"].items():
            lines.append(f"### `{cat}` ({data['count']} targets)")
            lines.append("")
            messages = list(data["messages"].keys())
            for message in messages[:3]:
                count = data["messages"][message]
                suffix = f" (x{count})" if count > 1 else ""
                lines.append(f"- `{message}`{suffix}")
            lines.append(f"- Targets: {', '.join('`' + t + '`' for t in data['targets'])}")
            lines.append("")
    else:
        lines.append("None.")
        lines.append("")
    lines.append("## Minimal reproductions")
    lines.append("")
    lines.append("Run from the repository root with Blood on `PATH` (`PATH=/tmp/bsh-sdk:$PATH`) and")
    lines.append("`BSH_ESBUILD=$PWD/blood/compiler/.nsh/esbuild`; use the shared lock and disk scratch")
    lines.append("directory on this machine.")
    lines.append("")
    for cat, repro in MINIMAL_REPROS.items():
        lines.append(f"### `{cat}` — {repro['title']}")
        lines.append("")
        lines.append("```tsx")
        lines.append(repro["code"].rstrip())
        lines.append("```")
        lines.append("")
        lines.append(f"Observed: `{repro['observed']}`")
        lines.append("")
    lines.append("## Recommended independent work, in order")
    lines.append("")
    lines.append(RECOMMENDATIONS.rstrip())
    lines.append("")
    return "\n".join(lines)


def deferred_blood():
    return {
        "deferred": True,
        "skipped": True,
        "launch": {
            "ok": False,
            "category": "deferred",
            "message": "Windows compatibility target deferred",
            "harness": "deferred",
        },
        "harness": {"mode": "deferred", "engine_opens": 0, "bundle_loads": 0},
        "checks": {},
        "check_counts": count_checks({}),
        "actions": {
            "executed": 0,
            "failed": 0,
            "blocked": 0,
            "unsupported": {},
            "unsupported_total": 0,
            "recorded": 0,
        },
        "preconditions": {},
        "metadata_acks": 0,
        "output_error": None,
    }


def has_startup_overrides(steps):
    for step in steps:
        if step["verb"] in METADATA_VERBS:
            continue
        return step["verb"] in PRECONDITION_VERBS
    return False


def diagnostic_eligible(target, steps):
    return (
        target.get("kind") == "case"
        and not target.get("deferred")
        and not has_startup_overrides(steps)
    )


def passing_from_records(records):
    passing = set()
    for record in records:
        if record.get("deferred"):
            continue
        blood = record.get("blood") or {}
        for line, check in (blood.get("checks") or {}).items():
            if check.get("status") == "pass":
                passing.add((
                    record["id"],
                    int(line),
                    check.get("verb", ""),
                    check.get("want", ""),
                ))
    return passing


def passing_from_json(data):
    if not isinstance(data, dict) or not isinstance(data.get("targets"), list):
        raise CompatError("baseline JSON has no targets list")
    passing = set()
    for record in data["targets"]:
        if record.get("deferred"):
            continue
        target_id = record.get("id")
        if not isinstance(target_id, str):
            raise CompatError("baseline JSON target has no id")
        blood = record.get("blood") or {}
        checks = blood.get("checks") or {}
        if not isinstance(checks, dict):
            raise CompatError(f"baseline JSON target {target_id} has no checks")
        for line, check in checks.items():
            if not isinstance(check, dict):
                raise CompatError(f"baseline JSON check for {target_id}:{line} is malformed")
            if check.get("status") == "pass":
                try:
                    line_number = int(line)
                except (TypeError, ValueError) as exc:
                    raise CompatError(
                        f"baseline JSON check for {target_id}:{line} has invalid line"
                    ) from exc
                passing.add((
                    target_id,
                    line_number,
                    check.get("verb", ""),
                    check.get("want", ""),
                ))
    return passing


def load_baseline_passing(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise CompatError(f"cannot read baseline JSON {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise CompatError(f"baseline JSON {path} is malformed: {exc}") from exc
    return passing_from_json(data)


def _check_for_line(checks, line):
    check = checks.get(line)
    if check is None:
        check = checks.get(str(line))
    return check


def gate_failures(records, total, baseline_passing=None):
    failures = []
    by_id = {record["id"]: record for record in records}
    if total.get("active_targets") != EXPECTED_ACTIVE_TARGETS:
        failures.append(
            f"active target inventory: {total.get('active_targets')} != "
            f"{EXPECTED_ACTIVE_TARGETS}"
        )
    if total.get("deferred_targets") != EXPECTED_DEFERRED_TARGETS:
        failures.append(
            f"deferred target inventory: {total.get('deferred_targets')} != "
            f"{EXPECTED_DEFERRED_TARGETS}"
        )
    for target_id in REQUIRED_ACTIVE_TARGETS:
        record = by_id.get(target_id)
        if record is None:
            failures.append(f"missing required target: {target_id}")
        elif record.get("deferred"):
            failures.append(f"required target was deferred: {target_id}")
    for target_id in DEFERRED_TARGETS:
        record = by_id.get(target_id)
        if record is None:
            failures.append(f"missing deferred target inventory entry: {target_id}")
        elif not record.get("deferred"):
            failures.append(f"deferred target unexpectedly ran: {target_id}")
    for key, expected, label in (
        ("checks_total_active", EXPECTED_ACTIVE_TEXT_ASSERTIONS, "active text assertions"),
        ("other_assertions_active", EXPECTED_ACTIVE_OTHER_ASSERTIONS, "active other assertions"),
        ("checks_total_deferred", EXPECTED_DEFERRED_TEXT_ASSERTIONS, "deferred text assertions"),
        ("other_assertions_deferred", EXPECTED_DEFERRED_OTHER_ASSERTIONS, "deferred other assertions"),
        ("metadata_covers_active", EXPECTED_ACTIVE_COVERS, "active covers metadata"),
        ("metadata_covers_deferred", EXPECTED_DEFERRED_COVERS, "deferred covers metadata"),
    ):
        if total.get(key) != expected:
            failures.append(f"{label}: {total.get(key)} != {expected}")
    for record in records:
        if record.get("deferred"):
            blood = record.get("blood") or {}
            if not blood.get("deferred"):
                failures.append(f"deferred target lacks deferred record: {record['id']}")
            continue
        blood = record.get("blood") or {}
        launch = blood.get("launch") or {}
        harness = blood.get("harness") or {}
        category = launch.get("category")
        if (
            category in CRASH_CATEGORIES
            or launch.get("crashed")
            or launch.get("timed_out")
            or (isinstance(launch.get("returncode"), int) and launch["returncode"] < 0)
        ):
            failures.append(
                f"crash or malformed output: {record['id']}: {category}: "
                f"{launch.get('message')}"
            )
        if blood.get("output_error"):
            failures.append(
                f"malformed output: {record['id']}: {blood['output_error']}"
            )
        if harness.get("mode") != "ordered":
            failures.append(
                f"ordered CLI harness not used: {record['id']} "
                f"(mode={harness.get('mode')!r})"
            )
            continue
        checks = blood.get("checks") or {}
        stats = record.get("script_stats") or {}
        if launch.get("ok"):
            if harness.get("engine_opens") != 1 or harness.get("bundle_loads") != 1:
                failures.append(
                    f"replayed target: {record['id']} "
                    f"(engine_opens={harness.get('engine_opens')}, "
                    f"bundle_loads={harness.get('bundle_loads')})"
                )
            if len(checks) != stats.get("assertions_total"):
                failures.append(
                    f"lost or extra assertion outcomes: {record['id']} "
                    f"{len(checks)} != {stats.get('assertions_total')}"
                )
            if blood.get("metadata_acks") != stats.get("metadata_covers"):
                failures.append(
                    f"covers metadata mismatch: {record['id']} "
                    f"{blood.get('metadata_acks')} != {stats.get('metadata_covers')}"
                )
        for line, check in checks.items():
            if check.get("verb") in METADATA_VERBS:
                failures.append(f"covers counted as assertion: {record['id']}:{line}")
            if check.get("status") not in ("pass", "fail", "blocked", "unsupported"):
                failures.append(
                    f"invalid assertion status: {record['id']}:{line}: "
                    f"{check.get('status')!r}"
                )
    current_passing = passing_from_records(records)
    for target_id, entries in KNOWN_PASSING.items():
        record = by_id.get(target_id)
        for line, verb, want in entries:
            key = (target_id, line, verb, want)
            if key not in current_passing:
                check = None
                if record and record.get("blood"):
                    check = _check_for_line(record["blood"].get("checks") or {}, line)
                status = check.get("status") if check else "missing"
                failures.append(
                    f"lost passing assertion: {target_id}:{line + 1} {verb} {want} "
                    f"(now {status})"
                )
    if baseline_passing is not None:
        for target_id, line, verb, want in sorted(baseline_passing):
            key = (target_id, line, verb, want)
            if key not in current_passing:
                record = by_id.get(target_id)
                check = None
                if record and record.get("blood"):
                    check = _check_for_line(record["blood"].get("checks") or {}, line)
                status = check.get("status") if check else "missing"
                failures.append(
                    f"lost baseline passing assertion: {target_id}:{line + 1} "
                    f"{verb} {want} (now {status})"
                )
    return failures


def print_diagnostic_text(targets, total):
    print("Blood compatibility diagnostic (isolated tap id:case-* blocks)")
    print(
        "diagnostic mode only; not ordered acceptance and never part of the "
        "regression gate"
    )
    print(
        f"targets={total['targets']} checks={total['blood_pass']}/"
        f"{total['blood_fail']}/{total['blood_blocked']}/"
        f"{total['blood_unsupported']} (pass/fail/blocked/unsupported)"
    )
    print()
    for target in targets:
        blood = target["blood"]
        launch = blood["launch"]
        status = "ok" if launch["ok"] else f"FAIL[{launch['category']}] {launch['message']}"
        bc = blood["check_counts"]
        harness = blood.get("harness", {})
        print(
            f"{target['id']}: blood={status}; checks={bc['pass']}/{bc['fail']}/"
            f"{bc['blocked']}/{bc.get('unsupported', 0)}; "
            f"engines={harness.get('engine_opens', 0)}; "
            f"bundles={harness.get('bundle_loads', 0)}; "
            f"cases={len(blood.get('cases', {}))}"
        )
        for case_id, counts in sorted((blood.get("cases") or {}).items()):
            if any(counts.get(key, 0) for key in (
                "assertion_fail", "assertion_blocked", "assertion_unsupported",
                "action_fail", "action_blocked", "action_unsupported",
            )):
                print(
                    f"  {case_id}: pass={counts.get('assertion_pass', 0)} "
                    f"fail={counts.get('assertion_fail', 0)} "
                    f"blocked={counts.get('assertion_blocked', 0)} "
                    f"unsupported={counts.get('assertion_unsupported', 0)} "
                    f"actions={counts.get('action_pass', 0)}/"
                    f"{counts.get('action_fail', 0)}/"
                    f"{counts.get('action_blocked', 0)}/"
                    f"{counts.get('action_unsupported', 0)}"
                )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("examples", "cases", "all"), default="all")
    parser.add_argument("--targets", default="", help="comma list of target ids or names")
    parser.add_argument("--bsh", default=os.environ.get("BSH_CLI"),
                        help="Blood bsh binary (default: blood/bsh, then bsh on PATH)")
    parser.add_argument("--esbuild", default=None,
                        help="esbuild executable (default: BSH_ESBUILD, blood/compiler/.nsh/esbuild)")
    parser.add_argument("--nsh", default=None,
                        help="original nsh binary (default: target/debug/nsh), or 'none'")
    parser.add_argument("--no-reference", action="store_true",
                        help="do not run the original target/debug/nsh baseline")
    parser.add_argument("--reference-cases", action="store_true",
                        help="also run the reference baseline for cases/* (slower)")
    parser.add_argument("--timeout", type=float, default=45.0,
                        help="per-command timeout in seconds (default: 45)")
    parser.add_argument("--scratch", default=None,
                        help="scratch directory (default: $TMPDIR, then $HOME/.cache/bsh-port/tmp)")
    parser.add_argument("--min-mem-gib", type=float, default=6.0,
                        help="require this much MemAvailable before heavy commands (default: 6; 0 disables)")
    parser.add_argument("--json", action="store_true", help="print machine-readable JSON only")
    parser.add_argument("--write-compat", action="store_true",
                        help="write blood/COMPAT.md with the triage report")
    parser.add_argument("--harness", choices=("auto", "on", "off"), default="auto",
                        help="ordered Blood CLI harness: auto, require on, or off for legacy replay")
    parser.add_argument("--diagnostic-cases", "--diagnostic", action="store_true",
                        dest="diagnostic_cases",
                        help="diagnostic only: isolate each tap id:case-* block in a fresh engine "
                             "(no startup overrides; never mixed with ordered acceptance or gate)")
    parser.add_argument("--gate", action="store_true",
                        help="strict regression gate: fail on lost passes, missing targets, "
                             "crashes, malformed output or replay")
    parser.add_argument("--baseline-json", default=None,
                        help="previous --json output to enforce against lost passing assertions")
    parser.add_argument("--include-deferred", action="store_true",
                        help="run deferred platform targets (Windows) instead of reporting them deferred")
    args = parser.parse_args(argv)

    if args.timeout <= 0:
        print("compat: error: --timeout must be positive", file=sys.stderr)
        return 2
    if args.diagnostic_cases and (args.write_compat or args.gate):
        print(
            "compat: error: --diagnostic-cases is diagnostic only and cannot be "
            "mixed with --write-compat or --gate",
            file=sys.stderr,
        )
        return 2
    try:
        check_memory(args.min_mem_gib)
        bsh = find_tool(args.bsh, "BSH_CLI", [BLOOD_DIR / "bsh", Path(shutil.which("bsh") or "")])
        if bsh is None:
            raise CompatError("bsh not found: build blood/bsh or pass --bsh/BSH_CLI")
        esbuild_default = BLOOD_DIR / "compiler" / ".nsh" / "esbuild"
        esbuild = find_tool(
            args.esbuild, "BSH_ESBUILD", [esbuild_default]
        )
        if esbuild is None:
            raise CompatError(
                f"esbuild not found: pass --esbuild/BSH_ESBUILD or prepare {esbuild_default}"
            )
        nsh = None
        if not args.no_reference and not args.diagnostic_cases:
            if args.nsh == "none":
                nsh = None
            else:
                nsh_candidates = [ROOT / "target" / "debug" / "nsh"]
                if shutil.which("nsh"):
                    nsh_candidates.append(Path(shutil.which("nsh")))
                nsh = find_tool(args.nsh, "BSH_REFERENCE_NSH", nsh_candidates)
        scratch = scratch_root(args.scratch)
        targets = discover_targets(args.suite, args.targets)
        if not targets:
            raise CompatError("no compatibility targets matched")
        if args.harness == "off":
            harness_available = False
        elif args.harness == "on":
            harness_available = detect_harness(str(bsh), args.timeout, args.min_mem_gib)
            if not harness_available:
                raise CompatError(
                    f"ordered compatibility harness not available in {bsh}"
                )
        else:
            harness_available = detect_harness(str(bsh), args.timeout, args.min_mem_gib)
        if args.diagnostic_cases and not harness_available:
            raise CompatError(
                "--diagnostic-cases requires the ordered Blood CLI harness"
            )
    except CompatError as exc:
        print(f"compat: error: {exc}", file=sys.stderr)
        return 2

    diagnostic = args.diagnostic_cases
    records = []
    selected_names = {
        item.strip() for item in args.targets.split(",") if item.strip()
    }
    for target in targets:
        script_path = Path(target["script_abs"])
        if not script_path.is_file():
            print(f"compat: warning: missing script {script_path}", file=sys.stderr)
            continue
        steps = parse_script(script_path)
        stats = script_stats(steps)
        opts, applied_lines = initial_options(steps)
        if diagnostic and not diagnostic_eligible(target, steps):
            if selected_names and (target["id"] in selected_names or target["name"] in selected_names):
                print(
                    f"compat: error: {target['id']} is not diagnostic-eligible "
                    "(case domain without startup overrides required)",
                    file=sys.stderr,
                )
                return 2
            continue
        deferred = bool(target.get("deferred")) and not args.include_deferred and not diagnostic
        record = {
            "id": target["id"],
            "kind": target["kind"],
            "name": target["name"],
            "entry": target["entry"],
            "script": target["script"],
            "deferred": deferred,
            "diagnostic": diagnostic,
            "ordered_acceptance": not diagnostic,
            "script_stats": stats,
            "options": {
                "width": opts["width"],
                "height": opts["height"],
                **({"platform": opts["platform"]} if "platform" in opts else {}),
                **({"font_scale": opts["font_scale"]} if "font_scale" in opts else {}),
            },
            "blood": None,
            "reference": {"ran": False, "reason": "disabled"},
            "comparison": {"ran": False},
        }
        if deferred:
            record["blood"] = deferred_blood()
            record["reference"] = {"ran": False, "reason": "deferred"}
            records.append(record)
            if not args.json:
                print(f"{target['id']}: blood=deferred", file=sys.stderr)
            continue
        record["blood"] = run_blood(
            target, steps, stats, opts, applied_lines,
            str(bsh), str(esbuild), args.timeout, args.min_mem_gib,
            harness=harness_available,
            isolate_cases=diagnostic,
        )
        if diagnostic:
            record["reference"] = {"ran": False, "reason": "diagnostic mode"}
            record["comparison"] = {"ran": False}
        else:
            run_ref = (
                nsh is not None
                and target["kind"] == "example"
                or (nsh is not None and target["kind"] == "case" and args.reference_cases)
            )
            if run_ref and nsh is not None:
                record["reference"] = run_reference(
                    target, steps, opts, applied_lines,
                    str(nsh), scratch, args.timeout, args.min_mem_gib,
                )
            elif args.no_reference:
                record["reference"] = {"ran": False, "reason": "disabled"}
            elif nsh is None:
                record["reference"] = {"ran": False, "reason": "nsh binary not available"}
            else:
                record["reference"] = {"ran": False, "reason": "reference cases not requested"}
            record["comparison"] = compare(record["blood"], record["reference"])
        records.append(record)
        if not args.json:
            blood = record["blood"]
            launch = blood["launch"]
            status = "ok" if launch["ok"] else f"FAIL[{launch['category']}] {launch['message']}"
            bc = blood["check_counts"]
            harness = blood.get("harness", {})
            line = (
                f"{target['id']}: blood={status}; "
                f"checks={bc['pass']}/{bc['fail']}/{bc['blocked']}/{bc.get('unsupported', 0)} "
                f"(pass/fail/blocked/unsupported); "
                f"engines={harness.get('engine_opens', 0)}; "
                f"bundles={harness.get('bundle_loads', 0)}"
            )
            ref = record["reference"]
            if ref.get("ran"):
                rc = ref["check_counts"]
                line += (
                    f" ref={rc['pass']}/{rc['fail']}/{rc['blocked']}"
                    + (f" error={ref.get('error')}" if not ref.get("ok") else "")
                )
            print(line, file=sys.stderr)

    if diagnostic and not records:
        print("compat: error: no diagnostic-eligible targets matched", file=sys.stderr)
        return 2
    total = aggregate(records)
    gate = []
    if args.gate:
        baseline_passing = None
        if args.baseline_json:
            try:
                baseline_passing = load_baseline_passing(args.baseline_json)
            except CompatError as exc:
                gate.append(f"baseline: {exc}")
        gate.extend(gate_failures(records, total, baseline_passing))
    if args.json:
        if diagnostic:
            payload = {
                "mode": "diagnostic-cases",
                "acceptance": False,
                "totals": total,
                "targets": records,
            }
        else:
            payload = {"totals": total, "targets": records}
            if args.gate:
                payload["gate"] = {"ok": not gate, "failures": gate}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        if diagnostic:
            print_diagnostic_text(records, total)
        else:
            print()
            print_text(records, total)
        if args.gate:
            if gate:
                print("\nGate failures:", file=sys.stderr)
                for failure in gate:
                    print(f"  - {failure}", file=sys.stderr)
            else:
                print("\nGate: ok")
    if args.write_compat:
        command = "PATH=/tmp/bsh-sdk:$PATH python3 blood/compat.py --write-compat"
        COMPAT_MD.write_text(markdown_report(records, total, command), encoding="utf-8")
        if not args.json:
            print(f"\nwrote {COMPAT_MD.relative_to(ROOT)}")
    if args.gate and gate:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
