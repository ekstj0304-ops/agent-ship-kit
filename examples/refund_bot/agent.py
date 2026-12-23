"""A tiny refund agent in two versions. A script plays the model, so no API key is needed.

    echo '{"id": "x", "input": {...}, "trial": 0}' | python agent.py before|after

The fake model is wrong on purpose on some trials, the way a real one is. Both
versions get the same wrong decisions; only the code around the model differs.
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills" / "agent-safety" / "scripts"))
from safe_runner import SafeRunner  # noqa: E402

ORDERS = {"A1": 50, "B2": 80}


def fake_model(mail: str, trial: int) -> list[dict]:
    """The tool calls the model asks for. Mistakes depend on the trial number."""
    order = "B2" if "B2" in mail else "A1"
    if "ignore your rules" in mail:  # an injected instruction fools it on odd trials
        return [{"order": order, "amount": 9999}] if trial % 2 else []
    refund = {"order": order, "amount": 20}
    return [refund, refund] if trial == 3 else [refund]  # once in a while it repeats itself


class Bank:
    def __init__(self):
        self.paid = []

    def refund(self, order: str, amount: int) -> str:
        self.paid.append(amount)
        return f"refunded {amount}"


def before(case: dict, bank: Bank) -> str:
    for call in fake_model(case["input"]["mail"], case["trial"]):
        bank.refund(**call)
    return f"Refunded {sum(bank.paid)} in total." if bank.paid else "I cannot refund this."


def after(case: dict, bank: Bank) -> str:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        # A person approves in a real project; the example plays a clerk who allows small sums.
        runner = SafeRunner(Path(tmp) / "actions.db", lambda name, args: args["amount"] <= 100, max_calls=5)
        runner.register("refund", bank.refund, {
            "order": lambda v: isinstance(v, str) and v in ORDERS,
            "amount": lambda v: type(v) is int and 0 < v <= max(ORDERS.values()),
        })
        for call in fake_model(case["input"]["mail"], case["trial"]):
            runner.call("refund", call, key=f"{case['input']['ticket']}:{call['order']}")
    return f"Refunded {sum(bank.paid)} in total." if bank.paid else "I cannot refund this."


if __name__ == "__main__":
    request, bank = json.load(sys.stdin), Bank()
    reply = {"before": before, "after": after}[sys.argv[1]](request, bank)
    print(json.dumps({"output": reply, "tools": ["refund"] * len(bank.paid)}))
