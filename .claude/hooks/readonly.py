"""
PreToolUse hook: let the reviewer agent read, and nothing else. Exit 2 blocks.

Shell commands go through an allowlist, and `.env` is off limits. It fails closed:
anything unrecognised, including an error in here, is blocked. Claude Code treats
any other non-zero exit as "carry on", so reviewer.md runs this with `|| exit 2` to
cover the script not starting at all.

This stops slips, not a determined attacker.
"""

import json
import re
import shlex
import sys

READERS = {"cat", "head", "tail", "wc", "grep", "ls", "cut", "jq", "shasum"}
SUBCOMMANDS = {
    "git": {("grep",), ("diff",), ("log",), ("show",), ("status",), ("blame",), ("ls-files",),
            ("ls-tree",), ("rev-parse",), ("merge-base",), ("cat-file",)},
    "gh": {(a, b) for a in ("run", "issue", "release", "workflow", "pr")
           for b in ("list", "view")} | {("pr", "diff"), ("pr", "checks"),
                                         ("secret", "list"), ("variable", "list")},
    "python3": {("-m", "unittest")},
}
# git options that write a file or start a program
BAD_GIT = re.compile(r"--(output(=|$)|ext-diff|textconv|no-i)")
# git grep: -O starts any program, bundled (-nO) or abbreviated (--op); the --no-
# options (--no-index, --no-exclude-standard) let it read ignored files like .env
BAD_GIT_GREP = re.compile(r"-[^-]*O|--(o|no-)")
ENV_FILE = re.compile(r"\.env(?!\.example)\b", re.I)   # macOS ignores case
QUOTED = re.compile(r"""'[^']*'|"(?:\\.|[^"\\])*"|\\.""", re.S)


def why_blocked(command):
    """None if the command only reads, else the reason it is refused."""
    # Things the shell expands after we have looked: refuse rather than emulate.
    for bad in ("$", "`", "\n", "\r"):
        if bad in command:
            return f"{bad!r} is not allowed"
    for bad in "{*?[":
        if bad in QUOTED.sub("", command):
            return f"unquoted {bad!r} is not allowed"
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    lex.commenters = ""
    toks, segments = list(lex), [[]]
    while toks:
        tok = toks.pop(0)
        if tok == "2" and toks[:2] == [">&", "1"]:
            del toks[:2]                        # 2>&1 only merges streams
        elif tok == "|":
            segments.append([])
        elif tok and set(tok) <= set("();<>|&"):
            return f"{tok!r} is not allowed; only pipes and 2>&1 are"
        else:
            segments[-1].append(tok)
    for argv in segments:
        if not argv:
            return "empty command"
        name, args = argv[0], argv[1:]
        if any(ENV_FILE.search(a) for a in args):
            return ".env holds live credentials"
        if name == "grep" and any(re.match(r"-[^-]*[rRd]|--(r|de|di)", a) for a in args):
            return "recursive grep would read .env; use git grep"
        if name in READERS:
            continue
        if not any(tuple(args[:len(s)]) == s for s in SUBCOMMANDS.get(name, ())):
            return f"{' '.join(argv[:3])!r} is not on the read-only list"
        bad = BAD_GIT_GREP if args[:1] == ["grep"] else BAD_GIT
        if name == "git" and any(bad.match(a) for a in args):
            return "that git option can write a file or run a program"
    return None


def check(call):
    tool, args = call["tool_name"], call["tool_input"]
    if tool == "Bash":
        return why_blocked(args["command"])
    if tool != "Read":
        return f"{tool} is not a tool the reviewer may use"
    if ENV_FILE.search(args["file_path"]):
        return ".env holds live credentials"
    return None


def main():
    try:
        reason = check(json.load(sys.stdin))
    except Exception as e:                      # noqa: BLE001 - fail closed
        reason = f"could not check the call ({type(e).__name__}: {e})"
    if reason:
        print(f"Blocked, reviewer is read-only: {reason}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
