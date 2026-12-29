"""Check changed Python lines in applications and shared libraries against the CI base."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOTS = ("apps", "libs", "scripts", "tests")


def changed_ranges(diff: str) -> dict[str, list[range]]:
    files: dict[str, list[range]] = {}
    current = None
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            current = None
        elif line.startswith('+++ "'):
            raise ValueError("A quoted Python path cannot be checked safely")
        elif line.startswith("+++ b/"):
            current = files.setdefault(line[6:].rstrip("\t"), [])
        elif current is not None and (
            match := re.match(r"@@ -[0-9,]+ \+(\d+)(?:,(\d+))? @@", line)
        ):
            start = int(match[1])
            current.append(range(start, start + int(match[2] or 1)))
    return files


def main() -> int:
    base = os.environ["BASE_SHA"]
    if not re.fullmatch("[0-9a-f]{40}", base):
        raise SystemExit("Invalid base SHA")
    if base == "0" * 40:
        base = (
            subprocess.check_output(["git", "hash-object", "-t", "tree", "--stdin"], input=b"")
            .decode()
            .strip()
        )
    patch = subprocess.check_output(
        [
            "git",
            "-c",
            "core.quotePath=false",
            "diff",
            "--no-ext-diff",
            "--no-renames",
            "--unified=0",
            base,
            "--",
            *(f":(glob){root}/**/*.py" for root in ROOTS),
        ],
        encoding="utf-8",
    )
    changes = changed_ranges(patch)
    if not any(any(ranges) for ranges in changes.values()):
        print("No Python additions in the selected range")
        return 0

    commands = [
        ["ruff", "check", "--no-fix", "--output-format=json", *ROOTS],
        [
            "mypy",
            "--ignore-missing-imports",
            "--follow-imports=skip",
            "--check-untyped-defs",
            "--no-incremental",
            "-O",
            "json",
            "apps/control-api/src",
            "apps/agent-runtime/src",
            "apps/jobs-worker/src",
            "libs/python",
        ],
    ]
    failures = 0
    for command in commands:
        run = subprocess.run(command, check=False, capture_output=True, encoding="utf-8")
        if run.returncode not in (0, 1) or (run.returncode and not run.stdout.strip()):
            sys.exit(run.stderr or f"Unable to run {command[0]}")
        if command[0] == "ruff":
            diagnostics = json.loads(run.stdout)
        else:
            diagnostics = [json.loads(line) for line in run.stdout.splitlines()]
        if run.returncode and not diagnostics:
            sys.exit(f"Missing diagnostics from {command[0]}")
        for issue in diagnostics:
            if issue.get("severity") == "note":
                continue
            filename = issue.get("filename") or issue["file"]
            path = Path(filename).resolve().relative_to(Path.cwd()).as_posix()
            row = issue["location"]["row"] if "location" in issue else issue["line"]
            if any(row in lines for lines in changes.get(path, [])):
                print(f"{path}:{row} {command[0]} {issue['code']} {issue['message']}")
                failures += 1
        print(f"{command[0]} reported {len(diagnostics)} diagnostics across the tree")
    return int(failures > 0)


if __name__ == "__main__":
    sys.exit(main())
