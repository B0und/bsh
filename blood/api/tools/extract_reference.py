#!/usr/bin/env python3
"""Extract the bsh.api registry from the Rust reference repository.

The package itself is pure Blood. This development tool reads the pinned
reference commit with `git show` (never the worktree) and derives the typed
registry data, the reference manifest test, and the expected manifest. It
uses only Python's standard library; the Rust/Node reference is not needed at
runtime.

    python3 tools/extract_reference.py --check
    python3 tools/extract_reference.py --write
    python3 tools/extract_reference.py --manifest

The reference repository defaults to the one containing this tool; `--repo`
selects another checkout.
"""

from __future__ import annotations

import argparse
import pathlib
import re
import subprocess
import sys

REVISION = "73a65255a7e7efd6df5344f8e415e7b1a46295f0"
SHORT_REVISION = REVISION[:9]

PLATFORM_ORDER = ["ios", "android", "macos", "windows", "linux", "web"]

REFERENCE_FILES = [
    "crates/nsh-bundler/src/jsx.rs",
    "crates/nsh-bundler/src/plugin.rs",
    "crates/nsh-core/src/js/mod.rs",
    "crates/nsh-core/src/ops.rs",
    "crates/nsh-core/src/platform.rs",
    "crates/nsh-js/src/dom.rs",
    "crates/nsh-js/src/modules.rs",
    "crates/nsh-js/src/host.rs",
    "crates/nsh-js/src/platform_modules.rs",
    "crates/nsh-js/src/list.rs",
    "crates/nsh-js/src/canvas.rs",
    "crates/nsh-js/src/navigation.rs",
    "crates/nsh-js/src/env.rs",
    "crates/nsh-js/src/i18n.rs",
]


def fail(message: str) -> "NoReturn":
    raise SystemExit(f"extract_reference: {message}")


class Reference:
    def __init__(self, repo: pathlib.Path):
        self.repo = repo
        self.files: dict[str, str] = {}
        resolved = self._git("rev-parse", f"{REVISION}^{{commit}}").strip()
        if resolved != REVISION:
            fail(f"reference revision {REVISION} resolved to {resolved}")
        for path in REFERENCE_FILES:
            self.files[path] = self._git("show", f"{REVISION}:{path}")

    def _git(self, *args: str) -> str:
        try:
            return subprocess.check_output(
                ["git", "-C", str(self.repo), *args], text=True, stderr=subprocess.PIPE
            )
        except (OSError, subprocess.CalledProcessError) as error:
            detail = getattr(error, "stderr", "") or str(error)
            fail(f"git {' '.join(args)}: {detail.strip()}")
            raise AssertionError("unreachable")

    def file(self, path: str) -> str:
        if path not in self.files:
            fail(f"unread reference file {path}")
        return self.files[path]


# --- Rust source helpers ---------------------------------------------------------------


def skip_ws_comments(text: str, i: int) -> int:
    n = len(text)
    while i < n:
        if text[i].isspace():
            i += 1
        elif text.startswith("//", i):
            nl = text.find("\n", i)
            i = n if nl < 0 else nl + 1
        elif text.startswith("/*", i):
            depth = 1
            i += 2
            while i < n and depth:
                if text.startswith("/*", i):
                    depth += 1
                    i += 2
                elif text.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
        else:
            break
    return i


def raw_string_at(text: str, i: int) -> tuple[str, int] | None:
    m = re.match(r"(?:br|cr|r)(#*)\"", text[i:])
    if not m:
        return None
    hashes = m.group(1)
    start = i + m.end()
    terminator = '"' + hashes
    end = text.find(terminator, start)
    if end < 0:
        fail("unterminated raw string literal")
    return text[start:end], end + len(terminator)


def decode_escape(text: str, i: int) -> tuple[str, int]:
    n = len(text)
    if i >= n:
        fail("unterminated escape")
    c = text[i]
    if c == "n":
        return "\n", i + 1
    if c == "r":
        return "\r", i + 1
    if c == "t":
        return "\t", i + 1
    if c == "0":
        return "\0", i + 1
    if c in ("\\", "'", '"'):
        return c, i + 1
    if c == "x":
        return chr(int(text[i + 1 : i + 3], 16)), i + 3
    if c == "u" and i + 1 < n and text[i + 1] == "{":
        end = text.index("}", i + 2)
        return chr(int(text[i + 2 : end], 16)), end + 1
    if c == "\n":
        i += 1
        while i < n and text[i] in " \t\r\n":
            i += 1
        return "", i
    fail(f"unsupported Rust escape \\{c}")


def string_at(text: str, i: int) -> tuple[str, int] | None:
    raw = raw_string_at(text, i)
    if raw is not None:
        return raw
    if i >= len(text) or text[i] != '"':
        return None
    i += 1
    out = []
    while i < len(text):
        c = text[i]
        if c == '"':
            return "".join(out), i + 1
        if c == "\\":
            piece, i = decode_escape(text, i + 1)
            out.append(piece)
        else:
            out.append(c)
            i += 1
    fail("unterminated string literal")
    raise AssertionError("unreachable")


def skip_char_or_lifetime(text: str, i: int) -> int:
    # A char literal has a closing quote within a short escape; a lifetime
    # does not. Both are skipped without changing delimiter depth.
    if text[i] != "'":
        return i + 1
    if i + 1 < len(text) and text[i + 1] == "\\":
        end = text.find("'", i + 2)
        return i + 1 if end < 0 else end + 1
    if i + 2 < len(text) and text[i + 2] == "'":
        return i + 3
    return i + 1


OPEN_TO_CLOSE = {"(": ")", "[": "]", "{": "}"}


def matching(text: str, start: int) -> int:
    opener = text[start]
    closer = OPEN_TO_CLOSE[opener]
    depth = 1
    i = start + 1
    while i < len(text):
        c = text[i]
        if c in ('"', "r") or (c in "bc" and text.startswith('"', i + 1)):
            piece = raw_string_at(text, i) or (
                string_at(text, i) if c == '"' else None
            )
            if piece is not None:
                _, i = piece
                continue
            if text.startswith('r"', i):
                found = raw_string_at(text, i)
                if found:
                    _, i = found
                    continue
        if c == "/" and i + 1 < len(text) and text[i + 1] in "/*":
            i = skip_ws_comments(text, i)
            continue
        if c == "'":
            i = skip_char_or_lifetime(text, i)
            continue
        if c == opener:
            depth += 1
        elif c == closer:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    fail(f"unbalanced {opener}")


def split_top(text: str) -> list[str]:
    """Split comma-separated items at depth 0, keeping source slices."""
    items = []
    start = skip_ws_comments(text, 0)
    i = start
    while i < len(text):
        c = text[i]
        piece = string_at(text, i) if c in ('"', "r") else None
        if piece is None and c in ('b', 'c') and i + 1 < len(text) and text[i + 1] in ('"', "r"):
            piece = raw_string_at(text, i) or string_at(text, i + 1)
            if piece is not None:
                piece = (piece[0], piece[1])
        if piece is not None:
            _, i = piece
            continue
        if c == "/" and i + 1 < len(text) and text[i + 1] in "/*":
            i = skip_ws_comments(text, i)
            continue
        if c == "'":
            i = skip_char_or_lifetime(text, i)
            continue
        if c in OPEN_TO_CLOSE:
            i = matching(text, i) + 1
            continue
        if c == ",":
            piece_text = text[start:i].strip()
            if piece_text:
                items.append(piece_text)
            start = skip_ws_comments(text, i + 1)
            i = start
            continue
        i += 1
    tail = text[start:].strip()
    if tail:
        items.append(tail)
    return items


def const_array(text: str, name: str) -> list[str]:
    pattern = re.compile(r"\bconst\s+" + re.escape(name) + r"\b[^=;]*=\s*&?\s*\[")
    match = pattern.search(text)
    if not match:
        fail(f"const array {name} not found")
    open_idx = match.end() - 1
    end = matching(text, open_idx)
    return split_top(text[open_idx + 1 : end])


def parse_string_literal(expr: str) -> str:
    expr = expr.strip()
    while expr.startswith("&"):
        expr = expr[1:].strip()
    piece = string_at(expr, 0)
    if piece is None or piece[1] != len(expr):
        fail(f"expected one string literal, got {expr!r}")
    return piece[0]


def first_string_literal(expr: str) -> str:
    i = skip_ws_comments(expr, 0)
    piece = string_at(expr, i)
    if piece is None:
        fail(f"expected a string literal in {expr!r}")
    return piece[0]


def string_literals(expr: str) -> list[str]:
    out = []
    i = 0
    while i < len(expr):
        c = expr[i]
        if c == "/" and i + 1 < len(expr) and expr[i + 1] in "/*":
            i = skip_ws_comments(expr, i)
            continue
        if c == "'":
            i = skip_char_or_lifetime(expr, i)
            continue
        piece = string_at(expr, i) if c in ('"', "r") else None
        if piece is not None:
            out.append(piece[0])
            i = piece[1]
            continue
        i += 1
    return out


def call_args(expr: str, marker: str) -> str:
    idx = expr.find(marker)
    if idx < 0:
        fail(f"{marker} not found in {expr!r}")
    open_idx = expr.find("(", idx + len(marker) - 1)
    if open_idx < 0:
        fail(f"no call parenthesis for {marker}")
    end = matching(expr, open_idx)
    return expr[open_idx + 1 : end]


def parse_signature_expr(ts_expr: str) -> str:
    ts_expr = ts_expr.strip()
    if "Ts::function(" in ts_expr:
        inner = call_args(ts_expr, "Ts::function(")
        args = split_top(inner)
        if len(args) != 2:
            fail(f"Ts::function expects two arguments: {ts_expr!r}")
        sigs_expr = args[1].strip()
        if not sigs_expr.startswith("&"):
            fail(f"Ts::function signatures are not a slice: {sigs_expr!r}")
        bracket = sigs_expr.find("[")
        if bracket < 0:
            fail(f"Ts::function signatures are not an array: {sigs_expr!r}")
        end = matching(sigs_expr, bracket)
        sigs = [parse_string_literal(item) for item in split_top(sigs_expr[bracket + 1 : end])]
        if not sigs:
            fail("Ts::function has no signatures")
        return "\n".join(sigs)
    if "Ts::value(" in ts_expr:
        inner = call_args(ts_expr, "Ts::value(")
        args = split_top(inner)
        if len(args) != 2:
            fail(f"Ts::value expects two arguments: {ts_expr!r}")
        return parse_string_literal(args[1])
    fail(f"unsupported Ts declaration in {ts_expr!r}")
    raise AssertionError("unreachable")


def parse_table_item(item: str) -> tuple[str, str, str]:
    item = item.strip()
    if not item.startswith("("):
        fail(f"table item is not a tuple: {item!r}")
    end = matching(item, 0)
    if item[end + 1 :].strip():
        fail(f"trailing text after table tuple: {item!r}")
    parts = split_top(item[1:end])
    if len(parts) != 3:
        fail(f"table item does not have three fields: {item!r}")
    return first_string_literal(parts[0]), parts[1].strip(), parts[2].strip()


def parse_export(ex: str) -> tuple[str, str, int | None]:
    """Returns (kind, callee/value expression, arity or None)."""
    ex = ex.strip()
    if "Export::Function(" in ex:
        inner = call_args(ex, "Export::Function(")
        args = split_top(inner)
        if len(args) != 2:
            fail(f"Export::Function expects two arguments: {ex!r}")
        callee = args[0].strip()
        try:
            arity = int(args[1].strip())
        except ValueError:
            fail(f"Export::Function arity is not an integer: {args[1]!r}")
        return "function", callee, arity
    if "Export::Value(" in ex:
        return "value", call_args(ex, "Export::Value("), None
    fail(f"unsupported export expression: {ex!r}")
    raise AssertionError("unreachable")


# --- Reference extraction --------------------------------------------------------------


def extract_primitives():
    ref = Reference(REPO)
    primitives = []
    for item in const_array(ref.file("crates/nsh-bundler/src/jsx.rs"), "PRIMITIVES"):
        item = item.strip()
        if not item.startswith("("):
            fail(f"primitive item is not a tuple: {item!r}")
        end = matching(item, 0)
        parts = split_top(item[1:end])
        if len(parts) != 3:
            fail(f"primitive item does not have three fields: {item!r}")
        module = parse_string_literal(parts[0])
        export = parse_string_literal(parts[1])
        compiled = parts[2].strip()
        if compiled.startswith("Compiled::Host("):
            kind = "host"
            tag = parse_string_literal(call_args(compiled, "Compiled::Host("))
        elif compiled == "Compiled::List":
            kind = "list"
            tag = "list"
        elif compiled.startswith("Compiled::Component("):
            kind = "component"
            tag = parse_string_literal(call_args(compiled, "Compiled::Component("))
        else:
            fail(f"unsupported compiled primitive: {compiled!r}")
        primitives.append(
            {"module": module, "export": export, "kind": kind, "tag": tag}
        )
    return primitives


REPO: pathlib.Path


def load_sources():
    ref = Reference(REPO)
    return ref


def extract_tags(ref: Reference) -> list[str]:
    text = ref.file("crates/nsh-core/src/ops.rs")
    m = re.search(r"impl Tag\s*\{.*?pub fn from_name\(name: &str\) -> Option<Tag>\s*\{", text, re.S)
    if not m:
        fail("Tag::from_name not found")
    open_idx = m.end() - 1
    body = text[open_idx + 1 : matching(text, open_idx)]
    tags = re.findall(r'"([a-z]+)"\s*=>\s*Tag::', body)
    if not tags:
        fail("no Tag names extracted")
    return tags


def extract_os_names(ref: Reference) -> list[str]:
    text = ref.file("crates/nsh-core/src/platform.rs")
    m = re.search(r"impl Os\s*\{.*?pub fn name\(self\) -> &'static str\s*\{", text, re.S)
    if not m:
        fail("Os::name not found")
    open_idx = m.end() - 1
    body = text[open_idx + 1 : matching(text, open_idx)]
    names = re.findall(r'Os::(\w+)\s*=>\s*"([a-z]+)"', body)
    mapping = dict(names)
    ordered = [mapping.get(name) for name in ["Ios", "Android", "MacOs", "Windows", "Linux", "Web"]]
    if None in ordered or len(set(ordered)) != len(ordered):
        fail(f"unexpected Os::name mapping: {names!r}")
    return ordered  # type: ignore[return-value]


def extract_native_modules(ref: Reference) -> list[str]:
    text = ref.file("crates/nsh-core/src/js/mod.rs")
    m = re.search(r"pub const NATIVE_MODULES: &\[&str\] = &\[(.*?)\];", text, re.S)
    if not m:
        fail("NATIVE_MODULES not found")
    return re.findall(r'"([^"]+)"', m.group(1))


def export_items(ref: Reference, export: str) -> list[tuple[str, str, str, str, str]]:
    """Find export `export` in the runtime's export tables.

    Returns (file, const, export_kind, export_expr, ts_expr).
    """
    tables = [
        ("crates/nsh-js/src/modules.rs", "NSH"),
        ("crates/nsh-js/src/modules.rs", "IMAGE_EXPORTS"),
        ("crates/nsh-js/src/list.rs", "EXPORTS"),
        ("crates/nsh-js/src/canvas.rs", "EXPORTS"),
        ("crates/nsh-js/src/navigation.rs", "EXPORTS"),
        ("crates/nsh-js/src/env.rs", "ELEMENTS"),
        ("crates/nsh-js/src/platform_modules.rs", "IOS_EXPORTS"),
        ("crates/nsh-js/src/platform_modules.rs", "WEBVIEW_EXPORTS"),
        ("crates/nsh-js/src/platform_modules.rs", "VIDEO_EXPORTS"),
    ]
    found = []
    for path, const in tables:
        for item in const_array(ref.file(path), const):
            if not item.lstrip().startswith("("):
                continue
            name, ex, ts = parse_table_item(item)
            if name == export:
                found.append((path, const, item, ex, ts))
    return found


def host_component_arity(ref: Reference) -> int:
    text = ref.file("crates/nsh-js/src/dom.rs")
    m = re.search(
        r"fn host_component\(.*?JS_NewCFunctionData\(cx, Some\(render_host\), (\d+),",
        text,
        re.S,
    )
    if not m:
        fail("host_component JS_NewCFunctionData arity not found")
    return int(m.group(1))


def extract_primitive_records(primitives, ref, tags, os_names, native_modules):
    result = []
    for p in primitives:
        matches = export_items(ref, p["export"])
        if len(matches) != 1:
            fail(
                f"primitive {p['module']}:{p['export']} matched {len(matches)} export tables"
            )
        _, const, item, ex, ts = matches[0]
        kind, value_expr, arity = parse_export(ex)
        if kind == "function":
            if arity is None:
                fail(f"function export {p['export']} has no arity")
            export_arity = arity
        else:
            if "dom::host_component" in item or "host_component" in item:
                export_arity = host_component_arity(ref)
            else:
                lengths = re.findall(r"new_function\([^;]*?,\s*(\d+)\s*\)", item, re.S)
                if not lengths:
                    fail(f"cannot derive arity of value export {p['export']}")
                export_arity = int(lengths[0])
            if "new_function" in item:
                lengths = re.findall(r"new_function\([^;]*?,\s*(\d+)\s*\)", item, re.S)
                if lengths and int(lengths[0]) != export_arity:
                    fail(f"conflicting arities for {p['export']}: {lengths}")
        signature = parse_signature_expr(ts)
        if p["tag"] not in tags:
            fail(f"primitive {p['export']} has unknown host tag {p['tag']!r}")
        if p["module"] not in native_modules and p["module"] != "nsh/base":
            fail(f"primitive {p['export']} has unknown module {p['module']!r}")
        platforms = {name: True for name in PLATFORM_ORDER}
        os_refs = re.findall(r"Os::(\w+)", item)
        if os_refs:
            # A platform-gated export must test the OS explicitly and render
            # nothing elsewhere. `InputAccessoryView` is the reference case.
            compared = re.findall(r"os\(cx\)\s*==\s*Os::(\w+)", item)
            gate_variants = set(compared)
            if not gate_variants or "nothing" not in item:
                fail(f"unrecognized platform gate for {p['export']}: {item!r}")
            if set(os_refs) != gate_variants:
                fail(f"inconsistent Os variants for {p['export']}: {os_refs!r}")
            # Map Rust Os variant names by their reference name order.
            variant_to_name = {
                "Ios": "ios",
                "Android": "android",
                "MacOs": "macos",
                "Windows": "windows",
                "Linux": "linux",
                "Web": "web",
            }
            allowed = {variant_to_name[v] for v in gate_variants}
            platforms = {name: name in allowed for name in PLATFORM_ORDER}
        result.append(
            {
                **p,
                "export_kind": kind,
                "arity": export_arity,
                "platforms": platforms,
                "signature": signature,
                "source_table": const,
            }
        )
    return result


def function_doc_body(ref: Reference, callee: str) -> tuple[str, str, str]:
    if callee.startswith("crate::"):
        parts = callee.split("::")
        if len(parts) != 3:
            fail(f"unexpected callee path {callee!r}")
        module, fn = parts[1], parts[2]
        path = {
            "list": "crates/nsh-js/src/list.rs",
            "i18n": "crates/nsh-js/src/i18n.rs",
            "env": "crates/nsh-js/src/env.rs",
        }.get(module)
        if path is None:
            fail(f"unknown callee module {callee!r}")
    else:
        if "::" in callee:
            fail(f"unexpected callee path {callee!r}")
        path, fn = "crates/nsh-js/src/dom.rs", callee
    text = ref.file(path)
    pattern = re.compile(
        r"(?m)^(?P<indent>[ \t]*)(?:pub(?:\(crate\))?\s+)?(?:unsafe\s+)?(?:extern\s+\"C\"\s+)?fn\s+"
        + re.escape(fn)
        + r"\b"
    )
    matches = list(pattern.finditer(text))
    if len(matches) != 1:
        fail(f"function {fn} in {path} matched {len(matches)} definitions")
    m = matches[0]
    line_start = text.rfind("\n", 0, m.start()) + 1
    start = line_start
    doc_lines = []
    while start > 0:
        prev_end = start - 1
        prev_start = text.rfind("\n", 0, prev_end) + 1
        line = text[prev_start:prev_end]
        if line.lstrip().startswith("///"):
            doc_lines.append(line.lstrip()[3:].lstrip())
            start = prev_start
        else:
            break
    doc_lines.reverse()
    doc = "\n".join(doc_lines)
    brace = text.find("{", m.end())
    if brace < 0:
        fail(f"function {fn} has no body")
    end = matching(text, brace)
    body = text[brace + 1 : end]
    return doc, body, path


def call_arities(ref: Reference, name: str) -> list[int]:
    """Argument counts of generated or test calls in the JSX compiler/plugin."""
    counts = []
    sources = [
        ref.file("crates/nsh-bundler/src/jsx.rs"),
        ref.file("crates/nsh-bundler/src/plugin.rs"),
    ]
    patterns = [
        re.compile(r"_\$" + re.escape(name) + r"\("),
        re.compile(r"\{" + re.escape(name) + r"\}\("),
    ]
    for source in sources:
        for literal in string_literals(source):
            for pattern in patterns:
                pos = 0
                while True:
                    m = pattern.search(literal, pos)
                    if not m:
                        break
                    open_idx = m.end() - 1
                    try:
                        end = matching(literal, open_idx)
                    except SystemExit:
                        pos = m.end()
                        continue
                    inner = literal[open_idx + 1 : end]
                    counts.append(len(split_top(inner)) if inner.strip() else 0)
                    pos = end + 1
    return counts


# The reference exports nsh:rt without TypeScript declarations (`Ts::Internal`)
# and its natives take untyped JS arguments. Parameter names, optionality,
# variadic form, arity and kind are extracted from the source tables, doc call
# headers, implementation argument reads and generated compiler calls below;
# the type vocabulary here only annotates those extracted parameters and is
# checked against their names.
RT_TYPES = {
    "element": ({"tag": "string"}, "Node"),
    "text": ({"value": "unknown"}, "Node"),
    "append": ({"parent": "Node", "child": "Child"}, "void"),
    "insert": ({"parent": "Node", "value": "Child", "marker": "Node"}, "void"),
    "prop": ({"node": "Node", "name": "string", "value": "unknown"}, "void"),
    "bindProp": (
        {"node": "Node", "name": "string", "get": "() => unknown"},
        "void",
    ),
    "spread": (
        {
            "node": "Node",
            "props": "Props | (() => Props)",
            "skip": "object",
        },
        "void",
    ),
    "component": ({"Comp": "Component", "props": "Props"}, "Child"),
    "cond": (
        {
            "when": "() => unknown",
            "then": "() => Child",
            "otherwise": "() => Child",
        },
        "Child",
    ),
    "each": (
        {
            "list": "() => unknown",
            "render": "(item: unknown, index: number) => Child",
            "key": "((item: unknown, index: number) => unknown) | string | number",
        },
        "EachHandle",
    ),
    "merge": ({"sources": "SpreadSource[]"}, "Props"),
    "list": ({"props": "ListProps"}, "Node"),
    "setup": (
        {
            "tailwind": "string | null",
            "theme": "string | null",
            "appearance": "string | null",
            "statusBar": "string | null",
            "app": "string | null",
        },
        "void",
    ),
    "i18n": ({"json": "string"}, "void"),
    "font": ({"uri": "string", "family": "string"}, "string"),
    "metaUrl": ({"path": "string"}, "string"),
    "template": ({"desc": "TemplateDesc"}, "Template"),
    "clone": ({"template": "Template"}, "Node"),
    "ref": ({"target": "unknown", "node": "Node", "name": "string"}, "boolean"),
    "target": ({"release": "string"}, "void"),
}


def extract_rt_records(ref: Reference):
    entries = []
    for item in const_array(ref.file("crates/nsh-js/src/dom.rs"), "RT_EXPORTS"):
        name, ex, ts = parse_table_item(item)
        if ts.strip() != "Ts::Internal":
            fail(f"nsh:rt export {name} is no longer Ts::Internal: {ts!r}")
        kind, callee, arity = parse_export(ex)
        if kind != "function" or arity is None:
            fail(f"nsh:rt export {name} is not an Export::Function with arity")
        entries.append({"name": name, "callee": callee, "arity": arity})
    names = [e["name"] for e in entries]
    if len(names) != len(set(names)):
        fail(f"duplicate nsh:rt exports in reference: {names}")
    helpers_meta = re.search(
        r"const HELPERS: &\[&str\] = &\[(.*?)\];",
        ref.file("crates/nsh-bundler/src/jsx.rs"),
        re.S,
    )
    if not helpers_meta:
        fail("HELPERS not found")
    helpers = re.findall(r'"([^"]+)"', helpers_meta.group(1))
    unknown_helpers = [h for h in helpers if h not in names]
    if unknown_helpers:
        fail(f"JSX helper not exported by nsh:rt: {unknown_helpers}")
    globals_m = re.search(
        r"const GLOBALS: &\[&str\] = &\[(.*?)\];",
        ref.file("crates/nsh-bundler/src/jsx.rs"),
        re.S,
    )
    if not globals_m:
        fail("GLOBALS not found")
    globals_ = re.findall(r'"([^"]+)"', globals_m.group(1))
    if globals_ != ["If", "Each"]:
        fail(f"unexpected compiler globals: {globals_}")

    records = []
    for entry in entries:
        name = entry["name"]
        doc, body, path = function_doc_body(ref, entry["callee"])
        invocations = re.findall(r"`([A-Za-z_][A-Za-z0-9_]*)\(([^)]*)\)`", doc)
        matching_inv = [args for inv, args in invocations if inv == name]
        if not matching_inv:
            fail(f"doc call shape for nsh:rt {name} not found in {path}: {doc!r}")
        if len(matching_inv) > 1:
            fail(f"ambiguous doc call shape for nsh:rt {name}: {matching_inv!r}")
        arg_text = matching_inv[0].strip()
        raw_params = [] if not arg_text else [p.strip() for p in arg_text.split(",")]
        params = []
        variadic = False
        for index, token in enumerate(raw_params):
            opt = False
            if token.startswith("..."):
                if index != len(raw_params) - 1:
                    fail(f"non-trailing variadic parameter for {name}")
                variadic = True
                token = token[3:].strip()
            if token.endswith("?"):
                opt = True
                token = token[:-1].strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token):
                fail(f"bad parameter name {token!r} for {name}")
            params.append({"name": token, "optional": opt, "variadic": False})
        if variadic:
            params[-1]["variadic"] = True
        indices = [int(x) for x in re.findall(r"arg\(argc, argv, (\d+)\)", body)]
        max_index = max(indices) if indices else -1
        if not variadic and max_index + 1 != len(params):
            fail(
                f"nsh:rt {name}: doc has {len(params)} params, implementation reads {max_index + 1}"
            )
        if variadic and max_index >= len(params):
            fail(f"nsh:rt {name}: variadic doc shape disagrees with implementation")
        if variadic and any(p["optional"] for p in params):
            fail(f"nsh:rt {name}: variadic parameter marked optional")
        if not variadic and entry["arity"] > len(params):
            fail(f"nsh:rt {name}: arity {entry['arity']} exceeds {len(params)} params")
        if not variadic and len(params) > entry["arity"]:
            for p in params[entry["arity"] :]:
                p["optional"] = True
        if not variadic and name != "setup":
            counts = call_arities(ref, name)
            if counts:
                min_args = min(counts)
                if min_args > len(params):
                    fail(f"nsh:rt {name}: call with {min_args} args exceeds {len(params)} params")
                for p in params[min_args:]:
                    p["optional"] = True
        expected_types, returns = RT_TYPES[name]
        if set(expected_types) != {p["name"] for p in params}:
            fail(
                f"nsh:rt {name}: signature types {sorted(expected_types)} "
                f"do not match extracted params {[p['name'] for p in params]}"
            )
        rendered = []
        for p in params:
            prefix = "..." if p["variadic"] else ""
            mark = "?" if p["optional"] else ""
            rendered.append(f"{prefix}{p['name']}{mark}: {expected_types[p['name']]}")
        signature = f"{name}({', '.join(rendered)}): {returns}"
        records.append(
            {
                "name": name,
                "kind": "function",
                "arity": entry["arity"],
                "platforms": {name: True for name in PLATFORM_ORDER},
                "signature": signature,
            }
        )
    return records


# --- Validation and output -------------------------------------------------------------


def platforms_label(platforms: dict[str, bool]) -> str:
    enabled = [name for name in PLATFORM_ORDER if platforms[name]]
    if all(platforms.values()):
        return "all"
    if not enabled:
        return "none"
    return ",".join(enabled)


def manifest_quote(value: str) -> str:
    out = []
    for c in value:
        if c == "\\":
            out.append("\\\\")
        elif c == '"':
            out.append('\\"')
        elif c == "\n":
            out.append("\\n")
        elif c == "\r":
            out.append("\\r")
        elif c == "\t":
            out.append("\\t")
        else:
            out.append(c)
    return "".join(out)


def reference_manifest(primitives, rt_exports) -> str:
    lines = ["bsh.api/1", f"reference {REVISION}"]
    for p in sorted(primitives, key=lambda p: (p["module"], p["export"])):
        lines.append(
            "primitive "
            f"{p['module']} {p['export']} tag={p['tag']} kind={p['kind']} "
            f"export={p['export_kind']} arity={p['arity']} "
            f"platforms={platforms_label(p['platforms'])} "
            f'signature="{manifest_quote(p["signature"])}"'
        )
    for r in sorted(rt_exports, key=lambda r: r["name"]):
        lines.append(
            "rt "
            f"{r['name']} kind={r['kind']} arity={r['arity']} "
            f"platforms={platforms_label(r['platforms'])} "
            f'signature="{manifest_quote(r["signature"])}"'
        )
    return "\n".join(lines) + "\n"


def validate_extracted(primitives, rt_exports):
    seen = set()
    tags = set()
    for p in primitives:
        key = (p["module"], p["export"])
        if key in seen:
            fail(f"duplicate primitive {key}")
        seen.add(key)
        if p["tag"] in tags:
            fail(f"duplicate primitive tag {p['tag']!r}")
        tags.add(p["tag"])
        if not p["signature"]:
            fail(f"empty primitive signature for {key}")
        if not any(p["platforms"].values()):
            fail(f"primitive {key} has no platforms")
        if p["arity"] == 0:
            fail(f"primitive {key} has zero arity")
    names = set()
    for r in rt_exports:
        if r["name"] in names:
            fail(f"duplicate nsh:rt export {r['name']!r}")
        names.add(r["name"])
        if not r["signature"]:
            fail(f"empty nsh:rt signature for {r['name']}")
        if not any(r["platforms"].values()):
            fail(f"nsh:rt export {r['name']} has no platforms")


def blood_quote(value: str) -> str:
    out = []
    for c in value:
        if c == "$":
            out.append("$$")
        elif c == "\\":
            out.append("\\\\")
        elif c == '"':
            out.append('\\"')
        elif c == "\n":
            out.append("\\n")
        elif c == "\r":
            out.append("\\r")
        elif c == "\t":
            out.append("\\t")
        elif c == "\0":
            out.append("\\0")
        else:
            out.append(c)
    return '"' + "".join(out) + '"'


def blood_platforms(platforms: dict[str, bool]) -> str:
    fields = ", ".join(f"{name}: {'true' if platforms[name] else 'false'}" for name in PLATFORM_ORDER)
    return f"Platforms {{ {fields} }}"


def render_registry_blood(primitives, rt_exports) -> str:
    out = [
        f"// Generated by tools/extract_reference.py from B0und/bsh at {REVISION}.",
        "// Do not edit by hand; run the extractor to refresh.",
        "",
        "namespace bsh.api",
        "",
        "/// The Rust reference revision this registry was extracted from.",
        f"pub const REFERENCE_REVISION: str = {blood_quote(REVISION)}",
        "",
        "/// The primitive element exports, compiler tag mappings and declarations.",
        f"pub const PRIMITIVES: [Primitive; {len(primitives)}] = [",
    ]
    for p in sorted(primitives, key=lambda p: (p["module"], p["export"])):
        out.extend(
            [
                "    Primitive {",
                f"        module: {blood_quote(p['module'])},",
                f"        export: {blood_quote(p['export'])},",
                f"        tag: {blood_quote(p['tag'])},",
                f"        kind: .{p['kind'].capitalize()},",
                f"        export_kind: .{p['export_kind'].capitalize()},",
                f"        arity: {p['arity']},",
                f"        platforms: {blood_platforms(p['platforms'])},",
                f"        signature: {blood_quote(p['signature'])},",
                "    },",
            ]
        )
    out.extend(["]", "", "/// The `nsh:rt` exports with their kinds, arities and call signatures.", f"pub const RT_EXPORTS: [RtExport; {len(rt_exports)}] = ["])
    for r in sorted(rt_exports, key=lambda r: r["name"]):
        out.extend(
            [
                "    RtExport {",
                f"        name: {blood_quote(r['name'])},",
                f"        kind: .{r['kind'].capitalize()},",
                f"        arity: {r['arity']},",
                f"        platforms: {blood_platforms(r['platforms'])},",
                f"        signature: {blood_quote(r['signature'])},",
                "    },",
            ]
        )
    out.extend(["]", ""])
    return "\n".join(out)


def render_reference_tests_blood(primitives, rt_exports, manifest: str) -> str:
    return "\n".join(
        [
            f"// Generated by tools/extract_reference.py from B0und/bsh at {REVISION}.",
            "// Do not edit by hand; run the extractor to refresh.",
            "",
            "namespace bsh.api",
            "",
            "priv const REFERENCE_MANIFEST: str = " + blood_quote(manifest),
            "",
            f'test "registry_matches_reference_{SHORT_REVISION}" {{',
            f"    assert PRIMITIVES.len() == {len(primitives)}",
            f"    assert RT_EXPORTS.len() == {len(rt_exports)}",
            "    assert manifest() == REFERENCE_MANIFEST",
            "}",
            "",
        ]
    )


def default_repo() -> pathlib.Path:
    """The git repository containing this tool."""
    here = pathlib.Path(__file__).resolve()
    for directory in here.parents:
        if (directory / ".git").exists():
            return directory
    fail(f"cannot find a git repository above {here}; pass --repo")


def main() -> int:
    global REPO
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        default=None,
        help="path to the B0und/bsh reference git repository (default: this repository)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write", action="store_true", help="write the generated Blood files")
    mode.add_argument("--check", action="store_true", help="fail if generated files differ")
    mode.add_argument("--manifest", action="store_true", help="print the reference manifest")
    args = parser.parse_args()
    REPO = pathlib.Path(args.repo).resolve() if args.repo else default_repo()
    ref = Reference(REPO)
    tags = extract_tags(ref)
    os_names = extract_os_names(ref)
    if os_names != PLATFORM_ORDER:
        fail(f"Os names changed: {os_names!r}")
    native_modules = extract_native_modules(ref)
    primitives = extract_primitive_records(
        extract_primitives(), ref, tags, os_names, native_modules
    )
    rt_exports = extract_rt_records(ref)
    validate_extracted(primitives, rt_exports)
    manifest = reference_manifest(primitives, rt_exports)
    root = pathlib.Path(__file__).resolve().parent.parent
    registry_path = root / "registry.blood"
    ref_tests_path = root / "reference_tests.blood"
    generated = {
        registry_path: render_registry_blood(primitives, rt_exports),
        ref_tests_path: render_reference_tests_blood(primitives, rt_exports, manifest),
    }
    if args.manifest:
        sys.stdout.write(manifest)
        return 0
    if args.write:
        for path, content in generated.items():
            path.write_text(content)
        sys.stderr.write(
            f"wrote {len(primitives)} primitives and {len(rt_exports)} nsh:rt exports\n"
        )
        return 0
    if args.check:
        failed = False
        for path, content in generated.items():
            if not path.exists() or path.read_text() != content:
                sys.stderr.write(f"stale generated file: {path}\n")
                failed = True
        if failed:
            return 1
        sys.stderr.write(
            f"reference {REVISION}: {len(primitives)} primitives, "
            f"{len(rt_exports)} nsh:rt exports\n"
        )
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
