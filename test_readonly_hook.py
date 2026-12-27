"""
test_readonly_hook.py — the reviewer agent really is read-only.

Runs the hook as Claude Code does: JSON on stdin, exit 2 blocks.
"""

import json
import subprocess
import sys
import unittest
from pathlib import Path

HOOK = Path(__file__).parent / ".claude" / "hooks" / "readonly_bash.py"


def run(stdin):
    return subprocess.run([sys.executable, str(HOOK)], input=stdin,
                          capture_output=True, text=True).returncode


def hook(command):
    return run(json.dumps({"tool_name": "Bash", "tool_input": {"command": command}}))


class TestReadonlyHook(unittest.TestCase):

    def test_reading_is_allowed(self):
        for c in ("git diff main...HEAD", "git log --oneline -5 | head -3",
                  "gh run view 123 --log | grep -E 'ledger|error'",
                  "python3 -m unittest test_db", "cat CLAUDE.md"):
            with self.subTest(c):
                self.assertEqual(hook(c), 0)

    def test_everything_else_is_blocked(self):
        for c in ("rm -rf data", "git push", "git commit -m x", "git checkout main",
                  "git -c alias.diff='!touch x' diff", "gh workflow run x.yml",
                  "gh api -X DELETE x", "gh release delete t", "gh secret set X",
                  "python3 -c 'open(1)'", "sed -i s/a/b/ x", "X=1 git push",
                  "git diff > x", "git diff >> x", "git diff; rm x",
                  "git diff && rm x", "git diff & rm x", "git diff | tee x",
                  "git diff || rm x", "git diff\nrm x", "cat `rm x`",
                  "cat $(rm x)", 'cat "$(rm x)"', "cat <(rm x)",
                  "git diff --output=x", "git diff '--output=x'",
                  "git diff $'--output=x'", "git diff {--output=x,y}",
                  "git diff a#b --output=x", "git grep -Orm x", "", "cat 'unclosed"):
            with self.subTest(c):
                self.assertEqual(hook(c), 2)

    def test_malformed_input_fails_closed(self):
        for s in ("", "not json", "{}", '{"tool_input": {}}'):
            with self.subTest(s):
                self.assertEqual(run(s), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
