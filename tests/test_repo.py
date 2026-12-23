"""Checks that the documents match the code they describe."""
import json
import os
import re
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "skills" / skill / "scripts") for skill in ("agent-eval", "agent-safety")]
import eval_runner  # noqa: E402

SKILLS = sorted((ROOT / "skills").glob("*/SKILL.md"))
TEMPLATES = sorted((ROOT / "templates").glob("*.md"))


class Skills(unittest.TestCase):
    def test_structure(self):
        self.assertEqual(len(SKILLS), 3)
        for path in SKILLS:
            text = path.read_text(encoding="utf-8")
            with self.subTest(path.parent.name):
                name, description = re.match(r"---\nname: (.+)\ndescription: (.+)\n---\n", text).groups()
                self.assertEqual(name, path.parent.name)
                self.assertLessEqual(len(description), 1024)
                for heading in ("## 선택표", "## 절차", "## 실패와 대처", "## 한계"):
                    self.assertIn(heading, text)
                steps = re.split(r"\n(?=\d\. \*\*)", text.split("## 절차")[1].split("\n## ")[0])[1:]
                self.assertGreaterEqual(len(steps), 5)
                for step in steps:
                    self.assertIn("완료 기준:", step)
                for linked in re.findall(r"\$\{CLAUDE_SKILL_DIR\}/([\w/.-]+)", text):
                    self.assertTrue((path.parent / linked).is_file(), linked)

    def test_eval_skill_lists_the_real_checks_and_valid_cases(self):
        text = (ROOT / "skills" / "agent-eval" / "SKILL.md").read_text(encoding="utf-8")
        listed = re.search(r"쓸 수 있는 검사는 (.+?)다\.", text)[1]
        self.assertEqual(set(re.findall(r"`(\w+)`", listed)), {*eval_runner.LIST_CHECKS, "equals", "max_tool_calls"})
        for line in re.findall(r'^\s*(\{"id".+\})$', text, re.MULTILINE):
            eval_runner.check_case(json.loads(line), "SKILL.md")

    def test_stop_file_in_the_safety_skill_blocks_before_and_during_approval(self):
        text = (ROOT / "skills" / "agent-safety" / "SKILL.md").read_text(encoding="utf-8")
        code = next(b for b in re.findall(r"```python\n(.*?)```", text, re.DOTALL) if "STOP" in b)
        asked, ran = [], []

        def ask(name, args):
            asked.append(args["n"])
            if args["n"] == 2:
                Path("STOP").touch()  # someone pulls the switch while the person is deciding
            return True

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp, mock.patch("safe_runner.ask_in_terminal", ask):
            home, names = os.getcwd(), {}
            os.chdir(tmp)
            try:
                exec(textwrap.dedent(code), names)
                names["runner"].register("send", lambda n: ran.append(n), {"n": int})
                statuses = [names["runner"].call("send", {"n": n}, f"k{n}").status for n in (1, 2, 3)]
            finally:
                os.chdir(home)
        self.assertEqual((statuses, asked, ran), (["done", "denied", "denied"], [1, 2], [1]))


class Documents(unittest.TestCase):
    def test_every_template_is_used_by_a_skill_and_the_readme(self):
        skills = "".join(path.read_text(encoding="utf-8") for path in SKILLS)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertEqual(len(TEMPLATES), 3)
        for path in TEMPLATES:
            self.assertIn(f"${{CLAUDE_SKILL_DIR}}/../../templates/{path.name}", skills)
            self.assertIn(f"](templates/{path.name})", readme)

    def test_relative_links_exist(self):
        for path in [*ROOT.glob("*.md"), *TEMPLATES, *SKILLS]:
            text = path.read_text(encoding="utf-8")
            for link in re.findall(r"\]\(([^)#]+)[^)]*\)", text) + re.findall(r'<img src="([^"]+)"', text):
                if "://" not in link:
                    self.assertTrue((path.parent / link).exists(), f"{path.name}: {link}")


if __name__ == "__main__":
    unittest.main()
