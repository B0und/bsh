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

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
NODE_RE = re.compile(
    r'^(?P<indent> *)(?P<kind>[A-Za-z]+) #\d+ frame=\S+ \S+ '
    r'label="(?P<label>(?:\\.|[^"\\])*)"(?P<rest>.*)$'
)
TEXT_ATTR_RE = re.compile(r' text="((?:\\.|[^"\\])*)"')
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
    assertions = sum(1 for s in steps if s["verb"] in ASSERT_VERBS)
    unsupported = Counter(
        s["verb"] for s in steps if s["verb"] in OTHER_ASSERTION_VERBS
    )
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
        "assertions": assertions,
        "unsupported_assertions": dict(unsupported),
        "unsupported_assertions_total": sum(unsupported.values()),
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


def parse_dump_texts(text: str):
    """Top-level Text/Input strings from bsh's tree dump (no nested inline dupes)."""
    texts = []
    stack = []
    for raw in text.splitlines():
        line = ANSI_RE.sub("", raw).rstrip("\r")
        match = NODE_RE.match(line)
        if not match:
            continue
        depth = len(match.group("indent")) // 2
        while stack and stack[-1][0] >= depth:
            stack.pop()
        kind = match.group("kind")
        text_match = TEXT_ATTR_RE.search(match.group("rest"))
        if kind in ("Text", "Input") and text_match:
            if not any(ancestor_kind in ("Text", "Literal", "Input")
                       for _, ancestor_kind in stack):
                texts.append(unescape_dump(text_match.group(1)))
        stack.append((depth, kind))
    return texts


def run_command(argv, timeout, cwd=ROOT, min_mem_gib=0.0):
    check_memory(min_mem_gib)
    started = time.monotonic()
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
        return {
            "code": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "timed_out": False,
            "elapsed": time.monotonic() - started,
        }
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return {
            "code": None,
            "stdout": out,
            "stderr": err,
            "timed_out": True,
            "elapsed": time.monotonic() - started,
        }


def classify_failure(proc, timeout):
    if proc["timed_out"]:
        return "timeout", f"timed out after {timeout:g}s"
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


def run_blood(target, steps, stats, opts, applied_lines, bsh, esbuild, timeout, min_mem_gib):
    launch_cmd = bsh_argv(bsh, esbuild, target["entry_abs"], opts["width"], opts["height"], [])
    launch_proc = run_command(launch_cmd, timeout, min_mem_gib=min_mem_gib)
    launch = {
        "ok": False,
        "category": None,
        "message": None,
        "elapsed": round(launch_proc["elapsed"], 3),
        "width": opts["width"],
        "height": opts["height"],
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
    launch_texts = parse_dump_texts(launch_proc["stdout"]) if launch["ok"] else []

    if not launch["ok"]:
        for step in steps:
            if step["verb"] in ASSERT_VERBS:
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
            "checks": checks,
            "check_counts": count_checks(checks),
            "actions": {
                "executed": 0,
                "blocked": actions_blocked,
                "unsupported": dict(unsupported_actions),
            },
        }

    actions = []
    pending = []
    diverged = None
    cache = {(): launch_texts}

    def flush():
        nonlocal diverged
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
                texts = parse_dump_texts(proc["stdout"])
                cache[key] = texts
        if error is not None:
            for step in pending:
                checks[step["line"]] = {
                    "verb": step["verb"],
                    "want": step["arg"],
                    "status": "fail",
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
        "checks": checks,
        "check_counts": count_checks(checks),
        "actions": {
            "executed": actions_ok,
            "blocked": actions_blocked,
            "unsupported": dict(unsupported_actions),
        },
    }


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
        "blood_launched": 0,
        "blood_launch_failed": 0,
        "checks_total": 0,
        "blood_pass": 0,
        "blood_fail": 0,
        "blood_blocked": 0,
        "unsupported_assertions": Counter(),
        "unsupported_assertions_total": 0,
        "script_actions_total": 0,
        "metadata_covers": 0,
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
    }
    blockers = defaultdict(lambda: {"count": 0, "targets": [], "messages": Counter()})
    for target in targets:
        stats = target["script_stats"]
        total["checks_total"] += stats["assertions"]
        total["unsupported_assertions"].update(stats["unsupported_assertions"])
        total["unsupported_assertions_total"] += stats["unsupported_assertions_total"]
        total["script_actions_total"] += stats["actions_total"]
        total["metadata_covers"] += stats["metadata_covers"]
        blood = target["blood"]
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
    total["unsupported_assertions"] = dict(total["unsupported_assertions"])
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
    print("Blood compatibility triage")
    print(
        f"targets={total['targets']} blood_launched={total['blood_launched']} "
        f"blood_launch_failed={total['blood_launch_failed']} "
        f"fixture_assertions={total['checks_total']}"
    )
    print(
        f"blood checks: pass={total['blood_pass']} fail={total['blood_fail']} "
        f"blocked={total['blood_blocked']}; "
        f"unsupported assertion steps={total['unsupported_assertions_total']} "
        f"{total['unsupported_assertions']}"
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
        blood = target["blood"]
        launch = blood["launch"]
        status = "ok" if launch["ok"] else f"FAIL[{launch['category']}]"
        if not launch["ok"]:
            status += f" {launch['message']}"
        bc = blood["check_counts"]
        line = (
            f"{target['id']}: blood={status}; checks pass={bc['pass']} fail={bc['fail']} "
            f"blocked={bc['blocked']}; unsupported_assertions="
            f"{target['script_stats']['unsupported_assertions_total']}"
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
        print("\nLaunch blockers:")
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
    args = parser.parse_args(argv)

    if args.timeout <= 0:
        print("compat: error: --timeout must be positive", file=sys.stderr)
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
        if not args.no_reference:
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
    except CompatError as exc:
        print(f"compat: error: {exc}", file=sys.stderr)
        return 2

    records = []
    for target in targets:
        script_path = Path(target["script_abs"])
        if not script_path.is_file():
            print(f"compat: warning: missing script {script_path}", file=sys.stderr)
            continue
        steps = parse_script(script_path)
        stats = script_stats(steps)
        opts, applied_lines = initial_options(steps)
        record = {
            "id": target["id"],
            "kind": target["kind"],
            "name": target["name"],
            "entry": target["entry"],
            "script": target["script"],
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
        record["blood"] = run_blood(
            target, steps, stats, opts, applied_lines,
            str(bsh), str(esbuild), args.timeout, args.min_mem_gib,
        )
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
            ref = record["reference"]
            ref_text = ""
            if ref.get("ran"):
                rc = ref["check_counts"]
                ref_text = (
                    f" ref={rc['pass']}/{rc['fail']}/{rc['blocked']}"
                    + (f" error={ref.get('error')}" if not ref.get("ok") else "")
                )
            print(
                f"{target['id']}: blood={status}; "
                f"checks={bc['pass']}/{bc['fail']}/{bc['blocked']}"
                f"{ref_text}",
                file=sys.stderr,
            )

    total = aggregate(records)
    if args.json:
        print(json.dumps({"totals": total, "targets": records}, ensure_ascii=False, indent=2))
    else:
        print()
        print_text(records, total)

    if args.write_compat:
        command = "PATH=/tmp/bsh-sdk:$PATH python3 blood/compat.py --write-compat"
        COMPAT_MD.write_text(markdown_report(records, total, command), encoding="utf-8")
        if not args.json:
            print(f"\nwrote {COMPAT_MD.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
