"""Monotonic no-regression Ruff baseline gate.

Existing per-(file, code) debt may only shrink; any new violation or count
increase fails CI with a non-zero exit code.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = ROOT / "scripts" / "ruff-baseline.json"
TARGETS = ("statebar_mcp", "tests")
FORBIDDEN_CODES: frozenset[str] = frozenset({"F821"})


def _run_ruff() -> list[dict[str, object]]:
    ruff = os.environ.get("RUFF_BIN")
    if ruff:
        cmd = [ruff]
    else:
        if importlib.util.find_spec("ruff") is None:
            sys.stderr.write(f"ruff is not installed in {sys.executable}; install ruff or set RUFF_BIN.\n")
            raise SystemExit(2)
        cmd = [sys.executable, "-m", "ruff"]
    try:
        proc = subprocess.run(
            [*cmd, "check", *TARGETS, "--no-cache", "--output-format=json"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except OSError as exc:
        sys.stderr.write(f"Failed to execute ruff ({cmd[0]}): {exc}\n")
        raise SystemExit(2) from exc
    if proc.returncode not in {0, 1} or not proc.stdout.strip():
        sys.stderr.write(proc.stdout + proc.stderr or "ruff produced empty JSON output.\n")
        raise SystemExit(proc.returncode if proc.returncode not in {0, 1} else 2)
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        sys.stderr.write(f"{proc.stdout}{proc.stderr}\nInvalid ruff JSON output: {exc}\n")
        raise SystemExit(2) from exc
    if not isinstance(parsed, list):
        sys.stderr.write("Unexpected ruff JSON payload (expected a list).\n")
        raise SystemExit(2)
    return parsed


def _key(item: dict[str, object]) -> str:
    path = Path(str(item["filename"]))
    try:
        rel = path.resolve().relative_to(ROOT.resolve())
    except ValueError:
        rel = path
    return f"{rel.as_posix()}|{item['code']}"


def evaluate(current: Counter[str], allowed: dict[str, int]) -> tuple[list[str], list[tuple[str, int, int]]]:
    forbidden = sorted(k for k, n in current.items() if n > 0 and k.rsplit("|", 1)[-1] in FORBIDDEN_CODES)
    regressions = [(k, n, allowed.get(k, 0)) for k, n in sorted(current.items()) if n > allowed.get(k, 0)]
    return forbidden, regressions


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    baseline_path = Path(args[0]) if args else BASELINE_PATH
    raw = json.loads(baseline_path.read_text(encoding="utf-8"))
    allowed = {str(k): int(v) for k, v in raw["entries"].items()}
    current = Counter(_key(item) for item in _run_ruff())
    forbidden, regressions = evaluate(current, allowed)

    base_total, cur_total = sum(allowed.values()), sum(current.values())
    print(f"Ruff debt: current={cur_total}, baseline={base_total}")
    for key in forbidden:
        print(f"Forbidden Ruff finding: {key}: {current[key]}", file=sys.stderr)
    for key, count, limit in regressions:
        print(f"Ruff regression: {key}: current={count}, allowed={limit}", file=sys.stderr)
    if forbidden or regressions:
        return 1
    if cur_total < base_total:
        print(f"Historical Ruff debt reduced by {base_total - cur_total} finding(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
