#!/usr/bin/env python3
"""Public unit-safety check for the Blood geometry migration.

The Rust suite keeps nsh-core's public API typed with geometry/unit_types.rs:
every bare `f32`/`f64` in a public signature must be either a unitless quantity
listed with a reason in `unitless.txt` or an entry in the shrinking
`untyped.txt`. Blood has no syn parser, so this checks the same surface for the
modules migrated so far (geometry, input and measure) from their declarations:
public function parameters and return types, public struct fields, public enum
variant fields, and public consts/statics. The units module is skipped because
its constructors take the bare value by design, as nsh-core skips `geometry`.

Usage: python3 blood/unit_check.py [ROOT]
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

BLOOD_DIR = Path(__file__).resolve().parent
CORE_DIR = BLOOD_DIR / "core"
# Migrated modules. Add a module here when its public API is typed.
SCANNED = ("geometry.blood", "input.blood", "measure.blood")
ALLOWLIST = "unitless.txt"
FLOAT = re.compile(r"\b(?:f32|f64)\b")
IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _strip_comment(line: str) -> str:
    in_string = False
    escaped = False
    out = []
    i = 0
    while i < len(line):
        c = line[i]
        if in_string:
            out.append(c)
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_string = False
        elif c == '"':
            in_string = True
            out.append(c)
        elif c == "/" and i + 1 < len(line) and line[i + 1] == "/":
            break
        else:
            out.append(c)
        i += 1
    return "".join(out)


def _split_top(text: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    for i, c in enumerate(text):
        if c in "<([{":
            depth += 1
        elif c in ">)]}":
            depth -= 1
        elif c == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _matching(text: str, start: int, opening: str, closing: str) -> int:
    depth = 0
    in_string = False
    escaped = False
    i = start
    while i < len(text):
        c = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_string = False
        else:
            if c == '"':
                in_string = True
            elif c == opening:
                depth += 1
            elif c == closing:
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    return -1


def _read_parens(text: str, open_at: int) -> tuple[str, int]:
    close_at = _matching(text, open_at, "(", ")")
    return text[open_at + 1 : close_at], close_at


def _read_braces(text: str, open_at: int) -> tuple[str, int]:
    close_at = _matching(text, open_at, "{", "}")
    return text[open_at + 1 : close_at], close_at


def _params(params: str) -> list[tuple[str, str]]:
    out = []
    for param in _split_top(params):
        match = re.match(r"(?:mut\s+|move\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$", param, re.S)
        if match:
            out.append((match.group(1), match.group(2).strip()))
        else:
            out.append(("?", param))
    return out


def _scan_function(module: str, signature: str) -> list[str]:
    match = re.search(r"\bpub\s+fn\s+([A-Za-z_][A-Za-z0-9_.]*)\s*\(", signature)
    if not match:
        return []
    name = match.group(1)
    open_at = signature.find("(", match.start(1) + len(name))
    params, close_at = _read_parens(signature, open_at)
    ret = signature[close_at + 1 :]
    # Keep only the return type, up to a needs/fails clause.
    ret = re.split(r"\b(?:needs|fails)\b", ret, maxsplit=1)[0]
    found = []
    for param, ty in _params(params):
        if FLOAT.search(ty):
            found.append(f"{module}::{name}({param})")
    if FLOAT.search(ret):
        found.append(f"{module}::{name} ->")
    return found


def _scan_struct(module: str, name: str, body: str) -> list[str]:
    found = []
    for line in body.splitlines():
        field = re.match(r"\s*pub\s+([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$", line)
        if not field:
            continue
        ty = field.group(2).split("=", 1)[0]
        if FLOAT.search(ty):
            found.append(f"{module}::{name}.{field.group(1)}")
    return found


def _enum_variants(body: str) -> list[str]:
    variants: list[str] = []
    start = 0
    depth = 0
    i = 0
    while i < len(body):
        c = body[i]
        if c in "<([{":
            depth += 1
        elif c in ">)]}":
            depth -= 1
        elif c == "," and depth == 0:
            variants.append(body[start:i].strip())
            start = i + 1
        i += 1
    tail = body[start:].strip()
    if tail:
        variants.append(tail)
    return [v for v in variants if v]


def _scan_enum(module: str, name: str, body: str) -> list[str]:
    found = []
    for variant in _enum_variants(body):
        variant = re.sub(r"@[A-Za-z_][A-Za-z0-9_.]*(?:\([^)]*\))?", "", variant).strip()
        match = re.match(
            r"([A-Za-z_][A-Za-z0-9_]*)\s*(?:\((.*)\)|\{(.*)\})?$", variant, re.S
        )
        if not match:
            continue
        variant_name, tuple_fields, named_fields = match.groups()
        if tuple_fields is not None:
            for index, ty in enumerate(_split_top(tuple_fields)):
                if FLOAT.search(ty):
                    found.append(f"{module}::{name}::{variant_name}.{index}")
        if named_fields is not None:
            for entry in _split_top(named_fields):
                field = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*)$", entry, re.S)
                if field and FLOAT.search(field.group(2)):
                    found.append(f"{module}::{name}::{variant_name}.{field.group(1)}")
    return found


def scan_source(module: str, source: str) -> set[str]:
    """The bare float entries in `source`'s public API."""
    # Drop comments first, then scan top-level declarations. Every declaration
    # in the checked files starts at column 0; fields and locals are indented.
    cleaned = "\n".join(_strip_comment(line) for line in source.splitlines())
    lines = cleaned.splitlines()
    found: set[str] = set()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("pub fn "):
            buf = line
            j = i
            pos = 0
            body_at = -1
            while True:
                while pos < len(buf):
                    c = buf[pos]
                    if c == "{":
                        before = buf[max(0, pos - 12) : pos]
                        if re.search(r"\b(?:needs|fails)\s*$", before):
                            _, close_at = _read_braces(buf, pos)
                            if close_at < 0:
                                break
                            pos = close_at + 1
                            continue
                        body_at = pos
                        break
                    if c == "(":
                        close_at = _matching(buf, pos, "(", ")")
                        if close_at < 0:
                            break
                        pos = close_at + 1
                        continue
                    pos += 1
                if body_at >= 0 or j + 1 >= len(lines):
                    break
                j += 1
                buf += "\n" + lines[j]
            signature = buf[:body_at] if body_at >= 0 else buf
            found.update(_scan_function(module, signature))
            i = j + 1
            continue
        if line.startswith("pub const ") or line.startswith("pub static "):
            match = re.match(
                r"pub\s+(?:const|static)\s+([A-Za-z_][A-Za-z0-9_]*)\s*:\s*([^=]+)",
                line,
            )
            if match and FLOAT.search(match.group(2)):
                found.add(f"{module}::{match.group(1)}")
            i += 1
            continue
        if line.startswith("pub struct "):
            match = re.match(r"pub\s+struct\s+([A-Za-z_][A-Za-z0-9_]*)", line)
            if match:
                buf = line
                j = i
                open_at = buf.find("{")
                while open_at < 0 and j + 1 < len(lines):
                    j += 1
                    buf += "\n" + lines[j]
                    open_at = buf.find("{")
                if open_at >= 0:
                    body, close_at = _read_braces(buf, open_at)
                    while close_at < 0 and j + 1 < len(lines):
                        j += 1
                        buf += "\n" + lines[j]
                        body, close_at = _read_braces(buf, open_at)
                    if close_at >= 0:
                        found.update(_scan_struct(module, match.group(1), body))
                        i = j + 1
                        continue
            i += 1
            continue
        if line.startswith("pub enum "):
            match = re.match(r"pub\s+enum\s+([A-Za-z_][A-Za-z0-9_]*)", line)
            if match:
                buf = line
                j = i
                open_at = buf.find("{")
                while open_at < 0 and j + 1 < len(lines):
                    j += 1
                    buf += "\n" + lines[j]
                    open_at = buf.find("{")
                if open_at >= 0:
                    body, close_at = _read_braces(buf, open_at)
                    while close_at < 0 and j + 1 < len(lines):
                        j += 1
                        buf += "\n" + lines[j]
                        body, close_at = _read_braces(buf, open_at)
                    if close_at >= 0:
                        found.update(_scan_enum(module, match.group(1), body))
                        i = j + 1
                        continue
            i += 1
            continue
        i += 1
    return found


def parse_allowlist(path: Path) -> dict[str, str]:
    entries: dict[str, str] = {}
    if not path.is_file():
        raise FileNotFoundError(path)
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        content = raw.split("#", 1)[0].strip()
        if not content:
            continue
        reason = raw.split("#", 1)[1].strip() if "#" in raw else ""
        if not reason:
            raise ValueError(f"{path}:{number}: allowlist entry needs a reason after #")
        if content in entries:
            raise ValueError(f"{path}:{number}: duplicate allowlist entry {content}")
        entries[content] = reason
    return entries


def check(core_dir: Path = CORE_DIR) -> list[str]:
    allowlist_path = core_dir / ALLOWLIST
    try:
        allowed = parse_allowlist(allowlist_path)
    except (OSError, ValueError) as error:
        return [str(error)]
    found: set[str] = set()
    errors: list[str] = []
    for filename in SCANNED:
        path = core_dir / filename
        if not path.is_file():
            errors.append(f"missing scanned source {path}")
            continue
        module = Path(filename).stem
        found.update(scan_source(module, path.read_text(encoding="utf-8")))
    for item in sorted(found):
        if item not in allowed:
            errors.append(
                f"{item}: bare float in public API; use bsh.geometry units or list a unitless reason in {ALLOWLIST}"
            )
    for item in sorted(allowed):
        if item not in found:
            errors.append(f"{item}: stale entry in {ALLOWLIST}; remove it or restore the public item")
    return errors


def main(argv: list[str]) -> int:
    if len(argv) > 1:
        core_dir = Path(argv[1]) / "core" if (Path(argv[1]) / "core").is_dir() else Path(argv[1])
    else:
        core_dir = CORE_DIR
    errors = check(core_dir)
    if errors:
        for error in errors:
            print(f"unit check: {error}", file=sys.stderr)
        return 1
    print(f"ok: public units typed in {', '.join(SCANNED)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
