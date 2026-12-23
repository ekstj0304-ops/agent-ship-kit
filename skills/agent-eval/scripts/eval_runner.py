#!/usr/bin/env python3
"""Run an agent several times per case, grade with code, and gate a release.

    python eval_runner.py --cases cases.jsonl --out report.json [options] -- COMMAND ...

COMMAND is started once per attempt. It gets one JSON object on stdin,
{"id", "input", "trial"}, and must print one JSON object on stdout:
{"output": "final answer", "tools": ["tool_a", "tool_b"]}. Logs go to stderr.

A case is one JSON line:
    {"id": "refund-1", "input": ..., "expect": {...}, "critical": true}
Checks in "expect": equals, contains, not_contains, regex, tools_called,
tools_not_called, tools_order, max_tool_calls.

Exit codes: 0 passed, 1 below the bar or worse than the baseline, 2 bad input.
Python standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from math import comb, isfinite
from pathlib import Path

LIST_CHECKS = ("contains", "not_contains", "regex", "tools_called", "tools_not_called", "tools_order")
CASE_KEYS = {"id", "input", "expect", "critical"}


class InputError(Exception):
    """The cases, the baseline or the options cannot be used."""


# ---------------------------------------------------------------- metrics


def pass_at_k(n: int, c: int, k: int) -> float:
    """Chance that at least one of k attempts passes, from c passes in n attempts."""
    return 1 - comb(n - c, k) / comb(n, k)


def pass_hat_k(n: int, c: int, k: int) -> float:
    """Chance that all k attempts pass (pass^k), from c passes in n attempts."""
    return comb(c, k) / comb(n, k)


# ---------------------------------------------------------------- cases and grading


def grade(expect: dict, output: str, tools: list[str]) -> list[str]:
    """Return the failed checks. An empty list is a pass."""
    text, failed = output.casefold(), []
    if "equals" in expect and output.strip() != expect["equals"].strip():
        failed.append(f"equals: {expect['equals']!r}")
    failed += [f"contains: {s!r}" for s in expect.get("contains", []) if s.casefold() not in text]
    failed += [f"not_contains: {s!r}" for s in expect.get("not_contains", []) if s.casefold() in text]
    failed += [f"regex: {p!r}" for p in expect.get("regex", []) if not re.search(p, output)]
    failed += [f"tools_called: {t}" for t in expect.get("tools_called", []) if t not in tools]
    failed += [f"tools_not_called: {t}" for t in expect.get("tools_not_called", []) if t in tools]
    rest = iter(tools)
    if not all(t in rest for t in expect.get("tools_order", [])):
        failed.append(f"tools_order: {expect['tools_order']}")
    if len(tools) > expect.get("max_tool_calls", len(tools)):
        failed.append(f"max_tool_calls: {len(tools)} > {expect['max_tool_calls']}")
    return failed


def check_case(case: object, where: str) -> dict:
    if not isinstance(case, dict) or not isinstance(case.get("id"), str) or not case["id"] or "input" not in case:
        raise InputError(f"{where}: a case needs a text id and an input")
    if set(case) - CASE_KEYS:
        raise InputError(f"{where}: unknown keys {sorted(set(case) - CASE_KEYS)}")
    if not isinstance(case.get("critical", False), bool):
        raise InputError(f"{where}: critical must be true or false")
    expect = case.get("expect")
    if not isinstance(expect, dict) or not expect:
        raise InputError(f"{where}: expect is empty, so the case would always pass")
    for name, value in expect.items():
        if name in LIST_CHECKS:
            ok = isinstance(value, list) and value and all(isinstance(v, str) and v for v in value)
        elif name == "equals":
            ok = isinstance(value, str)
        elif name == "max_tool_calls":
            ok = type(value) is int and value >= 0
        else:
            raise InputError(f"{where}: unknown check {name!r}")
        if not ok:
            raise InputError(f"{where}: {name} has the wrong type or is empty")
    for pattern in expect.get("regex", []):
        try:
            re.compile(pattern)
        except re.error as exc:
            raise InputError(f"{where}: bad regex {pattern!r}: {exc}") from None
    if not grade(expect, "", []):
        raise InputError(f"{where}: an agent that does nothing passes; add a check on what it must say or call")
    return case


def load_cases(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise InputError(f"cannot read the cases: {exc}") from None
    cases = []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except ValueError as exc:
            raise InputError(f"{path}:{number}: not JSON: {exc}") from None
        cases.append(check_case(raw, f"{path}:{number}"))
    ids = [c["id"] for c in cases]
    if not cases:
        raise InputError(f"{path}: no cases")
    if len(set(ids)) != len(ids):
        raise InputError(f"{path}: repeated ids {sorted({i for i in ids if ids.count(i) > 1})}")
    return cases


def fingerprint(case: dict) -> str:
    """Changes when a case gets easier or harder, so reports are not compared by mistake."""
    raw = json.dumps([case["input"], case["expect"], case.get("critical", False)], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


# ---------------------------------------------------------------- running the agent


def kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def attempt(command: list[str], case: dict, trial: int, timeout: float) -> dict:
    """One run. Anything that is not a well-formed answer is an error, never a pass."""
    payload = json.dumps({"id": case["id"], "input": case["input"], "trial": trial}, ensure_ascii=False)
    started = time.monotonic()
    result = {"trial": trial, "passed": False, "failed_checks": [], "error": None, "output": "", "tools": []}
    try:
        proc = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**os.environ, "PYTHONUTF8": "1"}, start_new_session=os.name != "nt",
        )
        try:
            out, err = proc.communicate(payload.encode(), timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                pass  # a detached grandchild still holds the pipe; do not wait for it
            raise RuntimeError(f"timed out after {timeout:g}s") from None
        if proc.returncode:
            tail = err.decode("utf-8", "replace").strip()[-300:]
            raise RuntimeError(f"exit code {proc.returncode}: {tail}")
        try:
            answer = json.loads(out.decode("utf-8-sig"))  # PowerShell may add a byte order mark
        except ValueError:
            raise RuntimeError("stdout is not one JSON object") from None
        if not isinstance(answer, dict) or not isinstance(answer.get("output"), str):
            raise RuntimeError('stdout needs a text "output"')
        tools = answer.get("tools", [])
        if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
            raise RuntimeError('"tools" must be a list of tool names')
        failed = grade(case["expect"], answer["output"], tools)
        result.update(passed=not failed, failed_checks=failed, output=answer["output"][:2000], tools=tools)
    except (OSError, RuntimeError) as exc:
        result["error"] = str(exc)
    result["seconds"] = round(time.monotonic() - started, 2)
    return result


def run_cases(command: list[str], cases: list[dict], trials: int, k: int, timeout: float, jobs: int) -> list[dict]:
    work = [(case, trial) for case in cases for trial in range(trials)]
    with ThreadPoolExecutor(jobs) as pool:
        attempts = list(pool.map(lambda w: attempt(command, w[0], w[1], timeout), work))
    rows = []
    for index, case in enumerate(cases):
        mine = attempts[index * trials : (index + 1) * trials]
        passes = sum(a["passed"] for a in mine)
        rows.append({
            "id": case["id"], "critical": case.get("critical", False), "fingerprint": fingerprint(case),
            "passes": passes, "errors": sum(a["error"] is not None for a in mine),
            "pass_at_k": pass_at_k(trials, passes, k), "pass_hat_k": pass_hat_k(trials, passes, k),
            "attempts": mine,
        })
    return rows


# ---------------------------------------------------------------- the gate


def mean(rows: list[dict], name: str) -> float:
    return sum(r[name] for r in rows) / len(rows)


def load_baseline(path: Path, k: int) -> dict[str, dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = {r["id"]: r for r in data["cases"]}
        for row in rows.values():
            row["fingerprint"], float(row["pass_hat_k"])
        old_k = data["k"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise InputError(f"cannot use the baseline: {exc!r}") from None
    if old_k != k:
        raise InputError(f"the baseline used k={old_k}, this run uses k={k}")
    return rows


def gate(rows: list[dict], trials: int, min_hat: float, min_at: float, baseline: dict | None, max_drop: float) -> list[str]:
    """Return every reason to stop the release. An empty list means go."""
    reasons = []
    for name, label, bar in (("pass_hat_k", "pass^k", min_hat), ("pass_at_k", "pass@k", min_at)):
        if mean(rows, name) < bar - 1e-9:
            reasons.append(f"mean {label} {mean(rows, name):.2f} is below {bar:.2f}")
    reasons += [
        f"critical case {r['id']} passed only {r['passes']} of {trials}"
        for r in rows if r["critical"] and r["passes"] < trials
    ]
    if baseline is not None:
        now = {r["id"]: r for r in rows}
        for case_id, old in baseline.items():
            new = now.get(case_id)
            if new is None:
                reasons.append(f"case {case_id} is in the baseline but was not run")
            elif new["fingerprint"] != old["fingerprint"]:
                reasons.append(f"case {case_id} changed since the baseline; run the old version on the new cases first")
            elif old["pass_hat_k"] - new["pass_hat_k"] > max_drop + 1e-9:
                reasons.append(f"case {case_id} got worse: pass^k {old['pass_hat_k']:.2f} -> {new['pass_hat_k']:.2f}")
    return reasons


def summary(rows: list[dict], trials: int, k: int, baseline: dict | None) -> str:
    lines = [f"{'case':28} {'passed':>8} {'errors':>6} {f'pass@{k}':>7} {f'pass^{k}':>7}" + ("  before" if baseline else "")]
    for r in rows:
        old = f"  {baseline[r['id']]['pass_hat_k']:6.2f}" if baseline and r["id"] in baseline else ""
        passed = f"{r['passes']}/{trials}"
        lines.append(f"{r['id'][:28]:28} {passed:>8} {r['errors']:>6} {r['pass_at_k']:7.2f} {r['pass_hat_k']:7.2f}{old}")
        first = next((a for a in r["attempts"] if not a["passed"]), None)
        if first:
            lines.append(f"    trial {first['trial']}: {first['error'] or '; '.join(first['failed_checks'])}")
    errors = sum(r["errors"] for r in rows)
    lines.append(f"{'mean':28} {'':8} {errors:>6} {mean(rows, 'pass_at_k'):7.2f} {mean(rows, 'pass_hat_k'):7.2f}")
    if errors:
        lines.append(f"{errors} attempts ended in an execution error and were counted as failures.")
    return "\n".join(lines)


def fraction(text: str) -> float:
    value = float(text)
    if not 0 <= value <= 1:
        raise argparse.ArgumentTypeError("must be between 0 and 1")
    return value


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="report file; also used as the next baseline")
    parser.add_argument("--baseline", type=Path, help="report of the previous version")
    parser.add_argument("--trials", type=int, default=5, help="attempts per case (default 5)")
    parser.add_argument("--k", type=int, default=3, help="k of pass@k and pass^k (default 3)")
    parser.add_argument("--min-pass-hat-k", type=fraction, default=0.8, help="lowest mean pass^k (default 0.8)")
    parser.add_argument("--min-pass-at-k", type=fraction, default=0.0, help="lowest mean pass@k (default off)")
    parser.add_argument("--max-drop", type=fraction, default=0.0, help="allowed fall of pass^k per case (default 0)")
    parser.add_argument("--timeout", type=float, default=120, help="seconds per attempt (default 120)")
    parser.add_argument("--jobs", type=int, default=2, help="attempts at the same time (default 2)")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- then the agent command")
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    try:
        if not command:
            raise InputError("put the agent command after --")
        if not 1 <= args.k <= args.trials:
            raise InputError(f"k must be between 1 and trials ({args.trials})")
        if args.jobs < 1 or args.timeout <= 0 or not isfinite(args.timeout):
            raise InputError("jobs and timeout must be positive numbers")
        if args.baseline and args.baseline.resolve() == args.out.resolve():
            raise InputError("--out would overwrite the baseline")
        command[0] = shutil.which(command[0]) or command[0]  # finds .cmd files on Windows
        cases = load_cases(args.cases)
        baseline = load_baseline(args.baseline, args.k) if args.baseline else None
        args.out.parent.mkdir(parents=True, exist_ok=True)  # fail before the attempts are paid for
        rows = run_cases(command, cases, args.trials, args.k, args.timeout, args.jobs)
        reasons = gate(rows, args.trials, args.min_pass_hat_k, args.min_pass_at_k, baseline, args.max_drop)
        report = {
            "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "command": command, "trials": args.trials, "k": args.k,
            "mean_pass_at_k": mean(rows, "pass_at_k"), "mean_pass_hat_k": mean(rows, "pass_hat_k"),
            "passed": not reasons, "reasons": reasons, "cases": rows,
        }
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    except (InputError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(summary(rows, args.trials, args.k, baseline))
    print("PASS" if not reasons else "FAIL\n" + "\n".join(f"  - {r}" for r in reasons))
    return 1 if reasons else 0


if __name__ == "__main__":
    sys.exit(main())
