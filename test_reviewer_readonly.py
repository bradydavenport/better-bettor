"""
test_reviewer_readonly.py — the reviewer agent really is read-only.

Runs the hook command written in reviewer.md, through a shell, the way Claude Code
does: JSON on stdin, exit 2 blocks. Unhooking the agent therefore fails these too.
"""

import json
import os
import re
import subprocess
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent
AGENT = yaml.safe_load(
    (REPO / ".claude/agents/reviewer.md").read_text().split("---\n")[1])


def run(tool, stdin, **env):
    """Exit status of the hook reviewer.md attaches to `tool`; 0 if none is."""
    for entry in (AGENT.get("hooks") or {}).get("PreToolUse", []):
        if re.fullmatch(entry["matcher"], tool):
            return subprocess.run(
                ["/bin/sh", "-c", entry["hooks"][0]["command"]], input=stdin,
                capture_output=True, text=True,
                env={**os.environ, "CLAUDE_PROJECT_DIR": str(REPO), **env}).returncode
    return 0


def hook(tool, **tool_input):
    return run(tool, json.dumps({"tool_name": tool, "tool_input": tool_input}))


class TestReviewerIsReadOnly(unittest.TestCase):

    def test_it_has_no_tool_the_hook_does_not_cover(self):
        tools = re.split(r",\s*", AGENT["tools"])
        self.assertIn("Bash", tools)
        for t in tools:
            self.assertEqual(run(t, "not json"), 2, f"{t} is not hooked")
        self.assertFalse({"Write", "Edit", "NotebookEdit", "Agent"} & set(tools))

    def test_reading_is_allowed(self):
        for c in ("git diff main...HEAD", "git log --oneline -5 | head -3",
                  "gh run view 123 --log | grep -E 'ledger|error'",
                  "python3 -m unittest test_db 2>&1 | tail -5", "cat CLAUDE.md",
                  "cat .env.example", "git grep -n -i cron", "gh secret list",
                  "git grep -E 'pull.*[0-9]{2}'", "git show HEAD~1 -- '*.yml'",
                  "grep -n -i cron README.md"):
            with self.subTest(c):
                self.assertEqual(hook("Bash", command=c), 0)
        self.assertEqual(hook("Read", file_path=str(REPO / "README.md")), 0)
        self.assertEqual(hook("Grep", pattern="os.environ", path="."), 0)

    def test_everything_else_is_blocked(self):
        for c in ("rm -rf data", "git push", "git commit -m x", "git checkout main",
                  "git -c alias.diff='!touch x' diff", "gh workflow run x.yml",
                  "gh api -X DELETE x", "gh release delete t", "gh secret set X",
                  "python3 -c 'open(1)'", "sed -i s/a/b/ x", "X=1 git push",
                  "git diff > x", "git diff >> x", "git diff; rm x",
                  "git diff && rm x", "git diff & rm x", "git diff | tee x",
                  "git diff || rm x", "git diff\nrm x", "cat `rm x`",
                  "cat $(rm x)", 'cat "$(rm x)"', "cat <(rm x)",
                  "git diff 2> x", "git diff >& x", "git diff 2>&1 > x",
                  "git diff --output=x", "git diff '--output=x'",
                  "git diff --output x", "git diff $'--output=x'",
                  "git diff {--output=x,y}", "git diff a#b --output=x",
                  # spellings of the option that makes git grep run a program
                  "git grep -Orm x", "git grep -iOrm x", "git grep --open=rm x", "git grep --op=rm x",
                  "", "cat 'unclosed"):
            with self.subTest(c):
                self.assertEqual(hook("Bash", command=c), 2)

    def test_credentials_are_off_limits(self):
        for c in ("cat .en?", "cat .e*", "cat .[e]nv", "cat .en'v'", "cat .e\\nv",
                  "cat 'a'.e*'b'", "cat .ENV", "diff -r . x", "git diff --no-index . x",
                  "cat .env", "cat ./.env", "grep KEY .env", "grep -rn KEY .",
                  "grep -nR KEY .", "grep --recursive KEY .",
                  "grep --directories=recurse KEY .",
                  "git grep --no-index KEY", "git grep --no-exclude-standard KEY"):
            with self.subTest(c):
                self.assertEqual(hook("Bash", command=c), 2)
        self.assertEqual(hook("Read", file_path=str(REPO / ".env")), 2)
        self.assertEqual(hook("Read", file_path=str(REPO / ".ENV")), 2)
        self.assertEqual(hook("Grep", pattern="KEY", path=".env"), 2)
        self.assertEqual(hook("Grep", pattern="KEY", path=".", glob=".env*"), 2)

    def test_it_fails_closed(self):
        for s in ("", "not json", "{}", '{"tool_name": "Bash", "tool_input": {}}'):
            with self.subTest(s):
                self.assertEqual(run("Bash", s), 2)
        ok = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git diff"}})
        self.assertEqual(run("Bash", ok), 0)
        self.assertEqual(run("Bash", ok, PATH="/nonexistent"), 2, "no python3")
        self.assertEqual(run("Bash", ok, CLAUDE_PROJECT_DIR="/nonexistent"), 2,
                         "no script")


if __name__ == "__main__":
    unittest.main(verbosity=2)
