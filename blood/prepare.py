#!/usr/bin/env python3
"""Prepare pinned native dependencies and package provenance receipts for Blood.

Uses the Python standard library only for native archives. Verified local
archives (including Cargo's cache) work offline, and existing complete outputs
are left untouched. When `blood` is on PATH, runs `blood pkg fetch` so
`package.lock` receipts are present before the first `blood check`.
"""

import base64, copy, hashlib, hmac, os, platform, re, secrets, shutil, subprocess, sys, tarfile
import tempfile, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
COMPILER_NSH = ROOT / "compiler" / ".nsh"
JS_NSH = ROOT / "js" / ".nsh"

QUICKJS_FILES = tuple("quickjs/" + name for name in (
    "builtin-array-fromasync.h", "builtin-iterator-zip-keyed.h", "builtin-iterator-zip.h",
    "cutils.h", "dtoa.c", "dtoa.h", "libregexp-opcode.h", "libregexp.c", "libregexp.h",
    "libunicode-table.h", "libunicode.c", "libunicode.h", "list.h", "quickjs-atom.h",
    "quickjs-c-atomics.h", "quickjs-opcode.h", "quickjs.c", "quickjs.h",
))

# (name, version, sha256, destination, extra dirs, extra files, required markers)
CRATES = (
    ("tree-sitter", "0.25.10",
     "78f873475d258561b06f1c595d93308a7ed124d9977cb26b148c2084a4a3cc87",
     COMPILER_NSH / "tree-sitter-0.25.10", ("include", "src"), ("Cargo.toml",),
     ("Cargo.toml", "include/tree_sitter/api.h", "src/lib.c")),
    ("tree-sitter-javascript", "0.25.0",
     "68204f2abc0627a90bdf06e605f5c470aa26fdcb2081ea553a04bdad756693f5",
     COMPILER_NSH / "tree-sitter-javascript-0.25.0", ("src",), ("Cargo.toml",),
     ("Cargo.toml", "src/parser.c", "src/scanner.c")),
    ("quickjs-jit-sys", "0.15.3",
     "799b2000a4ae845191d883d37cc64d2a4b359243e6a6801ff1d90b4918e5981d",
     JS_NSH / "quickjs-jit-sys-0.15.3", (), QUICKJS_FILES,
     ("quickjs/quickjs.c", "quickjs/quickjs.h")),
)

ESBUILD_VERSION = "0.27.4"
ESBUILD_INTEGRITY = {
    "linux-x64": "sha512-S5qOXrKV8BQEzJPVxAwnryi2+Iq5pB40gTEIT69BQONqR7JH1EPIcQ/Uiv9mCnn05jff9umq/5nqzxlqTOg9NA==",
    "linux-arm64": "sha512-7nQOttdzVGth1iz57kxg9uCz57dxQLHWxopL6mYuYthohPKEK0vU0C3O21CcBK6KDlkYVcnDXY099HcCDXd9dA==",
    "darwin-arm64": "sha512-b7xaGIwdJlht8ZFCvMkpDN6uiSmnxxK56N2GDTMYPr2/gzvfdQN8rTfBsvVKmIVY/X7EM+/hJKEIbbHs9oA4tQ==",
    "darwin-x64": "sha512-sR+OiKLwd15nmCdqpXMnuJ9W2kpy0KigzqScqHI3Hqwr7IXxBp3Yva+yJwoqh7rE8V77tdoheRYataNKL4QrPw==",
    "win32-x64": "sha512-+knoa0BDoeXgkNvvV1vvbZX4+hizelrkwmGJBdT17t8FNPwG2lKemmuMZlmaNQ3ws3DKKCxpb4zRZEIp3UxFCg==",
    "win32-arm64": "sha512-Z9SExBg2y32smoDQdf1HRwHRt6vAHLXcxD2uGgO/v2jK7Y718Ix4ndsbNMU/+1Qiem9OiOdaqitioZwxivhXYg==",
}


def verify_sha256(path, expected):
    return hmac.compare_digest(hashlib.sha256(path.read_bytes()).hexdigest(), expected)


def verify_sri_sha512(path, expected):
    actual = "sha512-" + base64.b64encode(hashlib.sha512(path.read_bytes()).digest()).decode("ascii")
    return hmac.compare_digest(actual, expected)


def cargo_crate_candidates(filename):
    homes = [Path(os.environ["CARGO_HOME"])] if os.environ.get("CARGO_HOME") else []
    homes.append(Path.home() / ".cargo")
    for home in dict.fromkeys(homes):
        cache = home / "registry" / "cache"
        if cache.is_dir():
            for registry in sorted(cache.iterdir()):
                candidate = registry / filename
                if candidate.is_file():
                    yield candidate


def resolve_archive(candidates, verify, url, filename, tempdir):
    for candidate in candidates:
        if candidate.is_file():
            if verify(candidate):
                print(f"using {candidate}")
                return candidate
            print(f"ignoring invalid checksum: {candidate}", file=sys.stderr)
    target = tempdir / filename
    print(f"downloading {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "blood-prepare/1"})
    with urllib.request.urlopen(request, timeout=60) as response, open(target, "wb") as out:
        shutil.copyfileobj(response, out, 1024 * 1024)
    if not verify(target):
        raise RuntimeError(f"checksum mismatch after download: {url}")
    return target


def safe_parts(name):
    if not name or "\x00" in name or "\\" in name or name.startswith("/"):
        raise ValueError(f"unsafe archive member path: {name!r}")
    parts = name.rstrip("/").split("/")
    if any(part in ("", ".", "..") for part in parts) or ":" in parts[0]:
        raise ValueError(f"unsafe archive member path: {name!r}")
    return parts


def extract_selected(archive, top, stage, choose):
    """Validate every member, then extract only regular files chosen by `choose`."""
    with tarfile.open(archive, "r:*") as tar:
        members = tar.getmembers()
        if not members:
            raise ValueError("empty archive")
        selected, seen = [], set()
        for member in members:
            parts = safe_parts(member.name)
            if parts[0] != top:
                raise ValueError(f"unexpected archive root: {member.name!r}")
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"unsupported archive member type: {member.name!r}")
            if not member.isfile():
                continue
            out = choose("/".join(parts[1:]))
            if out is None:
                continue
            safe_parts(out)
            if out in seen:
                raise ValueError(f"duplicate archive member: {member.name!r}")
            seen.add(out)
            chosen = copy.copy(member)
            chosen.name, chosen.pax_headers, chosen.mode = out, {}, 0o644
            selected.append(chosen)
        if not selected:
            return
        try:
            tar.extractall(path=stage, members=selected, filter="data")
        except TypeError:
            # Python before 3.12 lacks filters; members are already validated.
            tar.extractall(path=stage, members=selected)


def publish(src, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if os.path.lexists(dest):
        backup = dest.with_name(f".{dest.name}.old-{os.getpid()}-{secrets.token_hex(4)}")
        os.replace(dest, backup)
    try:
        os.replace(src, dest)
    except BaseException:
        if backup is not None and not os.path.lexists(dest):
            os.replace(backup, dest)
        raise
    if backup is not None:
        if os.path.isdir(backup) and not os.path.islink(backup):
            shutil.rmtree(backup)
        elif os.path.lexists(backup):
            os.unlink(backup)


def prepare_crate(crate, tempdir):
    name, version, sha256, dest, dirs, files, required = crate
    if all((dest / rel).is_file() for rel in required):
        print(f"{name} {version} already prepared")
        return
    filename = f"{name}-{version}.crate"
    url = f"https://static.crates.io/crates/{name}/{filename}"
    candidates = [COMPILER_NSH / filename, JS_NSH / filename, *cargo_crate_candidates(filename)]
    archive = resolve_archive(
        candidates, lambda path: verify_sha256(path, sha256), url, filename, tempdir
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{dest.name}.stage-", dir=dest.parent))
    try:
        def choose(rel):
            return rel if rel in files or any(rel.startswith(d + "/") for d in dirs) else None

        extract_selected(archive, f"{name}-{version}", stage, choose)
        missing = [rel for rel in required if not (stage / rel).is_file()]
        if missing:
            raise ValueError(f"archive missing required files: {filename} ({', '.join(missing)})")
        publish(stage, dest)
        stage = None
    finally:
        if stage is not None and os.path.lexists(stage):
            shutil.rmtree(stage, ignore_errors=True)
    print(f"prepared {name} {version} in {dest}")


def esbuild_platform():
    if sys.platform.startswith("linux"):
        os_name = "linux"
    elif sys.platform == "darwin":
        os_name = "darwin"
    elif sys.platform in ("win32", "cygwin") or os.name == "nt":
        os_name = "win32"
    else:
        raise RuntimeError(f"unsupported platform: {sys.platform}")
    arch = {"x86_64": "x64", "amd64": "x64", "x64": "x64",
            "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine().lower())
    if arch is None:
        raise RuntimeError(f"unsupported architecture: {platform.machine()}")
    key = f"{os_name}-{arch}"
    if key not in ESBUILD_INTEGRITY:
        raise RuntimeError(f"unsupported esbuild platform: {key}")
    return key, os_name == "win32"


def prepare_esbuild(tempdir):
    key, is_windows = esbuild_platform()
    binary_name = "esbuild.exe" if is_windows else "esbuild"
    dest = COMPILER_NSH / binary_name
    if dest.is_file() and dest.stat().st_size > 0:
        if not is_windows and not os.access(dest, os.X_OK):
            dest.chmod(dest.stat().st_mode | 0o111)
        print(f"esbuild {ESBUILD_VERSION} ({key}) already prepared")
        return
    filename = f"{key}-{ESBUILD_VERSION}.tgz"
    url = f"https://registry.npmjs.org/@esbuild/{key}/-/{key}-{ESBUILD_VERSION}.tgz"
    candidates = sorted(path for path in (
        COMPILER_NSH / "esbuild.tgz",
        COMPILER_NSH / f"esbuild-{key}-{ESBUILD_VERSION}.tgz",
        COMPILER_NSH / f"esbuild-{key}.tgz",
    ) if path.is_file())
    archive = resolve_archive(
        candidates, lambda path: verify_sri_sha512(path, ESBUILD_INTEGRITY[key]),
        url, filename, tempdir,
    )
    member_path = "esbuild.exe" if is_windows else "bin/esbuild"
    COMPILER_NSH.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".{binary_name}.stage-", dir=COMPILER_NSH))
    try:
        extract_selected(
            archive, "package", stage,
            lambda rel: binary_name if rel == member_path else None,
        )
        staged = stage / binary_name
        if not staged.is_file() or staged.stat().st_size == 0:
            raise ValueError(f"archive does not contain package/{member_path}")
        if not is_windows:
            os.chmod(staged, 0o755)
        publish(staged, dest)
    finally:
        if os.path.lexists(stage):
            shutil.rmtree(stage, ignore_errors=True)
    print(f"prepared esbuild {ESBUILD_VERSION} ({key}) in {dest}")


def prepare_packages():
    lock = ROOT / "package.lock"
    if not lock.is_file() or not re.search(r"\bLockedDep\s*\{", lock.read_text(encoding="utf-8")):
        print("package dependencies: no locked dependencies to fetch")
        return
    blood = shutil.which("blood")
    if blood is None:
        print(
            "warning: blood was not found on PATH; skipped fetching dependency receipts "
            "(run `blood pkg fetch` in blood/ after installing Blood 0.0.25)",
            file=sys.stderr,
        )
        return
    proc = subprocess.run(
        [blood, "pkg", "fetch"], cwd=ROOT, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if proc.returncode:
        for stream in (proc.stdout, proc.stderr):
            if stream:
                print(stream, file=sys.stderr, end="" if stream.endswith("\n") else "\n")
        raise RuntimeError(
            f"blood pkg fetch failed with exit {proc.returncode}; "
            "check network access and package provenance"
        )
    if proc.stdout:
        print(proc.stdout.rstrip())
    if proc.stderr:
        print(proc.stderr.rstrip(), file=sys.stderr)


def main():
    with tempfile.TemporaryDirectory(prefix="blood-prepare-") as td:
        tempdir = Path(td)
        for crate in CRATES:
            prepare_crate(crate, tempdir)
        prepare_esbuild(tempdir)
    prepare_packages()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"prepare: {error}", file=sys.stderr)
        sys.exit(1)
