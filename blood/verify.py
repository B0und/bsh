#!/usr/bin/env python3
"""Verification driver for the Blood rewrite (Python 3 standard library only).

Subcommands:
  full      blood check, lint, test for the whole workspace, then build
            bsh.cli.main when the workspace defines it.
  targeted  Copy named workspace packages, their workspace dependencies and
            the counter fixture to an isolated temp repo and run blood check,
            lint and test there. --base stages tracked files from a Git ref,
            --overlay adds selected working-tree files, and --verb/--blood-arg
            run a focused command.
  cli       Run bsh against examples/counter/App.tsx and a reference bundle
            at every prefix of +1,+1,-1, checking value, history order and
            stable buttons from the CLI tree dump.

Blood is found on PATH. BSH_ESBUILD defaults to the absolute path
blood/compiler/.nsh/esbuild and may be overridden by the environment.
"""

import argparse
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

BLOOD_DIR = Path(__file__).resolve().parent
REPO_ROOT = BLOOD_DIR.parent
COUNTER_APP = REPO_ROOT / "examples" / "counter" / "App.tsx"
MINUS_ONE = "\u22121"
COUNTER_PRESSES = ["+1", "+1", MINUS_ONE]
COUNTER_STATES = [(0, []), (1, [1]), (2, [2, 1]), (1, [1, 2, 1])]


class VerifyError(Exception):
    pass


def find_blood():
    exe = shutil.which("blood")
    if not exe:
        raise VerifyError("blood was not found on PATH; put Blood 0.0.25 on PATH")
    return exe


def make_env():
    env = os.environ.copy()
    raw = env.get("BSH_ESBUILD")
    path = Path(raw) if raw else BLOOD_DIR / "compiler" / ".nsh" / "esbuild"
    if not path.is_absolute():
        path = (REPO_ROOT / path).resolve()
    env["BSH_ESBUILD"] = str(path)
    return env


def run_command(cmd, cwd, env, timeout):
    argv = [str(arg) for arg in cmd]
    print("$ " + shlex.join(argv), flush=True)
    try:
        return subprocess.run(
            argv, cwd=str(cwd), env=env, text=True, encoding="utf-8",
            errors="replace", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        if out:
            print(out, end="" if out.endswith("\n") else "\n")
        if err:
            print(err, file=sys.stderr, end="" if err.endswith("\n") else "\n")
        raise VerifyError(f"timed out after {timeout:g}s: {shlex.join(argv)}") from exc
    except OSError as exc:
        raise VerifyError(f"cannot run {argv[0]}: {exc}") from exc


def show_output(proc):
    for stream, file in ((proc.stdout, sys.stdout), (proc.stderr, sys.stderr)):
        if stream:
            print(stream, file=file, end="" if stream.endswith("\n") else "\n")


def run_blood_steps(blood, cwd, env, timeout, verbs=None, extra_args=None):
    selected = tuple(verbs) if verbs else ("check", "lint", "test")
    extra = [str(arg) for arg in (extra_args or [])]
    for verb in selected:
        if verb not in ("check", "lint", "test"):
            raise VerifyError(f"unknown Blood verb {verb!r}")
    ok = True
    for verb in selected:
        proc = run_command([blood, verb, *extra], cwd, env, timeout)
        if proc.returncode:
            show_output(proc)
            print(f"FAIL blood {verb}: exit {proc.returncode}", file=sys.stderr)
            ok = False
        else:
            print(f"ok: blood {verb}")
    return ok


def read_members(blood_dir=None):
    blood_dir = BLOOD_DIR if blood_dir is None else blood_dir
    manifest = blood_dir / "workspace.blood"
    if not manifest.is_file():
        raise VerifyError(f"workspace manifest not found: {manifest}")
    match = re.search(r"\bmembers\s*:\s*\[(.*?)\]", manifest.read_text(encoding="utf-8"), re.S)
    if not match:
        raise VerifyError(f"no members list in {manifest}")
    members = []
    for pattern in re.findall(r'"([^"]+)"', match.group(1)):
        if any(ch in pattern for ch in "*?["):
            found = sorted(
                p.relative_to(blood_dir).as_posix()
                for p in blood_dir.glob(pattern)
                if p.is_dir() and (p / "package.blood").is_file()
            )
            if not found:
                raise VerifyError(f"workspace member pattern {pattern!r} matches no package")
        else:
            rel = Path(pattern).as_posix()
            if not (blood_dir / rel / "package.blood").is_file():
                raise VerifyError(f"workspace member {pattern!r} has no package.blood")
            found = [rel]
        for rel in found:
            if rel not in members:
                members.append(rel)
    if not members:
        raise VerifyError(f"workspace has no members: {manifest}")
    return members


def _balanced(text, start):
    depth, i = 1, start
    while i < len(text) and depth:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
        i += 1
    if depth:
        raise VerifyError("unclosed brace in package manifest")
    return text[start : i - 1], i


def _deps_array(text, field):
    match = re.search(r"\b" + re.escape(field) + r"\s*:\s*\[", text)
    if not match:
        return None
    depth, i = 1, match.end()
    while i < len(text) and depth:
        if text[i] == "[":
            depth += 1
        elif text[i] == "]":
            depth -= 1
        i += 1
    if depth:
        raise VerifyError(f"unclosed {field} list in package manifest")
    return text[match.end() : i - 1]


def parse_package(blood_dir, rel):
    manifest = blood_dir / rel / "package.blood"
    if not manifest.is_file():
        raise VerifyError(f"package manifest not found: {manifest}")
    text = manifest.read_text(encoding="utf-8")
    name = re.search(r'\bname\s*:\s*"([^"]+)"', text)
    if not name:
        raise VerifyError(f"package manifest has no name: {manifest}")
    deps = []
    for field in ("deps", "test_deps"):
        body = _deps_array(text, field)
        if body is None:
            continue
        pos = 0
        while True:
            match = re.search(r"\bDep\s*\{", body[pos:])
            if not match:
                break
            block, pos = _balanced(body, pos + match.end())
            dep_name = re.search(r'\bname\s*:\s*"([^"]+)"', block)
            dep_path = re.search(r'\.Path\s*\{\s*path\s*:\s*"([^"]+)"', block)
            deps.append((dep_name.group(1) if dep_name else None,
                         dep_path.group(1) if dep_path else None))
    return {"name": name.group(1), "deps": deps}


def cli_main_present(blood_dir, members):
    for rel in members:
        manifest = blood_dir / rel / "package.blood"
        text = manifest.read_text(encoding="utf-8")
        if re.search(r'\bentry\s*:\s*"bsh\.cli\.main"', text):
            return True
        name = re.search(r'\bname\s*:\s*"([^"]+)"', text)
        if not name or name.group(1) != "bsh.cli":
            continue
        for source in (blood_dir / rel).rglob("*.blood"):
            if ".nsh" not in source.parts and re.search(
                r"\bpub\s+fn\s+main\s*\(", source.read_text(encoding="utf-8")
            ):
                return True
    return False


def cmd_full(args):
    blood, env = find_blood(), make_env()
    import unit_check

    unit_errors = unit_check.check()
    if unit_errors:
        for error in unit_errors:
            print(f"FAIL unit check: {error}", file=sys.stderr)
        ok = False
    else:
        print(f"ok: public units typed in {', '.join(unit_check.SCANNED)}")
        ok = True
    ok = run_blood_steps(blood, BLOOD_DIR, env, args.timeout) and ok
    try:
        present = cli_main_present(BLOOD_DIR, read_members())
    except VerifyError as exc:
        print(f"FAIL inspect workspace for bsh.cli.main: {exc}", file=sys.stderr)
        return 1
    if not present:
        print("skip: build bsh.cli.main (not present in workspace)")
        return 0 if ok else 1
    output = BLOOD_DIR / "bsh"
    proc = run_command([blood, "build", "bsh.cli.main", "-o", output], BLOOD_DIR, env, args.timeout)
    if proc.returncode:
        show_output(proc)
        print(f"FAIL build bsh.cli.main: exit {proc.returncode}", file=sys.stderr)
        ok = False
    elif not output.is_file():
        print(f"FAIL build bsh.cli.main: exit 0 but {output} was not created", file=sys.stderr)
        ok = False
    else:
        print(f"ok: build bsh.cli.main -> {output}")
    return 0 if ok else 1


def resolve_target(blood_dir, members, manifests, token):
    norm = Path(token).as_posix()
    if norm.startswith("./"):
        norm = norm[2:]
    if norm.startswith("blood/"):
        norm = norm[6:]
    if norm in manifests:
        return norm
    for rel, manifest in manifests.items():
        if manifest["name"] == token or Path(rel).name == norm:
            return rel
    candidate = Path(token)
    if candidate.is_absolute():
        try:
            rel = candidate.resolve().relative_to(blood_dir.resolve()).as_posix()
        except ValueError:
            rel = None
        if rel in manifests:
            return rel
    available = ", ".join(f"{rel} ({manifests[rel]['name']})" for rel in members)
    raise VerifyError(f"unknown package {token!r}; workspace packages: {available}")


def resolve_dep(blood_dir, rel, dep_name, dep_path, manifests):
    if dep_path:
        target = (blood_dir / rel / dep_path).resolve()
        try:
            dep_rel = target.relative_to(blood_dir.resolve()).as_posix()
        except ValueError as exc:
            raise VerifyError(f"dependency path {dep_path!r} in {rel} escapes {blood_dir}") from exc
        if dep_rel not in manifests:
            raise VerifyError(f"dependency path {dep_path!r} in {rel} is not a workspace package")
        return dep_rel
    if dep_name in manifests:
        return dep_name
    for dep_rel, manifest in manifests.items():
        if manifest["name"] == dep_name or Path(dep_rel).name == dep_name:
            return dep_rel
    return None


def parse_lock_entries(lock_path):
    if not lock_path.is_file():
        return {}
    text = lock_path.read_text(encoding="utf-8")
    entries, pos = {}, 0
    while True:
        match = re.search(r"\bLockedDep\s*\{", text[pos:])
        if not match:
            break
        block_start = pos + match.start()
        body, block_end = _balanced(text, pos + match.end())
        line_start = text.rfind("\n", 0, block_start) + 1
        raw = text[line_start:block_end]
        name = re.search(r'\bname\s*:\s*"([^"]+)"', body)
        if not name:
            raise VerifyError(f"locked dependency has no name in {lock_path}")
        deps_body = _deps_array(body, "deps")
        deps = re.findall(r'"([^"]+)"', deps_body) if deps_body else []
        if name.group(1) in entries:
            raise VerifyError(f"duplicate locked dependency {name.group(1)!r} in {lock_path}")
        entries[name.group(1)] = {"raw": raw, "deps": deps}
        pos = block_end
    return entries


def subset_lock(lock_path, external_deps):
    if not external_deps or not lock_path.is_file():
        return None, []
    entries = parse_lock_entries(lock_path)
    needed, queue = set(), sorted(external_deps)
    while queue:
        name = queue.pop(0)
        if name in needed:
            continue
        entry = entries.get(name)
        if entry is None:
            continue
        needed.add(name)
        queue.extend(entry["deps"])
    if not needed:
        return None, []
    names = [name for name in entries if name in needed]
    blocks = [entries[name]["raw"] for name in names]
    return "Lock {\n  deps: [\n" + "\n".join(blocks) + "\n  ]\n}\n", names


def resolve_overlay(blood_dir, repo_root, token):
    raw = Path(token)
    if raw.is_absolute():
        path = raw
    else:
        candidate = blood_dir / raw
        if candidate.exists():
            path = candidate
        else:
            path = repo_root / raw
    if not path.is_file():
        raise VerifyError(f"overlay file not found: {token}")
    resolved = path.resolve()
    try:
        rel = resolved.relative_to(blood_dir.resolve())
    except ValueError as exc:
        raise VerifyError(f"overlay must be inside {blood_dir}: {token}") from exc
    return rel, resolved


def stage_git_ref(repo_root, ref, selected_dirs, dest):
    git = shutil.which("git")
    if not git:
        raise VerifyError("--base needs git on PATH")
    paths = [f"blood/{rel}" for rel in selected_dirs]
    proc = subprocess.run(
        [git, "-C", str(repo_root), "archive", "--format=tar", ref, "--", *paths],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if proc.returncode:
        error = proc.stderr.decode("utf-8", "replace").strip()
        raise VerifyError(f"git archive {ref} failed: {error or proc.returncode}")
    try:
        archive = tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:")
    except tarfile.TarError as exc:
        raise VerifyError(f"git archive {ref} produced invalid tar data: {exc}") from exc
    with archive:
        for member in archive.getmembers():
            if member.isdir():
                continue
            if not member.isfile():
                raise VerifyError(f"unsupported archive member: {member.name}")
            parts = Path(member.name).parts
            if len(parts) < 3 or parts[0] != "blood" or any(p in ("", "..") for p in parts):
                raise VerifyError(f"unexpected archive member: {member.name}")
            rel = Path(*parts[1:])
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                raise VerifyError(f"cannot read archive member: {member.name}")
            target.write_bytes(source.read())
            target.chmod(member.mode & 0o777 or 0o644)
    for rel in selected_dirs:
        if not (dest / rel / "package.blood").is_file():
            raise VerifyError(
                f"package {rel!r} is not present in {ref}; omit --base or include the package in the ref"
            )


def copy_prepared_caches(blood_dir, selected_dirs, dest):
    for rel in selected_dirs:
        source = blood_dir / rel / ".nsh"
        if not source.is_dir():
            continue
        target = dest / rel / ".nsh"
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(source, target, symlinks=True)


def stage_repo_fixtures(root, repo_root):
    ignore = shutil.ignore_patterns(".git", ".nsh", ".blood", "__pycache__", "*.pyc")
    staged = []
    for rel in ("examples/counter", "tests/compat"):
        source = repo_root / rel
        if not source.is_dir():
            continue
        shutil.copytree(source, root / rel, ignore=ignore)
        staged.append(rel)
        print(f"targeted fixture: {rel}")
    return staged


def cmd_targeted(args):
    blood, env = find_blood(), make_env()
    members = read_members()
    manifests = {rel: parse_package(BLOOD_DIR, rel) for rel in members}
    initial = []
    for token in args.packages:
        rel = resolve_target(BLOOD_DIR, members, manifests, token)
        if rel not in initial:
            initial.append(rel)
    selected, external_deps, queue = set(), set(), list(initial)
    while queue:
        rel = queue.pop(0)
        if rel in selected:
            continue
        selected.add(rel)
        for dep_name, dep_path in manifests[rel]["deps"]:
            dep_rel = resolve_dep(BLOOD_DIR, rel, dep_name, dep_path, manifests)
            if dep_rel is None:
                if dep_name:
                    external_deps.add(dep_name)
            elif dep_rel not in selected:
                queue.append(dep_rel)
    selected_dirs = [rel for rel in members if rel in selected]
    base = getattr(args, "base", None)
    overlays = [
        resolve_overlay(BLOOD_DIR, REPO_ROOT, token)
        for token in (getattr(args, "overlay", None) or [])
    ]
    verbs = getattr(args, "verbs", None) or getattr(args, "verb", None)
    extra_args = getattr(args, "blood_args", None) or []
    with tempfile.TemporaryDirectory(prefix="bsh-verify-") as temp_dir:
        root = Path(temp_dir)
        dest = root / "blood"
        dest.mkdir(parents=True, exist_ok=True)
        if base:
            stage_git_ref(REPO_ROOT, base, selected_dirs, dest)
            copy_prepared_caches(BLOOD_DIR, selected_dirs, dest)
            print(f"targeted base: {base}")
        else:
            for rel in selected_dirs:
                shutil.copytree(
                    BLOOD_DIR / rel, dest / rel,
                    ignore=shutil.ignore_patterns(".git", "__pycache__", "*.pyc"),
                )
        for rel, source in overlays:
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            print(f"targeted overlay: {rel.as_posix()}")
        stage_repo_fixtures(root, REPO_ROOT)
        lock_text, lock_names = subset_lock(BLOOD_DIR / "package.lock", external_deps)
        if lock_text is None:
            print("targeted package.lock: omitted (no locked dependencies selected)")
        else:
            (dest / "package.lock").write_text(lock_text, encoding="utf-8")
            print("targeted package.lock: " + ", ".join(lock_names))
        workspace = (BLOOD_DIR / "workspace.blood").read_text(encoding="utf-8")
        members_literal = "[" + ", ".join(json.dumps(rel) for rel in selected_dirs) + "]"
        rewritten, count = re.subn(
            r"(\bmembers\s*:\s*)\[[^\]]*\]",
            lambda match: match.group(1) + members_literal,
            workspace, count=1, flags=re.S,
        )
        if count != 1:
            raise VerifyError("cannot rewrite members list in workspace.blood")
        (dest / "workspace.blood").write_text(rewritten, encoding="utf-8")
        print("targeted workspace packages: " + ", ".join(selected_dirs))
        ok = run_blood_steps(blood, dest, env, args.timeout, verbs, extra_args)
    return 0 if ok else 1


ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
HEADING_RE = re.compile(r"^\s*──\s+(open|press)\((.*)\):\s*(\d+)\s+items\s*$")
NODE_RE = re.compile(
    r'^(?P<indent> *)(?P<kind>[A-Za-z]+) #(?P<id>\d+) frame=(?P<frame>\S+ \S+) '
    r'label="(?P<label>(?:\\.|[^"\\])*)"'
    r'(?: test_id="(?P<test_id>(?:\\.|[^"\\])*)")?'
    r'(?P<pressable> pressable=true)?'
    r'(?: text="(?P<text>(?:\\.|[^"\\])*)")?$'
)
DUMP_ESCAPES = {'"': '"', "\\": "\\", "n": "\n", "r": "\r", "t": "\t"}


def _unescape_dump(value):
    if "\\" not in value:
        return value
    return re.sub(r'\\(["\\nrt])', lambda match: DUMP_ESCAPES[match.group(1)], value)


def parse_cli_output(output):
    headings, nodes, children, order, stack = [], {}, {}, [], []
    for raw in output.splitlines():
        line = ANSI_RE.sub("", raw).rstrip("\r")
        heading = HEADING_RE.match(line)
        if heading:
            headings.append((heading.group(1), heading.group(2).strip(), int(heading.group(3))))
            continue
        match = NODE_RE.match(line)
        if not match:
            continue
        indent = match.group("indent")
        if len(indent) % 2:
            raise VerifyError(f"unexpected tree dump indentation: {line!r}")
        depth = len(indent) // 2
        node_id = int(match.group("id"))
        if node_id in nodes:
            raise VerifyError(f"duplicate node id #{node_id} in CLI tree dump")
        while stack and stack[-1][0] >= depth:
            stack.pop()
        parent = stack[-1][1] if stack else None
        nodes[node_id] = {
            "id": node_id, "kind": match.group("kind"), "frame": match.group("frame"),
            "label": _unescape_dump(match.group("label")),
            "test_id": _unescape_dump(match.group("test_id") or ""),
            "pressable": bool(match.group("pressable")),
            "text": _unescape_dump(match.group("text") or ""), "parent": parent,
        }
        order.append(node_id)
        children.setdefault(parent, []).append(node_id)
        stack.append((depth, node_id))
    if not nodes:
        raise VerifyError(
            "no CLI tree dump lines found; expected lines like "
            "'View #2 frame=0,0 100x50 label=\"\"'"
        )
    return headings, {"nodes": nodes, "children": children, "order": order}


def _subtree_ids(tree, root):
    result, stack = [], [root]
    while stack:
        node_id = stack.pop()
        result.append(node_id)
        stack.extend(reversed(tree["children"].get(node_id, [])))
    return result


def _button_matches(tree, label):
    nodes = tree["nodes"]
    matches = []
    for node_id in tree["order"]:
        node = nodes[node_id]
        if not node["pressable"]:
            continue
        label_ids = [
            desc for desc in _subtree_ids(tree, node_id)
            if nodes[desc]["kind"] == "Text" and nodes[desc]["text"].strip() == label
        ]
        if label_ids or node["label"].strip() == label or node["test_id"].strip() == label:
            matches.append((node_id, label_ids))
    return matches


def verify_counter_run(output, entry, step_index, presses, open_buttons):
    headings, tree = parse_cli_output(output)
    errors = []
    expected_headings = [("open", "")] + [("press", press) for press in presses]
    if len(headings) != len(expected_headings):
        found = ", ".join(f"{kind}({label})" for kind, label, _ in headings)
        errors.append(f"expected {len(expected_headings)} trace headings, found: {found}")
    else:
        norm = lambda value: value.replace("\u2212", "-").strip()
        kind, label, _ = headings[0]
        if kind != "open":
            errors.append(f"expected open trace heading, found {kind}({label})")
        for index, (expected_kind, expected_label) in enumerate(expected_headings[1:], start=1):
            kind, label, _ = headings[index]
            if kind != expected_kind or norm(label) != norm(expected_label):
                errors.append(
                    f"trace heading {index}: expected {expected_kind}({expected_label}), "
                    f"found {kind}({label})"
                )

    nodes, order = tree["nodes"], tree["order"]
    text_nodes = [node_id for node_id in order if nodes[node_id]["kind"] == "Text"]
    expected_value, expected_history = COUNTER_STATES[step_index]
    recent_values, length_ids = [], set()
    for node_id in text_nodes:
        text = nodes[node_id]["text"].strip()
        match = re.fullmatch(r"Recent values:\s*(\d+)", text)
        if match:
            recent_values.append(int(match.group(1)))
        elif text == "Recent values:":
            numbers = [
                desc for desc in _subtree_ids(tree, node_id)
                if nodes[desc]["kind"] == "Text"
                and re.fullmatch(r"-?\d+", nodes[desc]["text"].strip())
            ]
            if len(numbers) == 1:
                recent_values.append(int(nodes[numbers[0]]["text"].strip()))
                length_ids.update(numbers)
    if recent_values != [len(expected_history)]:
        errors.append(
            f"recent length expected [{len(expected_history)}], got {recent_values}"
        )

    numbers = [
        int(nodes[node_id]["text"].strip())
        for node_id in text_nodes
        if node_id not in length_ids and re.fullmatch(r"-?\d+", nodes[node_id]["text"].strip())
    ]
    if numbers != [expected_value]:
        errors.append(f"current value expected [{expected_value}], got {numbers}")

    rows = [
        nodes[node_id]["text"] for node_id in text_nodes
        if nodes[node_id]["text"].startswith("• ")
    ]
    expected_rows = [f"• {value}" for value in expected_history]
    if rows != expected_rows:
        errors.append(f"history expected {expected_rows}, got {rows}")

    buttons = {}
    for label in ("+1", MINUS_ONE):
        matches = _button_matches(tree, label)
        if len(matches) != 1:
            errors.append(f"expected one pressable {label!r} button, found {len(matches)}")
            continue
        press_id, label_ids = matches[0]
        if len(label_ids) > 1:
            errors.append(f"button {label!r} has {len(label_ids)} matching text nodes")
        buttons[label] = (press_id, tuple(label_ids))
        if open_buttons is not None and label in open_buttons:
            if buttons[label] != open_buttons[label]:
                errors.append(
                    f"{label!r} button remounted: {open_buttons[label]} -> {buttons[label]}"
                )
    return buttons, errors


def resolve_cli(arg):
    if arg:
        path = Path(arg).resolve()
        if not path.is_file():
            raise VerifyError(f"CLI binary not found: {path}")
        if os.name != "nt" and not os.access(path, os.X_OK):
            raise VerifyError(f"CLI binary is not executable: {path}")
        return str(path)
    if os.environ.get("BSH_CLI"):
        return resolve_cli(os.environ["BSH_CLI"])
    for candidate in (BLOOD_DIR / "bsh", Path(shutil.which("bsh") or "")):
        if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
            return str(candidate)
    raise VerifyError(
        "bsh CLI not found: run 'python3 blood/verify.py full' (expects blood/bsh), "
        "or pass --cli PATH / set BSH_CLI; if bsh.cli is absent, the CLI has not landed yet"
    )


def resolve_reference(arg, option, env):
    value = option or arg or env.get("BSH_REFERENCE_BUNDLE")
    if not value:
        raise VerifyError(
            "reference bundle required: pass --reference PATH "
            "(for example /tmp/bsh-original/bundle.js) or set BSH_REFERENCE_BUNDLE"
        )
    path = Path(value).resolve()
    if not path.is_file():
        raise VerifyError(f"reference bundle not found: {path}")
    return path


def cmd_cli(args):
    env = make_env()
    esbuild = Path(env["BSH_ESBUILD"])
    if not esbuild.is_file():
        raise VerifyError(
            f"BSH_ESBUILD not found: {esbuild}; run 'python3 blood/prepare.py' "
            "or set BSH_ESBUILD to the absolute esbuild path"
        )
    if os.name != "nt" and not os.access(esbuild, os.X_OK):
        raise VerifyError(f"BSH_ESBUILD is not executable: {esbuild}")
    cli = resolve_cli(args.cli)
    app = Path(args.app).resolve() if args.app else COUNTER_APP
    if not app.is_file():
        raise VerifyError(f"counter app entry not found: {app}")
    reference = resolve_reference(args.reference_arg, args.reference, env)
    if args.width <= 0 or args.height <= 0:
        raise VerifyError("--width and --height must be positive integers")
    ok = True
    for label, entry in (("app", app), ("reference", reference)):
        entry_ok = True
        open_buttons = None
        for step_index in range(len(COUNTER_STATES)):
            presses = COUNTER_PRESSES[:step_index]
            step_name = "open" if step_index == 0 else "presses " + " ".join(presses)
            cmd = [cli, "test", str(entry), "--trace"]
            for press in presses:
                cmd.extend(["--press", press])
            cmd.extend(["--width", str(args.width), "--height", str(args.height)])
            try:
                proc = run_command(cmd, REPO_ROOT, env, args.timeout)
            except VerifyError as exc:
                print(f"FAIL cli {label} {step_name}: {exc}", file=sys.stderr)
                ok = entry_ok = False
                continue
            if proc.returncode:
                show_output(proc)
                print(f"FAIL cli {label} {step_name}: exit {proc.returncode}", file=sys.stderr)
                ok = entry_ok = False
                continue
            output = proc.stdout + ("\n" + proc.stderr if proc.stderr else "")
            try:
                buttons, errors = verify_counter_run(
                    output, str(entry), step_index, presses, open_buttons
                )
            except VerifyError as exc:
                buttons, errors = None, [str(exc)]
            if errors:
                print(f"FAIL cli {label} {step_name}:", file=sys.stderr)
                for error in errors:
                    print(f"  {error}", file=sys.stderr)
                show_output(proc)
                ok = entry_ok = False
            else:
                if step_index == 0:
                    open_buttons = buttons
                print(f"ok: cli {label} {step_name}")
        if entry_ok:
            print(f"ok: cli {label} {entry} (0 -> 1 -> 2 -> 1; history and buttons stable)")
    return 0 if ok else 1


GUARD_LOCK = Path.home() / ".cache" / "bsh-port" / "build.lock"
GUARD_TMPDIR = Path.home() / ".cache" / "bsh-port" / "tmp"
GUARD_MIN_AVAILABLE_KB = 6291456
GUARD_CGROUP_PROPS = ("MemoryHigh=2304M", "MemoryMax=3G", "MemorySwapMax=0")


def mem_available_kb():
    try:
        text = Path("/proc/meminfo").read_text(encoding="utf-8")
    except OSError as exc:
        raise VerifyError(f"cannot read /proc/meminfo: {exc}") from exc
    match = re.search(r"^MemAvailable:\s*(\d+)\s*kB\s*$", text, re.M)
    if not match:
        raise VerifyError("no MemAvailable line in /proc/meminfo")
    return int(match.group(1))


def cmd_run(args):
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise VerifyError("run needs a command after --")
    if not sys.platform.startswith("linux"):
        raise VerifyError("verify.py run requires Linux (flock, /proc/meminfo, systemd-run)")
    systemd_run = shutil.which("systemd-run")
    if not systemd_run:
        raise VerifyError("verify.py run requires systemd-run on PATH")
    import fcntl
    try:
        GUARD_LOCK.parent.mkdir(parents=True, exist_ok=True)
        GUARD_TMPDIR.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(GUARD_LOCK, os.O_CREAT | os.O_RDWR, 0o644)
    except OSError as exc:
        raise VerifyError(f"cannot prepare guarded runner: {exc}") from exc
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        except OSError as exc:
            raise VerifyError(f"cannot lock {GUARD_LOCK}: {exc}") from exc
        available = mem_available_kb()
        if available < GUARD_MIN_AVAILABLE_KB:
            print(
                f"verify: MemAvailable {available} kB is below {GUARD_MIN_AVAILABLE_KB} kB; retry later",
                file=sys.stderr,
            )
            return 75
        env = os.environ.copy()
        env["TMPDIR"] = str(GUARD_TMPDIR)
        argv = [systemd_run, "--user", "--scope", "--quiet"]
        for prop in GUARD_CGROUP_PROPS:
            argv.extend(["-p", prop])
        argv.append("--")
        argv.extend(command)
        print("$ " + shlex.join(command), flush=True)
        try:
            proc = subprocess.run(argv, env=env)
        except OSError as exc:
            raise VerifyError(f"cannot run guarded command: {exc}") from exc
        return proc.returncode if proc.returncode >= 0 else 128 - proc.returncode
    finally:
        os.close(lock_fd)


def timeout_value(value):
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("timeout must be positive")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Verify the Blood workspace, targeted packages and the bsh CLI.",
        epilog=(
            "Examples:\n"
            "  python3 blood/verify.py full\n"
            "  python3 blood/verify.py targeted core compiler\n"
            "  python3 blood/verify.py targeted cli\n"
            "  python3 blood/verify.py targeted js --base HEAD --overlay js/reactive.blood \\\n"
            "      --verb test --blood-arg js/reactive_tests.blood --blood-arg=-k --blood-arg 'memo'\n"
            "  python3 blood/verify.py cli --reference /tmp/bsh-original/bundle.js\n"
            "  python3 blood/verify.py run -- blood check core/color.blood"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    full = sub.add_parser("full", help="check, lint, test full workspace and build CLI if present")
    full.add_argument("--timeout", type=timeout_value, default=600.0)
    full.set_defaults(func=cmd_full)

    targeted = sub.add_parser("targeted", help="verify selected packages in an isolated temp dir")
    targeted.add_argument("packages", nargs="+", help="workspace package dirs, names or paths")
    targeted.add_argument(
        "--base", metavar="REF",
        help="stage tracked package files from git REF instead of the working tree",
    )
    targeted.add_argument(
        "--overlay", action="append", default=[], metavar="PATH",
        help="copy a working-tree file under blood/ over the staged workspace (repeatable)",
    )
    targeted.add_argument(
        "--verb", action="append", dest="verbs", choices=("check", "lint", "test"),
        help="run only this Blood verb (repeatable; default: check, lint and test)",
    )
    targeted.add_argument(
        "--blood-arg", action="append", dest="blood_args", default=[], metavar="ARG",
        help="argument passed to each selected Blood verb; use --blood-arg=-k for leading dashes",
    )
    targeted.add_argument("--timeout", type=timeout_value, default=600.0)
    targeted.set_defaults(func=cmd_targeted)

    cli = sub.add_parser("cli", aliases=["counter"], help="verify bsh on the TSX and reference counter")
    cli.add_argument("reference_arg", nargs="?", metavar="REFERENCE")
    cli.add_argument("--reference", metavar="PATH")
    cli.add_argument("--cli", metavar="PATH", help="default: blood/bsh, then bsh on PATH")
    cli.add_argument("--app", metavar="PATH", help="default: examples/counter/App.tsx")
    cli.add_argument("--width", type=int, default=390)
    cli.add_argument("--height", type=int, default=844)
    cli.add_argument("--timeout", type=timeout_value, default=180.0)
    cli.set_defaults(func=cmd_cli)

    run = sub.add_parser(
        "run",
        help="run any command with the shared Linux build lock, memory guard and cgroup caps",
    )
    run.add_argument("command", nargs=argparse.REMAINDER, help="command to run, after --")
    run.set_defaults(func=cmd_run)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except VerifyError as exc:
        print(f"verify: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
