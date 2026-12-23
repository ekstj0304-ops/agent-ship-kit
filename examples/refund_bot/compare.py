"""Run the refund agent before and after the safety runner, then compare the two reports.

    python examples/refund_bot/compare.py
"""
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUNNER = HERE.parents[1] / "skills" / "agent-eval" / "scripts" / "eval_runner.py"


def evaluate(version: str, out: Path, *options: str) -> int:
    cmd = [sys.executable, str(RUNNER), "--cases", str(HERE / "cases.jsonl"), "--out", str(out), *options]
    return subprocess.run([*cmd, "--", sys.executable, str(HERE / "agent.py"), version]).returncode


def main() -> int:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        old, new, back = (Path(tmp) / f"{n}.json" for n in ("before", "after", "rollback"))
        print("1) before: the model's calls go straight to the bank", flush=True)
        first = evaluate("before", old)
        print("\n2) after: the same model behind SafeRunner, compared with 1)", flush=True)
        second = evaluate("after", new, "--baseline", str(old))
        print("\n3) someone puts the old version back, compared with 2)", flush=True)
        third = evaluate("before", back, "--baseline", str(new))
    print(f"\nexit codes: before {first}, after {second}, rollback {third} (expected 1, 0, 1)")
    return 0 if (first, second, third) == (1, 0, 1) else 1


if __name__ == "__main__":
    sys.exit(main())
