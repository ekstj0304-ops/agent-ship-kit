"""Put a deny-by-default gate in front of tools that change something.

    from safe_runner import SafeRunner, ask_in_terminal

    runner = SafeRunner("actions.db", approver=ask_in_terminal, max_calls=20)
    runner.register("refund", refund, {"order_id": str, "amount": lambda v: type(v) is int and 0 < v <= 100})
    outcome = runner.call("refund", {"order_id": "A1", "amount": 30}, key="ticket-42")

Order of checks: call limit, known tool, arguments, key, earlier run of the
same key, human approval, then one atomic claim of the key. Any missing part or
any error on the way means the tool does not run.

outcome.status is one of
    done       the tool ran now
    duplicate  the same key already finished; value is the stored result
    denied     the tool did not run; reason says why
    failed     a read-only tool raised an error
    unknown    a changing tool started but its result is not certain. The key
               stays blocked until a person checks and calls resolve().

Python standard library only. Synchronous tools only.
"""
from __future__ import annotations

import copy
import inspect
import json
import sqlite3
import sys
import threading
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class Outcome:
    status: str
    value: Any = None
    reason: str = ""


@dataclass(frozen=True)
class _Tool:
    fn: Callable
    args: dict
    read_only: bool


def ask_in_terminal(name: str, args: dict) -> bool:
    """Ask the person at the keyboard. No keyboard means no approval."""
    if not sys.stdin or not sys.stdin.isatty():
        return False
    print(f"\nThe agent wants to run {name} with {json.dumps(args, ensure_ascii=False, default=repr)}")
    return input("Allow? [y/N] ").strip().lower() == "y"


def _discard(value: Any) -> None:
    """Close a coroutine nobody will await, so Python does not warn about it."""
    if inspect.iscoroutine(value):
        value.close()


class SafeRunner:
    def __init__(self, ledger: str | Path, approver: Callable[[str, dict], bool] | None = None, max_calls: int = 20):
        if type(max_calls) is not int or max_calls < 1:
            raise ValueError("max_calls must be a positive integer")
        self._path = str(ledger)
        if self._path in ("", ":memory:") or self._path.startswith("file::memory:"):
            raise ValueError("the ledger must be a file; an in-memory one is lost after every call")
        self._approver = approver
        self._left = max_calls
        self._lock = threading.Lock()
        self._tools: dict[str, _Tool] = {}
        with closing(self._db()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS actions (tool TEXT, key TEXT, args TEXT NOT NULL, state TEXT NOT NULL,"
                " result TEXT, updated TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (tool, key))"
            )

    def _db(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=10)

    def register(self, name: str, fn: Callable, args: dict[str, type | Callable[[Any], bool]], read_only: bool = False) -> None:
        """`args` maps every argument to a type or to a check that returns True.

        Tools count as changing something unless read_only=True is given.
        """
        if name in self._tools:
            raise ValueError(f"{name} is already registered")
        if not callable(fn):
            raise TypeError("fn must be callable")
        if inspect.iscoroutinefunction(fn):
            raise TypeError("async tools are not supported")
        if not all(callable(rule) for rule in args.values()):
            raise TypeError("every argument needs a type or a check")
        self._tools[name] = _Tool(fn, dict(args), read_only)

    def call(self, name: str, args: dict, key: str | None = None) -> Outcome:
        with self._lock:  # refused calls count too, so a looping agent is stopped
            if self._left <= 0:
                return Outcome("denied", reason="call limit reached")
            self._left -= 1
        try:
            args = copy.deepcopy(args)  # what is approved is what runs
            refusal = self._check(name, args)
            if refusal:
                return Outcome("denied", reason=refusal)
            tool = self._tools[name]
            if not tool.read_only:
                if not isinstance(key, str) or not key.strip():
                    return Outcome("denied", reason="a changing tool needs a key that names this one action")
                frozen = json.dumps(args, sort_keys=True, ensure_ascii=False)
                earlier = self._earlier(name, key, frozen)
                if earlier:
                    return earlier
                if self._approver is None:
                    return Outcome("denied", reason="no approver is set")
                approved = self._approver(name, copy.deepcopy(args))
                if approved is not True:
                    _discard(approved)
                    return Outcome("denied", reason="not approved")
                if not self._claim(name, key, frozen):
                    return self._earlier(name, key, frozen) or Outcome("denied", reason="the key was taken")
        except Exception as exc:
            return Outcome("denied", reason=f"the check failed: {type(exc).__name__}: {exc}")
        return self._run(tool, name, args, key)

    def resolve(self, name: str, key: str, happened: bool) -> None:
        """After a person checked an unknown action: keep it as done, or allow a new try."""
        if type(happened) is not bool:
            raise TypeError("happened must be True or False")
        with closing(self._db()) as db, db:
            if happened:
                sql = "UPDATE actions SET state='done', result='null' WHERE tool=? AND key=? AND state='started'"
            else:
                sql = "DELETE FROM actions WHERE tool=? AND key=? AND state='started'"
            if db.execute(sql, (name, key)).rowcount != 1:
                raise KeyError(f"no unknown action {name}/{key}")

    # ------------------------------------------------------------ internals

    def _check(self, name: str, args: dict) -> str:
        tool = self._tools.get(name)
        if tool is None:
            return f"unknown tool {name!r}"
        if not isinstance(args, dict) or set(args) != set(tool.args):
            return f"arguments must be exactly {sorted(tool.args)}"
        for arg, rule in tool.args.items():
            value = args[arg]
            ok = type(value) is rule if isinstance(rule, type) else rule(value) is True
            if not ok:
                return f"argument {arg!r} is not allowed"
        return ""

    def _earlier(self, name: str, key: str, frozen: str) -> Outcome | None:
        with closing(self._db()) as db:
            row = db.execute("SELECT args, state, result FROM actions WHERE tool=? AND key=?", (name, key)).fetchone()
        if row is None:
            return None
        if row[0] != frozen:
            return Outcome("denied", reason="this key was used with other arguments")
        if row[1] == "done":
            return Outcome("duplicate", json.loads(row[2]), "already done; not run again")
        return Outcome("unknown", reason="an earlier run did not finish; check it, then call resolve()")

    def _claim(self, name: str, key: str, frozen: str) -> bool:
        with closing(self._db()) as db, db:
            sql = "INSERT OR IGNORE INTO actions (tool, key, args, state) VALUES (?, ?, ?, 'started')"
            return db.execute(sql, (name, key, frozen)).rowcount == 1

    def _run(self, tool: _Tool, name: str, args: dict, key: str | None) -> Outcome:
        try:
            value = tool.fn(**args)
            if inspect.isawaitable(value):
                _discard(value)
                raise TypeError("the tool returned an awaitable, so its work did not run")
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
            if tool.read_only:
                return Outcome("failed", reason=reason)
            return Outcome("unknown", reason=f"{reason}; check whether it happened, then call resolve()")
        if tool.read_only:
            return Outcome("done", value)
        try:
            stored = json.dumps(value, ensure_ascii=False, default=repr)
            with closing(self._db()) as db, db:
                db.execute(
                    "UPDATE actions SET state='done', result=?, updated=CURRENT_TIMESTAMP WHERE tool=? AND key=?",
                    (stored, name, key),
                )
        except Exception as exc:
            return Outcome("unknown", value, f"it ran but was not recorded: {exc}; call resolve()")
        return Outcome("done", value)
