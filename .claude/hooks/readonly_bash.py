"""
PreToolUse hook: let the reviewer agent run read-only shell commands and nothing
else. Exit 2 blocks the call.

An allowlist, and it fails closed: anything unrecognised, including an error in
here, is blocked. (Claude Code treats any other non-zero exit as "carry on".)
"""

import json
import shlex
import sys

READERS = {"cat", "head", "tail", "wc", "grep", "ls", "cut", "jq", "diff", "shasum"}
SUBCOMMANDS = {
    "git": {("diff",), ("log",), ("show",), ("status",), ("blame",), ("grep",),
            ("ls-files",), ("ls-tree",), ("rev-parse",), ("merge-base",),
            ("cat-file",)},
    "gh": {(a, b) for a in ("run", "issue", "release", "workflow", "pr")
           for b in ("list", "view")},
    "python3": {("-m", "unittest")},
}
# git options that write a file or start a program
BAD_OPTIONS = ("--output", "--ext-diff", "--textconv", "--open-files-in-pager", "-O")


def why_blocked(command):
    """None if the command only reads, else the reason it is refused."""
    # Things the shell expands after we have looked: refuse rather than emulate.
    for bad in ("$", "`", "{", "\n", "\r"):
        if bad in command:
            return f"{bad!r} is not allowed"
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    segments = [[]]
    for tok in lex:
        if tok == "|":
            segments.append([])
        elif tok and set(tok) <= set("();<>|&"):
            return f"{tok!r} is not allowed; only plain pipes are"
        else:
            segments[-1].append(tok)
    for argv in segments:
        if not argv:
            return "empty command"
        name, args = argv[0], argv[1:]
        if name in READERS:
            continue
        if not any(tuple(args[:len(s)]) == s for s in SUBCOMMANDS.get(name, ())):
            return f"{' '.join(argv[:3])!r} is not on the read-only list"
        if name == "git" and any(a.startswith(BAD_OPTIONS) for a in args):
            return "that git option can write a file or run a program"
    return None


def main():
    try:
        reason = why_blocked(json.load(sys.stdin)["tool_input"]["command"])
    except Exception as e:                      # noqa: BLE001 - fail closed
        reason = f"could not check the command ({type(e).__name__}: {e})"
    if reason:
        print(f"Blocked, reviewer is read-only: {reason}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
