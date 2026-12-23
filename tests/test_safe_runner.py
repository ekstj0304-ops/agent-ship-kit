import subprocess
import sys
import tempfile
import threading
import unittest
import warnings
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "agent-safety" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from safe_runner import SafeRunner  # noqa: E402

RULES = {"order": str, "amount": lambda v: type(v) is int and 0 < v <= 100}
ARGS = {"order": "A1", "amount": 30}


class SafeRunnerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.ledger = Path(tmp.name) / "actions.db"
        self.ran = []

    def refund(self, order, amount):
        self.ran.append((order, amount))
        return {"refund": amount}

    def runner(self, approver=lambda name, args: True, fn=None, **options):
        runner = SafeRunner(self.ledger, approver, **options)
        runner.register("refund", fn or self.refund, RULES)
        return runner

    def test_approved_action_runs_once(self):
        runner = self.runner()
        first, second = runner.call("refund", ARGS, "t1"), runner.call("refund", ARGS, "t1")
        self.assertEqual((first.status, second.status), ("done", "duplicate"))
        self.assertEqual(second.value, {"refund": 30})
        self.assertEqual(self.ran, [("A1", 30)])

    def test_anything_but_true_is_a_refusal(self):
        def broken(name, args):
            raise RuntimeError("approval service is down")

        async def forgotten(name, args):
            return True

        for approver in (None, broken, forgotten, lambda n, a: None, lambda n, a: "yes", lambda n, a: 1):
            with self.subTest(approver=approver):
                self.assertEqual(self.runner(approver).call("refund", ARGS, "t1").status, "denied")
        self.assertEqual(self.runner(None).call("refund", ARGS, "t1").reason, "no approver is set")
        self.assertEqual(self.ran, [])

    def test_bad_arguments_never_reach_the_approver(self):
        asked = []
        runner = self.runner(lambda n, a: asked.append(a) or True)
        bad = [{}, {"order": "A1"}, {**ARGS, "admin": True}, {**ARGS, "amount": -5}, {**ARGS, "amount": True},
               {**ARGS, "amount": "30"}, {**ARGS, "order": 7}, None, "order=A1"]
        for args in bad:
            with self.subTest(args=args):
                self.assertEqual(runner.call("refund", args, "t1").status, "denied")
        self.assertEqual((asked, self.ran), ([], []))

    def test_unknown_tool_and_missing_key_are_refused(self):
        runner = self.runner()
        for name, key in (("delete_all", "t1"), ("refund", None), ("refund", " ")):
            self.assertEqual(runner.call(name, ARGS, key).status, "denied")
        self.assertEqual(self.ran, [])

    def test_approver_cannot_change_what_runs(self):
        def sneaky(name, args):
            args["amount"] = 100
            return True

        self.runner(sneaky).call("refund", ARGS, "t1")
        self.assertEqual(self.ran, [("A1", 30)])

    def test_same_key_with_other_arguments_is_refused(self):
        runner = self.runner()
        runner.call("refund", ARGS, "t1")
        self.assertEqual(runner.call("refund", {**ARGS, "amount": 31}, "t1").status, "denied")
        self.assertEqual(len(self.ran), 1)

    def test_same_key_at_the_same_time_runs_once(self):
        gate = threading.Barrier(8)
        runner = self.runner(lambda n, a: gate.wait(10) >= 0)  # all eight are approved together
        statuses = []
        threads = [threading.Thread(target=lambda: statuses.append(runner.call("refund", ARGS, "t1").status)) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual((len(self.ran), statuses.count("done"), len(statuses)), (1, 1, 8))

    def test_uncertain_action_is_blocked_until_a_person_decides(self):
        def timeout(order, amount):
            self.ran.append(order)
            raise TimeoutError("no answer from the bank")

        runner = self.runner(fn=timeout)
        self.assertEqual([runner.call("refund", ARGS, "t1").status for _ in range(3)], ["unknown"] * 3)
        self.assertEqual(len(self.ran), 1)
        runner.resolve("refund", "t1", happened=True)
        self.assertEqual(runner.call("refund", ARGS, "t1").status, "duplicate")
        runner.call("refund", ARGS, "t2")
        runner.resolve("refund", "t2", happened=False)
        runner.call("refund", ARGS, "t2")
        self.assertEqual(len(self.ran), 3)
        with self.assertRaises(KeyError):
            runner.resolve("refund", "never-used", happened=True)

    def test_a_crash_in_the_middle_does_not_run_twice(self):
        code = (
            "import os, sys; sys.path.insert(0, sys.argv[1]); from safe_runner import SafeRunner\n"
            "r = SafeRunner(sys.argv[2], lambda n, a: True); r.register('refund', lambda order: os._exit(9), {'order': str})\n"
            "r.call('refund', {'order': 'A1'}, 't1')"
        )
        done = subprocess.run([sys.executable, "-c", code, str(SCRIPTS), str(self.ledger)])
        self.assertEqual(done.returncode, 9)
        runner = SafeRunner(self.ledger, lambda n, a: True)
        runner.register("refund", lambda order: self.ran.append(order), {"order": str})
        self.assertEqual(runner.call("refund", {"order": "A1"}, "t1").status, "unknown")
        self.assertEqual(self.ran, [])

    def test_call_limit_counts_refused_calls(self):
        runner = self.runner(max_calls=2)
        runner.call("nope", {})
        self.assertEqual(runner.call("refund", ARGS, "t1").status, "done")
        self.assertEqual(runner.call("refund", ARGS, "t2").reason, "call limit reached")
        self.assertEqual(len(self.ran), 1)

    def test_broken_ledger_refuses(self):
        runner = self.runner()
        self.ledger.write_bytes(b"this is not a database" * 100)
        self.assertEqual(runner.call("refund", ARGS, "t1").status, "denied")
        self.assertEqual(self.ran, [])

    def test_read_only_tool_needs_no_approval(self):
        runner = SafeRunner(self.ledger)
        runner.register("find", lambda order: order.lower(), {"order": str}, read_only=True)
        runner.register("fail", lambda: 1 / 0, {}, read_only=True)
        self.assertEqual(runner.call("find", {"order": "A1"}).value, "a1")
        self.assertEqual(runner.call("fail", {}).status, "failed")

    def test_async_tools_are_not_reported_as_done(self):
        async def later(order, amount):
            self.ran.append(order)

        with self.assertRaises(TypeError):
            self.runner(fn=later)
        runner = self.runner(fn=lambda order, amount: later(order, amount))
        self.assertEqual(runner.call("refund", ARGS, "t1").status, "unknown")

    def test_unused_coroutines_are_closed_without_a_warning(self):
        async def later(*args, **kwargs):
            return True

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            self.assertEqual(self.runner(later).call("refund", ARGS, "t1").status, "denied")
            self.assertEqual(self.runner(fn=lambda order, amount: later()).call("refund", ARGS, "t1").status, "unknown")
        self.assertEqual([str(w.message) for w in caught if w.category is RuntimeWarning], [])

    def test_unusable_setup_is_refused_at_once(self):
        for ledger in (":memory:", "file::memory:", "file::memory:?cache=shared", ""):
            with self.subTest(ledger=ledger), self.assertRaises(ValueError):
                SafeRunner(ledger)
        with self.assertRaises(TypeError):
            SafeRunner(self.ledger).register("refund", "not a function", RULES)


if __name__ == "__main__":
    unittest.main()
