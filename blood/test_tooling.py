#!/usr/bin/env python3
"""Unit tests for the Blood verification and preparation tooling."""

import contextlib
import io
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import prepare
import unit_check
import verify


def write_script(path, body):
    path.write_text("#!/bin/sh\n" + textwrap.dedent(body), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def package(name, deps=(), extra=""):
    dep_lines = "".join(
        f'        Dep {{ name: "{d}", allow_ffi: true }}\n' if d else ""
        for d in deps
    )
    return (
        f'Package {{\n    name: "{name}"\n{extra}'
        + (f"    deps: [\n{dep_lines}    ]\n" if deps else "")
        + "}\n"
    )


class LockSubsetTests(unittest.TestCase):
    LOCK = textwrap.dedent(
        """\
        Lock {
          deps: [
            LockedDep {
              name: "root"
              deps: ["leaf", "mid"]
            }
            LockedDep {
              name: "mid"
              deps: ["leaf"]
            }
            LockedDep {
              name: "leaf"
            }
            LockedDep {
              name: "unused"
              deps: ["leaf"]
            }
          ]
        }
        """
    )

    def test_subset_keeps_reachable_closure_in_lock_order(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "package.lock"
            path.write_text(self.LOCK, encoding="utf-8")
            text, names = verify.subset_lock(path, {"root"})
            self.assertEqual(names, ["root", "mid", "leaf"])
            self.assertIn('name: "root"', text)
            self.assertNotIn('name: "unused"', text)
            text, names = verify.subset_lock(path, {"mid"})
            self.assertEqual(names, ["mid", "leaf"])

    def test_subset_omits_lock_without_external_deps(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "package.lock"
            path.write_text(self.LOCK, encoding="utf-8")
            self.assertEqual(verify.subset_lock(path, set()), (None, []))
            self.assertEqual(verify.subset_lock(Path(td) / "missing.lock", {"root"}), (None, []))

    def test_duplicate_lock_entry_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "package.lock"
            path.write_text(
                'Lock { deps: [\nLockedDep { name: "x" }\nLockedDep { name: "x" }\n] }\n',
                encoding="utf-8",
            )
            with self.assertRaises(verify.VerifyError):
                verify.parse_lock_entries(path)


class TargetedWorkspaceTests(unittest.TestCase):
    def make_repo(self, root, with_counter=True):
        repo = root / "repo"
        blood = repo / "blood"
        blood.mkdir(parents=True)
        (blood / "workspace.blood").write_text(
            'Workspace {\n    members: ["core", "compiler", "other"]\n}\n',
            encoding="utf-8",
        )
        for rel, name in (("core", "bsh"), ("compiler", "bsh.compiler"), ("other", "bsh.other")):
            package_dir = blood / rel
            package_dir.mkdir()
            (package_dir / "package.blood").write_text(package(name), encoding="utf-8")
            (package_dir / f"{rel}.blood").write_text("// fixture\n", encoding="utf-8")
        (blood / "compiler" / "package.blood").write_text(
            package("bsh.compiler", deps=("bsh",)), encoding="utf-8"
        )
        (blood / "other" / "package.blood").write_text(
            package("bsh.other", deps=("bsh", "external.dep")), encoding="utf-8"
        )
        (blood / "package.lock").write_text(
            textwrap.dedent(
                """\
                Lock {
                  deps: [
                    LockedDep {
                      name: "external.dep"
                      deps: ["leaf"]
                    }
                    LockedDep {
                      name: "leaf"
                    }
                  ]
                }
                """
            ),
            encoding="utf-8",
        )
        if with_counter:
            counter = repo / "examples" / "counter"
            counter.mkdir(parents=True)
            (counter / "App.tsx").write_text("// counter fixture\n", encoding="utf-8")
            compat_case = repo / "tests" / "compat" / "cases"
            compat_case.mkdir(parents=True)
            (compat_case / "sample.txt").write_text("// compat fixture\n", encoding="utf-8")
        return repo, blood

    def run_targeted(
        self, repo, blood, packages, log_path, fake_body=None,
        base=None, overlay=(), verbs=None, blood_args=(),
    ):
        fake = repo / "fake-blood"
        write_script(
            fake,
            fake_body
            or f"""\
            fixture=absent
            test -f ../examples/counter/App.tsx && fixture=present
            lock=absent
            test -f package.lock && lock=present
            printf '%s|%s|%s|%s\\n' "$1" "$(pwd)" "$fixture" "$lock" >> {str(log_path)!r}
            test -f workspace.blood || exit 10
            test -f core/core.blood || exit 11
            test -f compiler/compiler.blood || exit 12
            test ! -d other || exit 13
            test -f ../tests/compat/cases/sample.txt || exit 25
            """,
        )
        args = SimpleNamespace(
            packages=packages, timeout=10.0, base=base, overlay=list(overlay),
            verbs=verbs, blood_args=list(blood_args),
        )
        old_blood_dir, old_repo_root = verify.BLOOD_DIR, verify.REPO_ROOT
        old_find, old_make_env, old_read_members = verify.find_blood, verify.make_env, verify.read_members
        try:
            verify.BLOOD_DIR, verify.REPO_ROOT = blood, repo
            verify.find_blood = lambda: str(fake)
            verify.make_env = lambda: dict(os.environ)
            verify.read_members = lambda: ["core", "compiler", "other"]
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = verify.cmd_targeted(args)
            return rc, out.getvalue(), log_path.read_text(encoding="utf-8")
        finally:
            verify.BLOOD_DIR, verify.REPO_ROOT = old_blood_dir, old_repo_root
            verify.find_blood, verify.make_env, verify.read_members = old_find, old_make_env, old_read_members

    def test_targeted_stages_counter_fixture_and_workspace_layout(self):
        with tempfile.TemporaryDirectory() as td:
            repo, blood = self.make_repo(Path(td))
            log = Path(td) / "blood.log"
            rc, stdout, log_text = self.run_targeted(repo, blood, ["core", "compiler"], log)
        self.assertEqual(rc, 0)
        self.assertIn("targeted fixture: examples/counter", stdout)
        self.assertIn("targeted fixture: tests/compat", stdout)
        self.assertIn("targeted package.lock: omitted", stdout)
        self.assertIn("targeted workspace packages: core, compiler", stdout)
        rows = [line.split("|") for line in log_text.splitlines()]
        self.assertEqual([row[0] for row in rows], ["check", "lint", "test"])
        for verb, cwd, fixture, lock in rows:
            self.assertEqual(Path(cwd), Path(rows[0][1]))
            self.assertTrue(cwd.endswith("/blood"))
            self.assertEqual(fixture, "present")
            self.assertEqual(lock, "absent")

    def test_targeted_keeps_only_reachable_lock_entries(self):
        with tempfile.TemporaryDirectory() as td:
            repo, blood = self.make_repo(Path(td), with_counter=False)
            log = Path(td) / "blood.log"
            body = f"""\
            printf '%s|%s\\n' "$1" "$(pwd)" >> {str(log)!r}
            test -f package.lock || exit 14
            grep -q 'name: "external.dep"' package.lock || exit 15
            grep -q 'name: "leaf"' package.lock || exit 16
            ! grep -q unused package.lock || exit 17
            test -f other/other.blood || exit 18
            """
            rc, stdout, log_text = self.run_targeted(
                repo, blood, ["other"], log, fake_body=body
            )
        self.assertEqual(rc, 0)
        self.assertIn("targeted package.lock: external.dep, leaf", stdout)
        self.assertNotIn("targeted fixture", stdout)
        rows = [line.split("|") for line in log_text.splitlines()]
        self.assertEqual([row[0] for row in rows], ["check", "lint", "test"])
        self.assertTrue(all(Path(row[1]).name == "blood" for row in rows))

    def test_targeted_base_overlays_verb_and_args(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, blood = self.make_repo(root)
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                 "commit", "-qm", "base"],
                check=True,
            )
            # Dirty and untracked working-tree files must not leak into --base
            # staging unless explicitly overlaid.
            (blood / "core" / "core.blood").write_text("// dirty working core\n", encoding="utf-8")
            (blood / "compiler" / "compiler.blood").write_text("// working overlay\n", encoding="utf-8")
            (blood / "compiler" / "untracked.blood").write_text("// untracked\n", encoding="utf-8")
            nsh = blood / "compiler" / ".nsh"
            nsh.mkdir()
            (nsh / "esbuild").write_text("cache\n", encoding="utf-8")
            log = root / "blood.log"
            body = f"""\
            printf '%s\\n' "$*" >> {str(log)!r}
            printf 'cwd=%s\\n' "$(pwd)" >> {str(log)!r}
            test "$(cat core/core.blood)" = "// fixture" || exit 20
            test "$(cat compiler/compiler.blood)" = "// working overlay" || exit 21
            test -f compiler/.nsh/esbuild || exit 22
            test ! -f compiler/untracked.blood || exit 23
            test -f ../examples/counter/App.tsx || exit 24
            test -f ../tests/compat/cases/sample.txt || exit 25
            """
            rc, stdout, log_text = self.run_targeted(
                repo, blood, ["compiler"], log, fake_body=body,
                base="HEAD", overlay=["compiler/compiler.blood"],
                verbs=["test"], blood_args=["compiler_tests.blood", "-k", "memo"],
            )
        self.assertEqual(rc, 0)
        self.assertIn("targeted base: HEAD", stdout)
        self.assertIn("targeted overlay: compiler/compiler.blood", stdout)
        self.assertIn("targeted fixture: examples/counter", stdout)
        self.assertIn("targeted fixture: tests/compat", stdout)
        self.assertEqual(
            log_text.splitlines(),
            [
                "test compiler_tests.blood -k memo",
                "cwd=" + log_text.splitlines()[1].removeprefix("cwd="),
            ],
        )
        self.assertTrue(log_text.splitlines()[1].endswith("/blood"))

    def test_targeted_overlay_outside_blood_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, blood = self.make_repo(root)
            outside = root / "outside.blood"
            outside.write_text("// outside\n", encoding="utf-8")
            log = root / "blood.log"
            with self.assertRaises(verify.VerifyError):
                self.run_targeted(repo, blood, ["compiler"], log, overlay=[str(outside)])


class PreparePackagesTests(unittest.TestCase):
    def make_root(self, root, lock_text='Lock { deps: [LockedDep { name: "a" }] }\n'):
        (root / "package.lock").write_text(lock_text, encoding="utf-8")
        return root

    def test_prepare_packages_runs_pkg_fetch(self):
        with tempfile.TemporaryDirectory() as td:
            root = self.make_root(Path(td))
            log = root / "fetch.log"
            blood = root / "blood"
            write_script(
                blood,
                f"""\
                printf '%s\\n' "$*" >> {str(log)!r}
                pwd >> {str(log)!r}
                printf 'pkg: 10 verified dependencies\\n'
                """,
            )
            old_root = prepare.ROOT
            try:
                prepare.ROOT = root
                with mock.patch.object(prepare.shutil, "which", return_value=str(blood)):
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        prepare.prepare_packages()
                lines = log.read_text(encoding="utf-8").splitlines()
            finally:
                prepare.ROOT = old_root
        self.assertEqual(lines[0], "pkg fetch")
        self.assertEqual(lines[1], str(root))
        self.assertIn("pkg: 10 verified dependencies", out.getvalue())

    def test_prepare_packages_propagates_failure(self):
        with tempfile.TemporaryDirectory() as td:
            root = self.make_root(Path(td))
            blood = root / "blood"
            write_script(blood, "printf 'network down\\n' >&2\nexit 7\n")
            old_root = prepare.ROOT
            try:
                prepare.ROOT = root
                with mock.patch.object(prepare.shutil, "which", return_value=str(blood)):
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        with self.assertRaisesRegex(RuntimeError, "exit 7"):
                            prepare.prepare_packages()
            finally:
                prepare.ROOT = old_root
        self.assertIn("network down", err.getvalue())

    def test_prepare_packages_skips_without_blood(self):
        with tempfile.TemporaryDirectory() as td:
            root = self.make_root(Path(td))
            old_root = prepare.ROOT
            try:
                prepare.ROOT = root
                with mock.patch.object(prepare.shutil, "which", return_value=None):
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        prepare.prepare_packages()
            finally:
                prepare.ROOT = old_root
        self.assertIn("blood pkg fetch", err.getvalue())

    def test_prepare_packages_skips_without_lock_entries(self):
        with tempfile.TemporaryDirectory() as td:
            root = self.make_root(Path(td), lock_text="Lock { deps: [] }\n")
            old_root = prepare.ROOT
            try:
                prepare.ROOT = root
                with mock.patch.object(prepare.shutil, "which") as which:
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        prepare.prepare_packages()
            finally:
                prepare.ROOT = old_root
        which.assert_not_called()
        self.assertIn("no locked dependencies", out.getvalue())

    def test_esbuild_platform_supports_arm64_host(self):
        with mock.patch.object(prepare.sys, "platform", "linux"), \
                mock.patch.object(prepare.platform, "machine", return_value="aarch64"):
            self.assertEqual(prepare.esbuild_platform(), ("linux-arm64", False))
        with mock.patch.object(prepare.sys, "platform", "darwin"), \
                mock.patch.object(prepare.platform, "machine", return_value="arm64"):
            self.assertEqual(prepare.esbuild_platform(), ("darwin-arm64", False))
        with mock.patch.object(prepare.sys, "platform", "win32"), \
                mock.patch.object(prepare.platform, "machine", return_value="AMD64"):
            self.assertEqual(prepare.esbuild_platform(), ("win32-x64", True))
        with mock.patch.object(prepare.sys, "platform", "linux"), \
                mock.patch.object(prepare.platform, "machine", return_value="mips"):
            with self.assertRaises(RuntimeError):
                prepare.esbuild_platform()



class UnitCheckTests(unittest.TestCase):
    def test_scan_catches_new_public_bare_lengths(self):
        source = textwrap.dedent(
            """\
            pub fn width(bounds: bsh.geometry.Bounds) -> f32 { 0.0 }
            pub fn resize(
                size: bsh.geometry.Size,
                scale: Option<f64>,
                box: (f32, f32),
            ) -> [f32; 2] { [] }
            pub const FONT: f32 = 14.0
            pub struct Card {
                pub height: f32 = 0.0
                pub inset: bsh.geometry.Points = bsh.geometry.Points.ZERO
                priv hidden: f64 = 0.0
            }
            pub enum Flag { None, Size(f32), Box { width: f32, height: bsh.geometry.Points } }
            priv fn hidden(value: f32) -> f32 { value }
            test "locals are not public API" {
                let local: f32 = 1.0
                assert local == 1.0
            }
            """
        )
        self.assertEqual(
            unit_check.scan_source("sample", source),
            {
                "sample::width ->",
                "sample::resize(scale)",
                "sample::resize(box)",
                "sample::resize ->",
                "sample::FONT",
                "sample::Card.height",
                "sample::Flag::Size.0",
                "sample::Flag::Box.width",
            },
        )

    def test_check_allows_only_listed_unitless_items_and_rejects_stale_entries(self):
        with tempfile.TemporaryDirectory() as td:
            core = Path(td) / "core"
            core.mkdir()
            for name, body in (
                ("geometry.blood", "pub fn scale(value: f32) -> f32 { value }\n"),
                ("input.blood", "pub fn slop() -> bsh.geometry.Points { bsh.geometry.Points.ZERO }\n"),
                ("measure.blood", "pub const RATIO: f32 = 1.2\n"),
            ):
                (core / name).write_text(body, encoding="utf-8")
            allow = core / "unitless.txt"
            allow.write_text(
                "geometry::scale(value) # unitless scale factor\n"
                "geometry::scale -> # unitless scaled value\n"
                "measure::RATIO # unitless ratio\n",
                encoding="utf-8",
            )
            self.assertEqual(unit_check.check(core), [])

            # A newly introduced bare length must fail.
            (core / "input.blood").write_text(
                "pub fn slop(width: f32) -> bsh.geometry.Points { bsh.geometry.Points.ZERO }\n",
                encoding="utf-8",
            )
            errors = unit_check.check(core)
            self.assertTrue(any("input::slop(width)" in error for error in errors))

            # A stale entry and an unexplained entry must fail too.
            allow.write_text(
                "geometry::scale(value) # unitless scale factor\n"
                "geometry::scale -> # unitless scaled value\n"
                "measure::RATIO # unitless ratio\n"
                "measure::GONE # removed\n",
                encoding="utf-8",
            )
            errors = unit_check.check(core)
            self.assertTrue(any("stale entry" in error for error in errors))
            allow.write_text("measure::RATIO\n", encoding="utf-8")
            errors = unit_check.check(core)
            self.assertTrue(any("needs a reason" in error for error in errors))

    def test_repository_public_units_are_typed(self):
        self.assertEqual(unit_check.check(), [])

class GuardTests(unittest.TestCase):
    def test_run_applies_shared_guard_and_propagates_status(self):
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "build.lock"
            tmpdir = Path(td) / "tmp"
            proc = mock.Mock(returncode=7)
            captured = {}

            def fake_run(argv, env=None):
                captured["argv"] = argv
                captured["env"] = env
                return proc

            old_lock, old_tmpdir = verify.GUARD_LOCK, verify.GUARD_TMPDIR
            try:
                verify.GUARD_LOCK, verify.GUARD_TMPDIR = lock, tmpdir
                args = mock.Mock(command=["--", "echo", "ok"])
                with mock.patch.object(verify.sys, "platform", "linux"), \
                        mock.patch.object(verify.shutil, "which", return_value="/usr/bin/systemd-run"), \
                        mock.patch.object(verify, "mem_available_kb", return_value=verify.GUARD_MIN_AVAILABLE_KB), \
                        mock.patch.object(verify.subprocess, "run", side_effect=fake_run):
                    rc = verify.cmd_run(args)
                lock_existed = lock.exists()
                tmpdir_existed = tmpdir.is_dir()
            finally:
                verify.GUARD_LOCK, verify.GUARD_TMPDIR = old_lock, old_tmpdir
        self.assertEqual(rc, 7)
        self.assertTrue(lock_existed)
        self.assertTrue(tmpdir_existed)
        self.assertEqual(captured["env"]["TMPDIR"], str(tmpdir))
        self.assertEqual(
            captured["argv"],
            [
                "/usr/bin/systemd-run", "--user", "--scope", "--quiet",
                "-p", "MemoryHigh=2304M", "-p", "MemoryMax=3G", "-p", "MemorySwapMax=0",
                "--", "echo", "ok",
            ],
        )

    def test_run_refuses_low_memory_without_running_command(self):
        with tempfile.TemporaryDirectory() as td:
            old_lock, old_tmpdir = verify.GUARD_LOCK, verify.GUARD_TMPDIR
            try:
                verify.GUARD_LOCK = Path(td) / "build.lock"
                verify.GUARD_TMPDIR = Path(td) / "tmp"
                args = mock.Mock(command=["--", "echo", "no"])
                with mock.patch.object(verify.sys, "platform", "linux"), \
                        mock.patch.object(verify.shutil, "which", return_value="/usr/bin/systemd-run"), \
                        mock.patch.object(verify, "mem_available_kb", return_value=verify.GUARD_MIN_AVAILABLE_KB - 1), \
                        mock.patch.object(verify.subprocess, "run") as run:
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        rc = verify.cmd_run(args)
            finally:
                verify.GUARD_LOCK, verify.GUARD_TMPDIR = old_lock, old_tmpdir
        self.assertEqual(rc, 75)
        run.assert_not_called()
        self.assertIn("MemAvailable", err.getvalue())

    def test_run_maps_negative_signal_status(self):
        with tempfile.TemporaryDirectory() as td:
            old_lock, old_tmpdir = verify.GUARD_LOCK, verify.GUARD_TMPDIR
            try:
                verify.GUARD_LOCK = Path(td) / "build.lock"
                verify.GUARD_TMPDIR = Path(td) / "tmp"
                args = mock.Mock(command=["--", "sleep", "30"])
                with mock.patch.object(verify.sys, "platform", "linux"), \
                        mock.patch.object(verify.shutil, "which", return_value="/usr/bin/systemd-run"), \
                        mock.patch.object(verify, "mem_available_kb", return_value=verify.GUARD_MIN_AVAILABLE_KB), \
                        mock.patch.object(verify.subprocess, "run", return_value=mock.Mock(returncode=-9)):
                    rc = verify.cmd_run(args)
            finally:
                verify.GUARD_LOCK, verify.GUARD_TMPDIR = old_lock, old_tmpdir
        self.assertEqual(rc, 137)


if __name__ == "__main__":
    unittest.main(verbosity=2)
