#!/usr/bin/env python3
"""Unit tests for the Blood compatibility driver and ordered CLI harness."""

import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import compat


def make_steps(*lines):
    steps = []
    for lineno, raw in enumerate(lines):
        verb, _, arg = raw.partition(" ")
        steps.append({
            "line": lineno,
            "verb": verb,
            "arg": arg.strip(),
            "raw": raw,
        })
    return steps


def harness_output(steps, statuses=None, mode="ordered", engine_opens=1, bundle_loads=1):
    statuses = statuses or {}
    counts = {
        "assertions_pass": 0, "assertions_fail": 0,
        "assertions_blocked": 0, "assertions_unsupported": 0,
        "actions_pass": 0, "actions_fail": 0,
        "actions_blocked": 0, "actions_unsupported": 0,
        "metadata": 0, "preconditions_pass": 0,
        "preconditions_unsupported": 0,
    }
    lines = [compat.HARNESS_START + json.dumps({
        "version": 1, "mode": mode, "outcomes": len(steps),
    })]
    for step in steps:
        verb = step["verb"]
        kind = compat._expected_outcome_kind(verb)
        if kind == "assertion":
            status = statuses.get(step["line"], "unsupported")
            counts[f"assertions_{status}"] += 1
        elif kind == "action":
            status = statuses.get(step["line"], "pass")
            counts[f"actions_{status}"] += 1
        elif kind == "metadata":
            status = "skipped"
            counts["metadata"] += 1
        else:
            status = statuses.get(step["line"], "pass")
            if status == "pass":
                counts["preconditions_pass"] += 1
            else:
                status = "unsupported"
                counts["preconditions_unsupported"] += 1
        lines.append(compat.HARNESS_LINE + json.dumps({
            "version": 1,
            "line": step["line"],
            "kind": kind,
            "verb": verb,
            "status": status,
            "detail": "",
        }))
    done = {"version": 1, "mode": mode, "outcomes": len(steps),
            "engine_opens": engine_opens, "bundle_loads": bundle_loads}
    done.update(counts)
    lines.append(compat.HARNESS_DONE + json.dumps(done))
    return "\n".join(lines) + "\n"


class SnapshotTests(unittest.TestCase):
    def test_visible_hidden_clipped_and_malformed(self):
        snapshot = "\n".join([
            'Root #1 frame=0,0 200x100 label=""',
            '  View #2 frame=0,0 200x100 label=""',
            '    Text #3 frame=0,0 80x20 label="" text="Visible"',
            '    View #4 frame=0,20 100x20 label="" hidden=true',
            '      Text #5 frame=0,0 80x20 label="" text="Hidden"',
            '    View #6 frame=10,50 40x40 label="" clip=true',
            '      Text #7 frame=0,0 30x10 label="" text="Inside"',
            '      Text #8 frame=80,0 30x10 label="" text="Clipped"',
            '    Text #9 frame=260,0 30x10 label="" text="Offscreen"',
        ])
        self.assertEqual(
            compat.parse_dump_texts(snapshot, 200, 100),
            ["Visible", "Inside"],
        )
        with self.assertRaises(compat.SnapshotError):
            compat.parse_dump_texts("", 200, 100)
        with self.assertRaises(compat.SnapshotError):
            compat.parse_dump_texts("not a tree dump", 200, 100)
        with self.assertRaises(compat.SnapshotError):
            compat.parse_dump_texts(
                'Root #1 frame=0,0 200x100 label=""\n  Text #1 frame=0,0 1x1 label=""',
                200, 100,
            )


class HarnessTests(unittest.TestCase):
    def run_fake_harness(self, steps, statuses=None, **kwargs):
        output = harness_output(steps, statuses, **kwargs)
        original = compat.run_command
        calls = []

        def fake(argv, timeout, cwd=compat.ROOT, min_mem_gib=0.0):
            calls.append(list(argv))
            return {
                "code": 0, "stdout": output, "stderr": "",
                "timed_out": False, "crashed": False, "signal": None,
                "elapsed": 0.01,
            }

        compat.run_command = fake
        try:
            target = {
                "id": "cases/fake", "entry_abs": "App.tsx",
                "script_abs": "script.txt",
            }
            opts = {"width": 390, "height": 844}
            result = compat.run_blood_harness(
                target, steps, compat.script_stats(steps), opts,
                "bsh", "esbuild", 10.0, 0.0, kwargs.get("mode") == "diagnostic-cases",
            )
            return result, calls
        finally:
            compat.run_command = original

    def test_ordered_harness_call_and_ack_conversion(self):
        steps = make_steps(
            "expect Visible",
            "tap text:+1",
            "cover ",
        )
        # Replace the invalid cover line with a real covers step.
        steps[2] = {"line": 2, "verb": "covers", "arg": "[events] onPress",
                    "raw": "covers [events] onPress"}
        result, calls = self.run_fake_harness(steps, {0: "pass"})
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:2], ["bsh", "compat"])
        self.assertIn("--script", calls[0])
        self.assertNotIn("test", calls[0])
        self.assertTrue(result["launch"]["ok"])
        self.assertEqual(result["harness"]["engine_opens"], 1)
        self.assertEqual(result["harness"]["bundle_loads"], 1)
        self.assertEqual(result["checks"][0]["status"], "pass")
        self.assertEqual(result["actions"]["executed"], 1)
        self.assertEqual(result["metadata_acks"], 1)
        self.assertNotIn(2, result["checks"])

    def test_host_observation_assertions_are_unsupported_not_false_pass(self):
        steps = make_steps(
            "noprop id:card pan",
            "nostyle id:card pan",
            "prop id:card pan value",
            "style id:card pan value",
            "listens id:card onPressDown",
        )
        statuses = {line: "unsupported" for line in range(len(steps))}
        result, _ = self.run_fake_harness(steps, statuses)
        self.assertEqual(result["check_counts"]["pass"], 0)
        self.assertEqual(result["check_counts"]["unsupported"], len(steps))
        for step in steps:
            self.assertEqual(
                result["checks"][step["line"]]["status"], "unsupported"
            )

    def test_malformed_and_missing_harness_output_is_rejected(self):
        steps = make_steps("expect Visible")
        with self.assertRaises(compat.HarnessOutputError):
            compat.parse_harness_output("", steps, "ordered", 1)
        with self.assertRaises(compat.HarnessOutputError):
            compat.parse_harness_output("not json\n", steps, "ordered", 1)
        good = harness_output(steps, {0: "pass"})
        with self.assertRaises(compat.HarnessOutputError):
            compat.parse_harness_output(
                "\n".join(line for line in good.splitlines() if '"line": 0' not in line),
                steps, "ordered", 1,
            )
        with self.assertRaises(compat.HarnessOutputError):
            compat.parse_harness_output(
                harness_output(steps, {0: "pass"}, engine_opens=2),
                steps, "ordered", 1,
            )


class InventoryAndGateTests(unittest.TestCase):
    def build_records(self):
        records = []
        for target in compat.discover_targets("all", ""):
            script = Path(target["script_abs"])
            steps = compat.parse_script(script)
            stats = compat.script_stats(steps)
            record = {
                "id": target["id"], "kind": target["kind"],
                "name": target["name"], "entry": target["entry"],
                "script": target["script"], "deferred": target["deferred"],
                "diagnostic": False, "ordered_acceptance": True,
                "script_stats": stats, "options": {},
                "reference": {"ran": False, "reason": "test"},
                "comparison": {"ran": False},
            }
            if target["deferred"]:
                record["blood"] = compat.deferred_blood()
                records.append(record)
                continue
            checks = {}
            known = {
                (line, verb, want)
                for line, verb, want in compat.KNOWN_PASSING.get(target["id"], ())
            }
            for step in steps:
                if step["verb"] in compat.ASSERT_VERBS or step["verb"] in compat.OTHER_ASSERTION_VERBS:
                    status = "pass" if (
                        target["id"], step["line"], step["verb"], step["arg"]
                    ) in known else (
                        "pass" if target["id"] == "examples/counter" and step["verb"] == "expect"
                        else "blocked"
                    )
                    checks[step["line"]] = {
                        "verb": step["verb"], "want": step["arg"],
                        "status": status, "detail": "",
                    }
            record["blood"] = {
                "launch": {
                    "ok": True, "category": None, "message": None,
                    "returncode": 0, "crashed": False,
                    "timed_out": False, "harness": "ordered",
                },
                "harness": {
                    "mode": "ordered", "engine_opens": 1,
                    "bundle_loads": 1, "protocol": 1,
                },
                "checks": checks,
                "check_counts": compat.count_checks(checks),
                "actions": {
                    "executed": 1, "failed": 0, "blocked": 0,
                    "unsupported": {}, "unsupported_total": 0,
                    "recorded": 1,
                },
                "preconditions": {},
                "metadata_acks": stats["metadata_covers"],
                "output_error": None,
            }
            records.append(record)
        return records

    def test_inventory_and_strict_gate(self):
        records = self.build_records()
        total = compat.aggregate(records)
        self.assertEqual(total["targets"], 18)
        self.assertEqual(total["active_targets"], 17)
        self.assertEqual(total["deferred_targets"], 1)
        self.assertEqual(total["checks_total_active"], 3043)
        self.assertEqual(total["other_assertions_active"], 2805)
        self.assertEqual(total["checks_total_deferred"], 8)
        self.assertEqual(total["other_assertions_deferred"], 16)
        self.assertEqual(total["metadata_covers_active"], 2074)
        self.assertEqual(total["metadata_covers_deferred"], 11)
        self.assertEqual(compat.gate_failures(records, total), [])

    def test_gate_rejects_lost_pass_missing_target_crash_malformed_and_replay(self):
        records = self.build_records()
        total = compat.aggregate(records)
        lost = copy.deepcopy(records)
        lost[0]["blood"]["checks"][0]["status"] = "fail"
        self.assertTrue(any(
            "lost passing assertion" in failure
            for failure in compat.gate_failures(lost, compat.aggregate(lost))
        ))
        missing = copy.deepcopy(records)
        missing = [r for r in missing if r["id"] != "cases/base"]
        self.assertTrue(any(
            "missing required target: cases/base" in failure
            for failure in compat.gate_failures(missing, compat.aggregate(missing))
        ))
        crash = copy.deepcopy(records)
        crash[0]["blood"]["launch"]["category"] = "process.crash"
        self.assertTrue(any(
            "crash or malformed output" in failure
            for failure in compat.gate_failures(crash, compat.aggregate(crash))
        ))
        malformed = copy.deepcopy(records)
        malformed[0]["blood"]["output_error"] = "bad snapshot"
        self.assertTrue(any(
            "malformed output" in failure
            for failure in compat.gate_failures(malformed, compat.aggregate(malformed))
        ))
        replay = copy.deepcopy(records)
        replay[0]["blood"]["harness"]["engine_opens"] = 2
        self.assertTrue(any(
            "replayed target" in failure
            for failure in compat.gate_failures(replay, compat.aggregate(replay))
        ))
        baseline = compat.passing_from_records(records)
        self.assertEqual(
            compat.gate_failures(records, total, baseline), []
        )

    def test_diagnostic_mode_never_mixes_with_acceptance(self):
        steps = compat.parse_script(
            Path(compat.ROOT / "tests/compat/cases/base/script.txt")
        )
        base = {"id": "cases/base", "kind": "case", "deferred": False}
        android_steps = compat.parse_script(
            Path(compat.ROOT / "tests/compat/cases/android/script.txt")
        )
        android = {"id": "cases/android", "kind": "case", "deferred": False}
        self.assertTrue(compat.diagnostic_eligible(base, steps))
        self.assertFalse(compat.diagnostic_eligible(android, android_steps))
        self.assertFalse(compat.diagnostic_eligible(
            {"id": "examples/counter", "kind": "example", "deferred": False},
            [],
        ))


if __name__ == "__main__":
    unittest.main()
