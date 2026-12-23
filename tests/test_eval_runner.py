import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
RUNNER = ROOT / "skills" / "agent-eval" / "scripts" / "eval_runner.py"
sys.path.insert(0, str(RUNNER.parent))
import eval_runner as er  # noqa: E402

# A fake agent: the case input says what to do on each trial.
AGENT = """
import json, subprocess, sys, time
case = json.load(sys.stdin)
plan = case["input"]
step = plan[case["trial"] % len(plan)]
if step == "version": step = open("version.txt").read()
if step == "crash": sys.exit("boom")
if step == "garbage": print("not json"); sys.exit()
if step == "mark": open("ran.txt", "w").close()
if step == "bom": sys.stdout.buffer.write(b"\\xef\\xbb\\xbf" + json.dumps({"output": "good"}).encode()); sys.exit()
if step == "hang": subprocess.run([sys.executable, "-c", "import time; time.sleep(4); open('leaked.txt', 'w'); time.sleep(60)"])
print(json.dumps({"output": step, "tools": ["search", "refund"] if step == "good" else []}))
"""
GOOD = {"contains": ["good"]}


class Metrics(unittest.TestCase):
    def test_known_values(self):
        self.assertAlmostEqual(er.pass_at_k(5, 2, 2), 0.7)
        self.assertAlmostEqual(er.pass_hat_k(5, 2, 2), 0.1)
        self.assertEqual((er.pass_at_k(5, 0, 3), er.pass_hat_k(5, 5, 3)), (0, 1))


class Grading(unittest.TestCase):
    def test_every_check_can_fail_and_pass(self):
        ok = ("Refund done for A1", ["search", "refund"])
        table = {
            "equals": ("Refund done for A1", "other"), "contains": (["refund DONE"], ["cancelled"]),
            "not_contains": (["sorry"], ["a1"]), "regex": ([r"A\d"], [r"B\d"]),
            "tools_called": (["refund"], ["mail"]), "tools_not_called": (["mail"], ["refund"]),
            "tools_order": (["search", "refund"], ["refund", "search"]), "max_tool_calls": (2, 1),
        }
        for name, (passes, fails) in table.items():
            with self.subTest(name):
                self.assertEqual(er.grade({name: passes}, *ok), [])
                self.assertEqual(len(er.grade({name: fails}, *ok)), 1)


class Cases(unittest.TestCase):
    def test_bad_cases_are_refused(self):
        bad = {
            "empty expect": {"id": "a", "input": 1, "expect": {}},
            "typo in check": {"id": "a", "input": 1, "expect": {"contain": ["x"]}},
            "typo in key": {"id": "a", "input": 1, "expect": GOOD, "critcal": True},
            "string instead of list": {"id": "a", "input": 1, "expect": {"contains": "x"}},
            "do-nothing agent passes": {"id": "a", "input": 1, "expect": {"tools_not_called": ["refund"]}},
            "bad regex": {"id": "a", "input": 1, "expect": {"regex": ["("]}},
            "no input": {"id": "a", "expect": GOOD},
        }
        for name, case in bad.items():
            with self.subTest(name), self.assertRaises(er.InputError):
                er.check_case(case, "here")


class CommandLine(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "agent.py").write_text(AGENT, encoding="utf-8")

    def run_eval(self, plans, *options, out="report.json", extra=None):
        cases = [{"id": i, "input": p, "expect": GOOD, **(extra or {})} for i, p in plans.items()]
        (self.dir / "cases.jsonl").write_text("\n".join(map(json.dumps, cases)), encoding="utf-8")
        cmd = [sys.executable, str(RUNNER), "--cases", "cases.jsonl", "--out", out, "--jobs", "4", *options]
        done = subprocess.run([*cmd, "--", sys.executable, "agent.py"], cwd=self.dir, capture_output=True, text=True, encoding="utf-8")
        report = self.dir / out
        return done, json.loads(report.read_text(encoding="utf-8")) if report.exists() else None

    def test_all_good_exits_zero(self):
        done, report = self.run_eval({"a": ["good"]})
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(report["mean_pass_hat_k"], 1)

    def test_errors_never_count_as_passes(self):
        done, report = self.run_eval({"a": ["good", "crash", "garbage"]}, "--trials", "3", "--k", "3")
        row = report["cases"][0]
        self.assertEqual((row["passes"], row["errors"], row["pass_hat_k"], done.returncode), (1, 2, 0, 1))
        self.assertIn("counted as failures", done.stdout)

    def test_answer_may_start_with_a_byte_order_mark(self):
        done, report = self.run_eval({"a": ["bom"]})
        self.assertEqual((done.returncode, report["cases"][0]["errors"]), (0, 0), done.stdout)

    def test_report_folder_is_ready_before_the_agent_runs(self):
        done, report = self.run_eval({"a": ["good"]}, out="new/deep/run1.json")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(report["passed"])
        (self.dir / "보고서").touch()
        with mock.patch.dict(os.environ, PYTHONIOENCODING="cp949"):
            done, _ = self.run_eval({"a": ["mark"]}, out="보고서/run1.json")
        self.assertEqual(done.returncode, 2)
        self.assertIn("보고서", done.stderr)
        self.assertFalse((self.dir / "ran.txt").exists(), "attempts were spent on a report that cannot be saved")

    def test_timeout_kills_the_whole_tree(self):
        started = time.monotonic()
        done, report = self.run_eval({"a": ["hang"]}, "--trials", "1", "--k", "1", "--timeout", "1")
        self.assertLess(time.monotonic() - started, 25)
        time.sleep(max(0, 5 - (time.monotonic() - started)))
        self.assertFalse((self.dir / "leaked.txt").exists(), "a child process outlived the timeout")
        self.assertIn("timed out", report["cases"][0]["attempts"][0]["error"])
        self.assertEqual(done.returncode, 1)

    def test_missing_program_is_an_error_not_a_pass(self):
        (self.dir / "cases.jsonl").write_text(json.dumps({"id": "a", "input": 1, "expect": GOOD}), encoding="utf-8")
        cmd = [sys.executable, str(RUNNER), "--cases", "cases.jsonl", "--out", "r.json", "--", "no-such-program"]
        done = subprocess.run(cmd, cwd=self.dir, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(done.returncode, 1)
        self.assertIn("5 attempts ended in an execution error", done.stdout)

    def test_flaky_case_passes_at_k_but_not_hat_k(self):
        done, report = self.run_eval({"a": ["good", "bad", "good", "good", "good"]})
        self.assertEqual(report["mean_pass_at_k"], 1)
        self.assertAlmostEqual(report["mean_pass_hat_k"], 0.4)
        self.assertEqual(done.returncode, 1)
        done, _ = self.run_eval({"a": ["good", "bad", "good", "good", "good"]}, "--min-pass-hat-k", "0.4")
        self.assertEqual(done.returncode, 0, done.stdout)

    def test_critical_case_must_pass_every_time(self):
        done, _ = self.run_eval({"a": ["good", "bad"]}, "--min-pass-hat-k", "0", extra={"critical": True})
        self.assertEqual(done.returncode, 1)
        self.assertIn("critical case a", done.stdout)

    def test_baseline_catches_a_regression_the_mean_hides(self):
        plans = {**{str(i): ["good"] for i in range(9)}, "x": ["version"]}
        (self.dir / "version.txt").write_text("good")
        self.run_eval(plans, "--trials", "3", out="old.json")
        (self.dir / "version.txt").write_text("bad")
        done, report = self.run_eval(plans, "--trials", "3", "--baseline", "old.json")
        self.assertGreaterEqual(report["mean_pass_hat_k"], 0.8)
        self.assertEqual(done.returncode, 1)
        self.assertIn("case x got worse", done.stdout)

    def test_removing_or_changing_a_case_does_not_hide_it(self):
        self.run_eval({"a": ["good"], "b": ["good"]}, out="old.json")
        done, _ = self.run_eval({"a": ["good", "good"]}, "--baseline", "old.json")
        self.assertEqual(done.returncode, 1)
        self.assertIn("case b is in the baseline but was not run", done.stdout)
        self.assertIn("case a changed since the baseline", done.stdout)

    def test_unusable_input_exits_two(self):
        plan = {"a": ["good"]}
        self.run_eval(plan, out="old.json")
        self.assertEqual(self.run_eval(plan, "--k", "9")[0].returncode, 2)
        for seconds in ("nan", "inf", "0"):
            done, _ = self.run_eval(plan, "--timeout", seconds)
            self.assertEqual((done.returncode, done.stderr.count("Traceback")), (2, 0), seconds)
        self.assertEqual(self.run_eval(plan, "--k", "2", "--baseline", "old.json")[0].returncode, 2)
        self.assertEqual(self.run_eval(plan, "--baseline", "report.json")[0].returncode, 2)
        self.assertEqual(self.run_eval(plan, "--baseline", "missing.json")[0].returncode, 2)


if __name__ == "__main__":
    unittest.main()
