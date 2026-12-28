"""Validate the local evidence log and display the last observation per check."""

import csv
from datetime import date
from pathlib import Path
import re
import sys


PILOT = ("counter", "consumer", "backend", "gtk", "android", "sdk-linux", "sdk-droid", "wasm")
HOSTS = ("gtk-xvfb-x64", "gtk-omarchy-arm64", "views-emulator", "views-phone-arm64",
         "sdk-omarchy-arm64", "sdk-emulator", "sdk-phone-arm64", "ui.web-webgpu", "ui.web-canvas2d")
UX = ("install", "counter", "tree", "reader", "prepend", "scale", "tasks")


def report(rows):
    latest = {}
    day = date.min
    for number, row in enumerate(rows, 2):
        stamp, revision, scope, target, check, status, evidence = row
        if date.fromisoformat(stamp) < day or not re.fullmatch("[0-9a-f]{40}", revision):
            raise ValueError(f"line {number} needs chronological dates and a full revision")
        day = date.fromisoformat(stamp)
        allowed = PILOT if target == "shared" else UX if target in HOSTS else ()
        if check not in allowed or status not in ("open", "partial", "blocked", "pass"):
            raise ValueError(f"line {number} has an unknown target, check or status")
        if scope not in ("commit", "worktree") or not evidence.strip():
            raise ValueError(f"line {number} needs a source scope and evidence")
        if scope == "worktree" and status == "pass":
            raise ValueError(f"line {number} needs a pinned commit for a pass")
        latest[target, check] = status, f"{stamp} {revision[:9]} {scope} {evidence}"
    if not latest:
        raise ValueError("empty evidence log")
    for title, targets, checks in (("Engineering pilot", ("shared",), PILOT),
                                   ("App behavior", HOSTS, UX)):
        print(title)
        print(f"{'target':20}" + "".join(f"{key:10}" for key in checks))
        for target in targets:
            cells = [latest.get((target, key), ("open",))[0] for key in checks]
            print(f"{target:20}" + "".join(f"{cell:10}" for cell in cells))
        print()
    for (target, key), (status, detail) in latest.items():
        print(f"{target}.{key} {status} | {detail}")


if __name__ == "__main__":
    try:
        with Path(__file__).with_name("evidence.tsv").open(encoding="utf-8", newline="") as log:
            rows = csv.reader(log, delimiter="\t")
            if next(rows, []) != "date revision scope target check status evidence".split():
                raise ValueError("unexpected evidence header")
            report(rows)
    except (OSError, ValueError, csv.Error) as error:
        sys.exit(f"Invalid native evidence: {error}")
