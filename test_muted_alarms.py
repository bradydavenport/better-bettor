"""
test_muted_alarms.py — an alarm that was detected must reach an issue.

    python3 -m unittest test_muted_alarms

Runs the real step scripts out of the workflow YAML, each run in a fresh clone, with
three things faked: the odds API (a local server), `gh` (keeps issues in a file) and
the clock (`sleep` moves it instead of waiting). No credits, database or network.

Every alarm is tested both ways: that it fires, and that it stays quiet or closes.
"""

import contextlib
import http.server
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import yaml

from fetch_lines import LOGGED_BOOKS
from scripts import close_gate as gate
from scripts import alarm, odds_api, run_alarm

REPO = Path(__file__).resolve().parent
KEY = "k3y-that-must-not-leak"
API = "https://api.the-odds-api.com"

KEY_ALARM, CREDITS, DOWN = odds_api.ALARM_KEY, odds_api.ALARM_CREDITS, odds_api.ALARM_DOWN
STALE, MISSED, LEDGER = "alarm:pull-lines-stale", "alarm:missed-close", "alarm:db-write"
SNIPE_FAILED, LINES_FAILED = ("alarm:run-failed-snipe-closes",
                              "alarm:run-failed-pull-lines")

# The clock every process shares: real time plus an offset kept in a file.
TT = '''
import os
from datetime import datetime, timedelta, timezone
def offset(): return float(open(os.environ["TT_OFFSET"]).read() or 0)
def now(tz=None): return datetime.now(timezone.utc) + timedelta(seconds=offset())
def sleep(s):
    p = os.environ["TT_OFFSET"]; o = offset() + s
    open(p + ".new", "w").write(str(o)); os.replace(p + ".new", p)
'''
GH = '''#!/usr/bin/env python3
import json, os, sys
import tt
p = os.environ["TT_ISSUES"]; a = sys.argv[1:]
if os.path.exists(p + ".down"): sys.exit("gh: could not connect")
db = json.load(open(p)); now = tt.now().strftime("%Y-%m-%dT%H:%M:%SZ")
arg = lambda f: a[a.index(f) + 1]
verb = " ".join(a[:2])
if verb == "issue list": print(json.dumps([i for i in db if i["open"]]))
elif verb == "issue view":
    print(json.dumps(next(i for i in db if str(i["number"]) == a[2])))
elif verb == "issue create":
    if os.path.exists(p + ".nocreate"): sys.exit("gh: HTTP 502")
    db.append({"number": len(db) + 1, "open": True, "title": arg("--title"), "createdAt": now,
               "labels": [{"name": arg("--label")}], "comments": [], "body": sys.stdin.read()})
    print(f"https://github.com/o/r/issues/{len(db)}")
elif verb == "issue comment":
    next(i for i in db if str(i["number"]) == a[2])["comments"].append(
        {"createdAt": now, "body": sys.stdin.read()})
elif verb == "issue close": next(i for i in db if str(i["number"]) == a[2])["open"] = False
json.dump(db, open(p, "w"))
'''
SLEEP = '#!/bin/bash\npython3 -c "import tt; tt.sleep($1)"\n'
PYTHON = '#!/bin/bash\nexec python3 "$@"\n'        # Actions has `python`; a Mac may not
DATE = ('#!/bin/bash\n[ "$*" = "-u +%s" ] && exec python3 -c '
        '"import tt; print(int(tt.now().timestamp()))"\nexec /bin/date "$@"\n')

REPLIES = {
    "invalid": (401, {"error_code": "INVALID_KEY", "message": f"bad key {KEY}"}),
    "deactivated": (401, {"error_code": "DEACTIVATED_KEY"}),
    "credits": (401, {"error_code": "OUT_OF_USAGE_CREDITS"}),
    "429": (429, {"error_code": "EXCEEDED_FREQ_LIMIT"}),
    "500": (500, {"message": "boom"}),
    "empty": (200, []),
    "garbage": (200, "<html>"),
}


def workflow_steps(workflow, text=None):
    doc = yaml.safe_load(text or (REPO / f".github/workflows/{workflow}.yml").read_text())
    return [s for j in doc["jobs"].values() for s in j["steps"]]


def step(workflow, **match):
    """The one step of `workflow` whose fields match, e.g. id='snipe'."""
    got = [s for s in workflow_steps(workflow)
           if all(s.get(k) == v for k, v in match.items())]
    assert len(got) == 1, (workflow, match, len(got))
    return got[0]


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class World:
    """The repo on a fake GitHub, with a fake odds API and a clock we move."""

    def __init__(self, td, rev=None):
        self.td = Path(td)
        self.offset, self.issues_file = self.td / "offset", self.td / "issues.json"
        self.offset.write_text("0")
        self.issues_file.write_text("[]")
        self.games, self.hits = [], []
        # What the API does: `mode` for every call, `odds_mode` to override /odds,
        # `script` a function of the call kind that wins over both when not None.
        self.mode, self.odds_mode, self.script = "ok", None, lambda kind: None
        # `odds` rewrites an otherwise good /odds reply; `credits` is what we spent.
        self.odds, self.credits = lambda games: games, 0
        self.n, self.runs, self.log = 0, 0, ""
        self.env = {**{k: v for k, v in os.environ.items()
                       if k not in ("GITHUB_TOKEN", "GH_TOKEN", "DATABASE_URL")},
                    "TT_OFFSET": str(self.offset), "TT_ISSUES": str(self.issues_file),
                    "PYTHONPATH": str(self.td / "lib"), "TT_DB": "ok",
                    "PATH": f"{self.td / 'bin'}:{os.environ['PATH']}",
                    "ODDS_API_KEY": KEY, "ALARM_ASSIGNEE": "someone",
                    "REPO": "o/r", "RUN_ID": "1", "RUN_URL": "https://example/run/1",
                    "WINDOW": "", "TEST_MODE": "", "DRY_RUN": "", "NO_POLL": "",
                    "PRACTICE": "false", "MARKETS": "ml,spread"}
        (self.td / "bin").mkdir()
        (self.td / "lib").mkdir()
        (self.td / "lib/tt.py").write_text(TT)
        for name, body in (("gh", GH), ("sleep", SLEEP), ("date", DATE),
                           ("python", PYTHON)):
            (self.td / "bin" / name).write_text(body)
            (self.td / "bin" / name).chmod(0o755)
        self._serve()
        self._repo(rev)

    def install(self, d, rev=None):
        """Put the code under test into checkout `d`, or the code as of `rev`."""
        if rev:
            tar = subprocess.run(["git", "archive", rev, "scripts", "fetch_lines.py"],
                                 cwd=REPO, check=True, capture_output=True).stdout
            subprocess.run(["tar", "-x", "-C", str(d)], input=tar, check=True)
        else:
            shutil.copytree(REPO / "scripts", d / "scripts", dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copy(REPO / "fetch_lines.py", d)
        self._patch(d)

    def _repo(self, rev):
        src = self.td / "src"
        (src / "data").mkdir(parents=True)
        self.install(src, rev)
        (src / ".gitignore").write_text("__pycache__/\n")
        stamps = {f"pull-lines:{m}": iso(self.now()) for m in ("h2h", "spreads", "totals")}
        self.write(src / "data/nfl.json", {"_meta": {"last_pull": stamps}, "games": []})
        self.write(src / "data/usage.json", {})
        self.write(src / "data/sniped.json", {"sniped": {}, "watch": {}})
        self.git(src, "init", "-q", "-b", "main")
        self.git(src, "add", "-A")
        self.git(src, "commit", "-qm", "base")
        self.git(self.td, "clone", "-q", "--bare", "src", "origin.git")

    def _patch(self, root):
        """Point a checkout at the fake server, clock and ledger."""
        for f in [root / "fetch_lines.py", *(root / "scripts").glob("*.py")]:
            s = f.read_text()
            s = s.replace(API, f"http://127.0.0.1:{self.port}")
            s = s.replace("datetime.now(timezone.utc)", '__import__("tt").now()')
            s = s.replace("time.sleep(", '__import__("tt").sleep(')
            if f.name == "fetch_lines.py":
                assert s.count("\ndef main():") == 1
                s = s.replace("\ndef main():", '\nif os.getenv("TT_DB") == "ok":\n'
                              "    write_ledger = lambda *a, **k: (True, None)\n\n\n"
                              "def main():")
            f.write_text(s)

    def _serve(self):
        world = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                kind = self.path.split("?")[0].rsplit("/", 1)[-1]
                world.hits.append(kind)
                mode = (world.script(kind) or (kind == "odds" and world.odds_mode)
                        or world.mode)
                if mode == "drop":
                    self.close_connection = True
                    return
                until = urllib.parse.parse_qs(self.path.partition("?")[2]).get(
                    "commenceTimeTo", [None])[0]
                code, body = REPLIES.get(mode) or (200, world.listed(kind == "odds", until))
                # no games, or an error: no charge
                cost = 3 if kind == "odds" and body and code == 200 else 0
                world.credits += cost
                raw = (body if isinstance(body, str) else json.dumps(body)).encode()
                self.send_response(code)
                for k, v in (("Content-Length", len(raw)), ("x-requests-remaining", 300),
                             ("x-requests-used", 200),
                             ("x-requests-last", cost)):
                    self.send_header(k, str(v))
                self.end_headers()
                self.wfile.write(raw)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    # ---- what is true in the world ---- #

    def now(self):
        return datetime.now(timezone.utc) + timedelta(seconds=float(self.offset.read_text()))

    def advance(self, **kw):
        self.offset.write_text(str(float(self.offset.read_text())
                                   + timedelta(**kw).total_seconds()))

    def game(self, gid, hours, home="Denver Broncos", away="Kansas City Chiefs"):
        g = {"id": gid, "home_team": home, "away_team": away,
             "commence_time": iso(self.now() + timedelta(hours=hours))}
        self.games.append(g)
        return g

    def listed(self, odds=False, until=None):
        """Like the real API: a game vanishes once it is over (about 3.5h), and /odds
        leaves out games kicking off after `until`."""
        out = [dict(g) for g in self.games
               if gate._parse(g["commence_time"]) > self.now() - timedelta(hours=3.5)
               and (not until or g["commence_time"] <= until)]
        if not odds:
            return out
        for g in out:
            home, away = g["home_team"], g["away_team"]
            g["bookmakers"] = [{"key": book, "markets": [
                {"key": "h2h", "outcomes": [{"name": home, "price": -110},
                                            {"name": away, "price": 100}]},
                {"key": "spreads", "outcomes": [
                    {"name": home, "price": -110, "point": -2.5},
                    {"name": away, "price": -110, "point": 2.5}]},
                {"key": "totals", "outcomes": [
                    {"name": "Over", "price": -110, "point": 44.5},
                    {"name": "Under", "price": -110, "point": 44.5}]}]}
                for book in LOGGED_BOOKS]
        return self.odds(out)

    def issues(self, label=None, open_only=True):
        return [i for i in json.loads(self.issues_file.read_text())
                if (i["open"] or not open_only)
                and (label is None or i["labels"][0]["name"] == label)]

    def open_labels(self):
        return {i["labels"][0]["name"] for i in self.issues()}

    def pages(self, label, text):
        """How many times `text` was posted under `label`, in bodies and comments."""
        return sum(b.count(text) for i in self.issues(label, open_only=False)
                   for b in [i["body"], *(c["body"] for c in i["comments"])])

    def close_by_hand(self, label):
        """Brady deals with an issue. It must not come back."""
        db = json.loads(self.issues_file.read_text())
        for i in db:
            if i["labels"][0]["name"] == label:
                i["open"] = False
        self.issues_file.write_text(json.dumps(db))

    def reject_pushes(self):
        hook = self.td / "origin.git/hooks/pre-receive"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)

    @contextlib.contextmanager
    def github_down(self, how="down"):
        """`down`: every call fails. `nocreate`: only opening an issue does."""
        flag = Path(f"{self.issues_file}.{how}")
        flag.touch()
        try:
            yield
        finally:
            flag.unlink()

    # ---- plumbing ---- #

    @staticmethod
    def write(path, doc):
        Path(path).write_text(json.dumps(doc, indent=2) + "\n")

    @staticmethod
    def git(cwd, *a):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],
                              cwd=cwd, check=True, capture_output=True, text=True).stdout

    def state(self):
        doc = json.loads(self.git(self.td / "origin.git", "show", "main:data/sniped.json"))
        return gate.state_of(doc)

    def on_main(self, change):
        """Commit to origin/main from elsewhere, as another workflow would."""
        d = self.checkout()
        change(d)
        self.git(d, "add", "-A")
        self.git(d, "commit", "-qm", "other work")
        self.git(d, "push", "-q", "origin", "main")

    def checkout(self):
        self.n += 1
        d = self.td / f"job{self.n}"
        self.git(self.td, "clone", "-q", "origin.git", d.name)
        self.git(d, "config", "user.name", "t")
        self.git(d, "config", "user.email", "t@t")
        return d

    def tmp(self):
        return Path(tempfile.mkdtemp(dir=self.td))

    def bash(self, script, cwd, tmp, **env):
        out = tmp / "github_output"
        r = subprocess.run(["bash", "-e", "-c", script], cwd=cwd, capture_output=True,
                           text=True, timeout=180,
                           env={**self.env, "RUNNER_TEMP": str(tmp),
                                "GITHUB_OUTPUT": str(out), **env})
        outputs = dict(ln.split("=", 1) for ln in out.read_text().splitlines()
                       if "=" in ln) if out.exists() else {}
        self.log += r.stdout + r.stderr
        return r.returncode, outputs

    def snipe(self, job=None, script=None, **env):
        """One snipe-closes run: the polling step, then the last step."""
        self.log = ""
        self.runs += 1
        env = {"RUN_ID": f"run{self.runs}", **env}
        job, tmp = job or self.checkout(), self.tmp()
        rc, out = self.bash(script or step("snipe-closes", id="snipe")["run"],
                            job, tmp, **env)
        if script is None:
            self.bash(step("snipe-closes", name="Alarm if this run failed")["run"],
                      job, tmp, **{**env, "STATUS": "failure" if rc else "success",
                                   "REASON": out.get("reason", "")})
        return rc

    def pull_lines(self, **env):
        """One pull-lines run: the pull, the routing, then the last step."""
        self.log = ""
        job, tmp = self.checkout(), self.tmp()
        rc, out = self.bash(step("pull-lines", id="pull")["run"], job, tmp, **env)
        self.bash(step("pull-lines", name="Route the pull's alarms to issues")["run"],
                  job, tmp, **env)
        self.bash(step("pull-lines", name="Alarm if this run failed")["run"], job, tmp,
                  **{**env, "STATUS": "failure" if rc else "success",
                     "REASON": out.get("alarm", "")})
        return rc


class EndToEnd(unittest.TestCase):

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.w = World(td.name)
        self.addCleanup(self.w.server.server_close)
        self.addCleanup(self.w.server.shutdown)

    def tearDown(self):
        self.assertNotIn(KEY, self.w.issues_file.read_text(), "the API key reached an issue")

    def make_pull_stale(self):
        def change(d):
            doc = json.loads((d / "data/nfl.json").read_text())
            doc["_meta"]["last_pull"] = {k: "2026-01-01T00:00:00Z"
                                         for k in doc["_meta"]["last_pull"]}
            self.w.write(d / "data/nfl.json", doc)
        self.w.on_main(change)


class TestKeyAlarm(EndToEnd):

    def check(self, run, mode, words, **env):
        self.w.mode = mode
        run(**env)
        got = self.w.issues(KEY_ALARM)
        self.assertEqual(len(got), 1, self.w.log[-2000:])
        for text in (words, "`ODDS_API_KEY` repo secret", "@someone"):
            self.assertIn(text, got[0]["body"])

    def test_sniper_key_missing(self):
        self.make_pull_stale()
        self.check(self.w.snipe, "ok", "empty or not set", ODDS_API_KEY="")
        self.assertEqual(self.w.hits, [])
        self.assertIn(STALE, self.w.open_labels(), "the dead key muted the stale alarm")

    def test_sniper_key_rejected(self):
        self.make_pull_stale()
        self.check(self.w.snipe, "invalid", "not valid")
        self.assertEqual(self.w.open_labels(), {KEY_ALARM, STALE})

    def test_sniper_key_deactivated(self):
        self.check(self.w.snipe, "deactivated", "deactivated")

    def test_sniper_key_rejected_on_the_pull(self):
        self.w.game("g", 0.5)
        self.w.odds_mode = "invalid"
        self.w.snipe()
        self.assertIn("odds", self.w.hits)
        self.assertEqual(self.w.open_labels(), {KEY_ALARM}, "one fault, one issue")
        self.assertNotIn("g", self.w.state()["sniped"])

    def test_lines_key_missing(self):
        self.check(self.w.pull_lines, "ok", "empty or not set", ODDS_API_KEY="")
        self.assertEqual(self.w.open_labels(), {KEY_ALARM}, "one fault, one issue")

    def test_lines_key_rejected(self):
        self.check(self.w.pull_lines, "invalid", "not valid")
        self.assertEqual(self.w.open_labels(), {KEY_ALARM}, "one fault, one issue")

    def test_lines_key_deactivated(self):
        self.check(self.w.pull_lines, "deactivated", "deactivated")

    def test_one_401_then_success_is_quiet(self):
        for run in (self.w.snipe, self.w.pull_lines):
            self.w.hits.clear()
            self.w.script = lambda kind: "invalid" if len(self.w.hits) == 1 else None
            self.assertEqual(run(), 0, self.w.log[-1500:])
            self.assertGreaterEqual(len(self.w.hits), 2)
            self.assertEqual(self.w.issues(open_only=False), [])

    def test_one_issue_while_dead_and_it_closes_once_the_key_works(self):
        self.w.mode = "invalid"
        for _ in range(3):
            self.w.snipe()
            self.w.advance(minutes=10)
        got = self.w.issues(open_only=False)
        self.assertEqual([(len(got), len(got[0]["comments"]))], [(1, 0)])
        self.w.mode = "ok"
        self.w.snipe()
        self.assertEqual(self.w.issues(), [])

    def test_the_sniper_stops_so_the_next_run_gets_the_new_secret(self):
        self.w.game("g", 5)
        self.w.mode = "invalid"
        t = self.w.now()
        self.assertEqual(self.w.snipe(), 0)
        self.assertLess(self.w.now() - t, timedelta(minutes=2))


class TestCreditsAlarm(EndToEnd):

    def cap(self):
        def change(d):
            self.w.write(d / "data/usage.json", {"_counters": {
                "month": iso(self.w.now())[:7], "month_credits": 499,
                "day": "", "day_credits": 0}})
        self.w.on_main(change)

    def test_our_cap_blocks_a_close_and_the_miss_is_reported(self):
        """It used to mark the game sniped with no line captured, green and silent."""
        self.w.game("g", 0.5)
        self.cap()
        self.w.snipe()
        self.assertEqual(self.w.open_labels(), {CREDITS}, self.w.log[-1500:])
        self.assertNotIn("odds", self.w.hits)
        self.assertNotIn("g", self.w.state()["sniped"])
        self.w.advance(hours=1)
        self.w.snipe()
        self.assertEqual(self.w.open_labels(), {CREDITS, MISSED})

    def test_the_apis_own_refusal(self):
        self.w.game("g", 0.5)
        self.w.odds_mode = "credits"
        self.w.snipe()
        self.assertEqual(self.w.open_labels(), {CREDITS}, self.w.log[-1500:])
        self.assertNotIn("g", self.w.state()["sniped"])

    def test_refused_on_the_schedule_call(self):
        self.w.mode = "credits"
        self.w.snipe()
        self.assertEqual(self.w.open_labels(), {CREDITS})

    def test_pull_lines_hits_our_cap(self):
        self.cap()
        self.assertEqual(self.w.pull_lines(), 0)
        self.assertEqual(self.w.open_labels(), {CREDITS})

    def test_a_good_schedule_call_does_not_close_it_but_a_pull_does(self):
        self.w.odds_mode = "credits"
        self.w.pull_lines()
        self.w.snipe()
        self.assertIn("events", self.w.hits)
        self.assertEqual(self.w.open_labels(), {CREDITS})
        self.w.odds_mode = None
        self.assertEqual(self.w.pull_lines(), 0, self.w.log[-1500:])
        self.assertEqual(self.w.issues(), [])


class TestOutage(EndToEnd):

    def outage(self, minutes, good=()):
        """A poller waiting on a game, with /events failing for a while.

        `good` is a (from, to) span of minutes inside it when /events answers."""
        g = self.w.game("g", 5)
        self.w.game("far", 100, home="X", away="Y")
        self.w.snipe(NO_POLL="true")
        start = self.w.now()

        def script(kind):
            at = (self.w.now() - start) / timedelta(minutes=1)
            if good and good[0] <= at < good[1]:
                return None
            if at < minutes:
                return "500"
            if g in self.w.games:          # recovered; nothing pending ends the poll
                self.w.games.remove(g)
            return None
        self.w.script = script
        self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
        self.assertGreaterEqual(self.w.now() - start, timedelta(minutes=minutes),
                                "the poller gave up instead of waiting it out")
        return start

    def test_a_14_minute_outage_never_pages(self):
        self.outage(14)
        self.assertEqual(self.w.issues(open_only=False), [])

    def test_two_short_outages_do_not_add_up(self):
        self.outage(26, good=(12, 14))
        self.assertEqual(self.w.issues(open_only=False), [])

    def test_a_long_outage_pages_after_15_then_closes(self):
        self.make_pull_stale()
        start = self.outage(20)
        got = self.w.issues(DOWN, open_only=False)
        self.assertEqual(len(got), 1, self.w.log[-1500:])
        self.assertFalse(got[0]["open"], "it must close itself on recovery")
        self.assertIn("HTTP 500", got[0]["body"])
        after = gate._parse(got[0]["createdAt"]) - start
        self.assertTrue(timedelta(minutes=15) <= after <= timedelta(minutes=17), after)
        self.assertEqual(self.w.open_labels(), {STALE})

    def test_the_stale_alarm_goes_out_during_an_outage(self):
        self.make_pull_stale()
        self.w.mode = "500"
        self.w.snipe(NO_POLL="true")
        self.assertEqual(self.w.open_labels(), {STALE})

    def test_every_kind_of_failure_counts(self):
        """One gate pass each, 15 minutes into a failure."""
        self.w.game("g", 5)
        self.w.snipe(NO_POLL="true")
        for mode in ("500", "429", "drop", "garbage", "empty"):
            with self.subTest(mode):
                self.w.mode = mode
                tmp = self.w.tmp()
                (tmp / "since").write_text(iso(self.w.now() - timedelta(minutes=15.1)))
                rc, out = self.w.bash(
                    f"python3 scripts/close_gate.py --alarms-out '{tmp}/a.json' "
                    f"--outage-file '{tmp}/since' --no-deadman", self.w.checkout(), tmp)
                self.assertEqual(rc, 0, self.w.log)
                recs = json.loads((tmp / "a.json").read_text())
                self.assertEqual([(r["label"], r["state"]) for r in recs],
                                 [(DOWN, "firing")])
                self.assertEqual((out["pull"], out["keep_polling"]), ("false", "true"))

    def test_a_hang_counts(self):
        with mock.patch.object(gate.urllib.request, "urlopen",
                               side_effect=TimeoutError("timed out")):
            with self.assertRaises(odds_api.ApiError) as c:
                gate.fetch_events("x", KEY)
        self.assertEqual(c.exception.kind, odds_api.DOWN)

    def test_one_good_reply_restarts_the_clock(self):
        t = datetime(2026, 12, 27, 18, tzinfo=timezone.utc)
        f, err, fired = self.w.td / "since", odds_api.from_response(500, b""), []

        def fail_at(*minutes):
            for m in minutes:
                gate.note_outage(f, t + timedelta(minutes=m), err, fired)
        fail_at(0, 14)
        f.unlink()                          # what a good reply does
        fail_at(15, 29)
        self.assertEqual(fired, [])
        fail_at(30)
        self.assertEqual(len(fired), 1)

    def test_an_odds_blip_near_kickoff_is_outlasted(self):
        self.w.game("g", 0.5)
        self.w.script = lambda kind: ("500" if kind == "odds"
                                      and self.w.hits.count("odds") <= 4 else None)
        self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
        self.assertGreater(self.w.hits.count("odds"), 4)
        self.assertIn("g", self.w.state()["sniped"])
        self.assertEqual(self.w.issues(open_only=False), [])


class TestRunFailed(EndToEnd):

    def test_odds_down_for_good(self):
        self.w.game("g", 0.5)
        self.w.odds_mode = "500"
        self.assertEqual(self.w.snipe(), 5)
        self.assertEqual(self.w.open_labels(), {SNIPE_FAILED})
        self.assertNotIn("g", self.w.state()["sniped"])
        self.w.odds_mode = None
        self.assertEqual(self.w.snipe(), 0)
        self.assertEqual(self.w.issues(), [])

    def test_pull_lines_failure(self):
        self.w.mode = "500"
        self.assertEqual(self.w.pull_lines(), 5)
        self.assertEqual(self.w.open_labels(), {LINES_FAILED})
        self.w.mode = "ok"
        self.assertEqual(self.w.pull_lines(), 0)
        self.assertEqual(self.w.issues(), [])

    def test_a_crashing_gate_still_routes_its_alarms_then_fails_the_run(self):
        self.make_pull_stale()

        def break_gate(d):
            p, line = d / "scripts/close_gate.py", "    waiting = pollable("
            self.assertEqual(p.read_text().count(line), 1)
            p.write_text(p.read_text().replace(line, "    raise KeyError\n" + line))
        self.w.on_main(break_gate)
        self.assertEqual(self.w.snipe(), 1)
        self.assertEqual(self.w.open_labels(), {STALE, SNIPE_FAILED})
        self.assertEqual(self.w.hits.count("events"), 3)

    def test_a_push_that_never_lands(self):
        self.w.game("g", 0.5)
        self.w.reject_pushes()
        self.assertNotEqual(self.w.snipe(), 0)
        self.assertEqual(self.w.open_labels(), {SNIPE_FAILED})

    def test_a_state_push_that_never_lands(self):
        """Nothing is due, but the push carries kickoffs, misses and the opener."""
        self.w.game("late", -0.5)
        self.w.game("g", 5, home="X", away="Y")
        self.w.reject_pushes()
        start = self.w.now()
        self.assertEqual(self.w.snipe(), 1, self.w.log[-1500:])
        self.assertLess(self.w.now() - start, timedelta(minutes=10),
                        "sat on a failing push until the next snipe")
        self.assertEqual(self.w.open_labels(), {SNIPE_FAILED, MISSED})
        for _ in range(2):
            self.w.snipe(NO_POLL="true")
        self.assertIn(SNIPE_FAILED, self.w.open_labels())
        self.assertEqual(self.w.pages(MISSED, "`late`"), 1, "repeated every run")

    def test_a_replay_that_crashes(self):
        """It used to be ignored, and the run then ended green with the mark lost."""
        self.w.game("g", 0.5)
        self.w.snipe(DRY_RUN="true")        # saves the kickoff, so the snipe's own
        job = self.w.checkout()             # push is the one that gets rejected
        self.w.on_main(lambda d: (d / "scripts/replay_outputs.py").write_text("raise KeyError\n"))
        self.assertNotEqual(self.w.snipe(job=job), 0)
        self.assertEqual(self.w.open_labels(), {SNIPE_FAILED})

    def test_a_run_stopped_by_a_dead_key_does_not_count_as_clean(self):
        self.w.game("g", 0.5)
        self.w.odds_mode = "500"
        self.w.snipe()
        self.w.odds_mode, self.w.mode = None, "invalid"
        self.w.snipe()
        self.assertEqual(self.w.open_labels(), {SNIPE_FAILED, KEY_ALARM})

    def test_a_request_that_may_have_been_charged_is_not_repeated(self):
        self.w.game("g", 0.5)
        self.w.odds_mode = "drop"
        self.assertEqual(self.w.snipe(), 1)
        self.assertEqual(self.w.hits.count("odds"), 1)
        self.assertEqual(self.w.open_labels(), {SNIPE_FAILED})

    def test_which_requests_were_never_sent(self):
        import fetch_lines
        import requests
        with self.assertRaises(requests.ConnectionError) as c:
            requests.get("http://127.0.0.1:1/", timeout=5)
        self.assertTrue(fetch_lines.never_sent(c.exception), "refused: safe to repeat")
        self.assertTrue(fetch_lines.never_sent(requests.ConnectTimeout()))
        for e in (requests.ReadTimeout(), requests.exceptions.ChunkedEncodingError(),
                  requests.ConnectionError("read timed out"), requests.ConnectionError()):
            self.assertFalse(fetch_lines.never_sent(e), repr(e))

    def test_an_unposted_ledger_alarm_is_posted_later(self):
        """It is raised once, so if GitHub refuses it nothing else would repeat it."""
        job, tmp = self.w.checkout(), self.w.tmp()
        self.w.write(tmp / "a.json", [{"label": LEDGER, "title": "t", "body": "file ONE",
                                       "throttle_hours": 0, "auto_close": False}])
        route = (f"python3 scripts/alarm.py --from-file {tmp}/%s --carry {tmp}/carry "
                 f"--routed-out {tmp}/r")
        with self.w.github_down("nocreate"):
            self.w.bash(route % "a.json", job, tmp)
        self.assertEqual(json.loads((tmp / "r").read_text()), [])
        for _ in range(2):
            self.w.bash(route % "nothing.json", job, tmp)
        self.assertEqual(self.w.pages(LEDGER, "file ONE"), 1)
        self.assertFalse((tmp / "carry").exists())

    def test_a_ledger_failure_opens_only_its_own_issue(self):
        self.w.game("g", 0.5)
        self.assertEqual(self.w.snipe(TT_DB=""), 1)
        self.assertEqual(self.w.open_labels(), {LEDGER})
        self.assertIn("g", self.w.state()["sniped"])

    def test_failed_setup_and_cancelled_run(self):
        """The main step never ran, so there are no files and no outputs."""
        for wf, label in (("snipe-closes", SNIPE_FAILED), ("pull-lines", LINES_FAILED)):
            last = step(wf, name="Alarm if this run failed")
            for status, want in (("cancelled", set()), ("failure", {label})):
                self.w.bash(last["run"], self.w.checkout(), self.w.tmp(),
                            STATUS=status, REASON="")
                self.assertEqual(self.w.open_labels() & {label}, want, (wf, status))

    def test_a_specific_alarm_that_did_not_post_gets_a_second_chance(self):
        d = run_alarm.decide
        self.assertEqual(d("pull-lines", "failure", KEY_ALARM, [KEY_ALARM], "u"), [])
        self.assertEqual(d("pull-lines", "failure", KEY_ALARM, [], "u")[0]["state"], "firing")
        self.assertEqual(d("pull-lines", "success", CREDITS, [], "u")[0]["state"], "firing")
        self.assertEqual(d("snipe-closes", "success", "", [], "u", practice=True), [])

    def test_the_alarm_step_is_last_and_always_runs(self):
        for wf in ("snipe-closes", "pull-lines"):
            last = workflow_steps(wf)[-1]
            self.assertEqual((last["name"], last["if"]),
                             ("Alarm if this run failed", "always()"))

    def reason(self, wf, **steps):
        """Evaluate the last step's REASON expression for these step results."""
        expr = step(wf, name="Alarm if this run failed")["env"]["REASON"]
        expr = expr.removeprefix("${{").removesuffix("}}").strip()
        expr = re.sub(r"steps\.(\w+)\.(?:outputs\.)?(\w+)", r"S['\1'].get('\2', '')", expr)
        return eval(expr.replace("&&", "and").replace("||", "or"), {"S": steps})

    def test_an_alarm_explains_only_its_own_fault(self):
        ok, bad, skip = {"outcome": "success"}, {"outcome": "failure"}, {"outcome": "skipped"}
        db = {"alarm": LEDGER, "pulled": "true"}
        refused = {"alarm": KEY_ALARM, "pulled": "false"}
        for want, upload, commit, pull in (
                (LEDGER, ok, ok, db), ("", ok, bad, db), ("", bad, skip, db),
                ("", ok, skip, db), (KEY_ALARM, ok, skip, refused),
                ("", bad, skip, refused)):
            self.assertEqual(self.reason("pull-lines", upload=upload, commit=commit,
                                         pull=pull), want, (upload, commit, pull))
        self.assertEqual(self.reason("snipe-closes", upload=ok, snipe={"reason": LEDGER}), LEDGER)
        self.assertEqual(self.reason("snipe-closes", upload=bad, snipe={"reason": LEDGER}), "")

    def test_a_ledger_failure_does_not_hide_a_state_push_failure(self):
        self.w.game("g", 0.5)

        def later(kind):
            if kind == "events" and "odds" in self.w.hits and len(self.w.games) == 1:
                self.w.game("new", 100, home="X", away="Y")
                self.w.reject_pushes()
        self.w.script = later
        self.assertEqual(self.w.snipe(TT_DB=""), 1)
        self.assertEqual(self.w.open_labels(), {LEDGER, SNIPE_FAILED}, self.w.log[-1500:])

    def test_a_crashing_replay_of_the_state_push_keeps_failing(self):
        self.w.game("g", 5)
        job = self.w.checkout()
        self.w.on_main(lambda d: (d / "scripts/replay_outputs.py").write_text("raise KeyError\n"))
        start = self.w.now()
        self.assertEqual(self.w.snipe(job=job), 1)
        self.assertLess(self.w.now() - start, timedelta(minutes=10))
        self.assertEqual(self.w.open_labels(), {SNIPE_FAILED})

    def test_a_slow_github_does_not_get_two_issues(self):
        gh = alarm.Gh(assignee="someone")
        with mock.patch.object(alarm.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("gh", 60)) as run:
            with self.assertRaises(alarm.GhError):
                gh.create_issue("t", "b", "l")
        self.assertEqual(run.call_count, 1)


class TestMissedDuringOutage(EndToEnd):
    """/events drops finished games, so only a saved kickoff can prove the miss."""

    def dead_key(self, hours, every):
        """The key is dead for `hours`; the doorbell still rings every `every`."""
        self.w.mode = "invalid"
        end = self.w.now() + timedelta(hours=hours)
        while self.w.now() < end:
            self.w.snipe(NO_POLL="true")
            self.assertEqual(self.w.pages(MISSED, "game_id"), 0)
            self.w.advance(hours=every)
        self.w.mode = "ok"

    def recover(self, runs=3):
        for _ in range(runs):
            self.w.snipe(NO_POLL="true")
            self.w.advance(minutes=10)

    def test_dead_from_2h_before_until_8h_after(self):
        self.w.game("g", 3)
        self.w.game("next", 100, home="X", away="Y")
        self.w.snipe(NO_POLL="true")
        self.w.advance(hours=1)
        self.dead_key(10, every=1)
        self.assertNotIn("g", [e["id"] for e in self.w.listed()])
        self.recover(4)
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)
        self.assertEqual(self.w.pages(MISSED, "`next`"), 0)
        self.assertIn("g", self.w.state()["missed"])

    def test_an_outage_longer_than_the_14_day_cleanup(self):
        self.w.game("g", 3)
        self.w.snipe(NO_POLL="true")
        queued = self.w.checkout()
        self.dead_key(24 * 20, every=24 * 5)
        self.recover(1)
        self.w.close_by_hand(MISSED)
        self.recover()
        self.w.snipe(job=queued, NO_POLL="true")
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)

    def test_github_down_and_a_rejected_push_during_recovery(self):
        self.w.game("g", 3)
        self.w.snipe(NO_POLL="true")
        self.dead_key(12, every=4)
        for how in ("down", "nocreate"):
            with self.w.github_down(how):
                self.w.snipe(NO_POLL="true")
            self.assertEqual(self.w.state()["missed"], {}, "recorded but never posted")
        behind = self.w.checkout()
        self.w.on_main(lambda d: (d / "unrelated").write_text("x"))
        self.w.snipe(job=behind, NO_POLL="true")
        self.assertIn("[replay]", self.w.log)
        self.w.close_by_hand(MISSED)
        self.recover()
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)

    def test_a_run_queued_before_the_report_does_not_repeat_it(self):
        self.w.game("g", 3)
        self.w.snipe(NO_POLL="true")
        self.dead_key(12, every=4)
        queued = self.w.checkout()
        self.w.snipe(NO_POLL="true")
        self.w.close_by_hand(MISSED)
        self.w.snipe(job=queued, NO_POLL="true")
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)

    def test_flexed_later_and_not_yet_played(self):
        g = self.w.game("g", 3)
        self.w.snipe(NO_POLL="true")
        g["commence_time"] = iso(self.w.now() + timedelta(hours=12.5))
        self.dead_key(12, every=4)
        self.w.snipe()
        self.assertEqual(self.w.pages(MISSED, "`g`"), 0)
        self.assertIn("g", self.w.state()["sniped"], "its close must still be taken")
        self.w.advance(hours=8)
        self.recover(2)
        self.assertEqual(self.w.pages(MISSED, "`g`"), 0)

    def test_flexed_and_already_finished(self):
        g = self.w.game("g", 3)
        self.w.snipe(NO_POLL="true")
        g["commence_time"] = iso(self.w.now() + timedelta(hours=6))
        self.dead_key(12, every=4)
        self.recover()
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)

    def test_a_pull_that_lands_after_kickoff_is_a_miss_not_a_close(self):
        self.w.game("g", 0.1)

        def slow(kind):
            if kind == "odds":
                self.w.advance(minutes=10)
        self.w.script = slow
        self.w.snipe()
        self.assertEqual(self.w.hits.count("odds"), 1)
        self.assertNotIn("g", self.w.state()["sniped"])
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)

    def test_a_captured_close_is_never_a_miss(self):
        self.w.game("g", 0.5)
        self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
        self.assertNotIn("g", self.w.state()["watch"])
        self.w.advance(hours=8)
        self.recover(2)
        self.assertEqual(self.w.issues(MISSED, open_only=False), [])


class TestFindMisses(unittest.TestCase):
    NOW = datetime(2026, 12, 27, 18, tzinfo=timezone.utc)

    def ev(self, gid, hours, home="H", away="A"):
        return {"id": gid, "home_team": home, "away_team": away,
                "commence_time": iso(self.NOW + timedelta(hours=hours))}

    def misses(self, events, watched, sniped=(), reported=()):
        watch = {e["id"]: {**{k: v for k, v in e.items() if k != "id"},
                           "saved_at": iso(self.NOW)} for e in watched}
        _, _, started = gate.decide(events, dict.fromkeys(sniped), self.NOW, 45, 15)
        got, moved = gate.find_misses(events, started, dict.fromkeys(sniped),
                                      dict.fromkeys(reported), watch, self.NOW)
        return [e["id"] for e, _ in got], moved

    def test_relisted_under_a_new_id_is_followed_not_reported(self):
        self.assertEqual(self.misses([self.ev("new", 48)], [self.ev("old", -10)]),
                         ([], {"old": "new"}))

    def test_a_playoff_rematch_does_not_hide_a_miss(self):
        self.assertEqual(self.misses([self.ev("new", 24 * 6)], [self.ev("old", -10)]),
                         (["old"], {}))

    def test_still_listed_long_after_kickoff(self):
        self.assertEqual(self.misses([self.ev("g", -9)], [self.ev("g", -9)])[0], ["g"])

    def test_not_ours_to_report(self):
        g = self.ev("g", -10)
        self.assertEqual(self.misses([], [g], sniped=["g"])[0], [])
        self.assertEqual(self.misses([], [g], reported=["g"])[0], [])
        self.assertEqual(self.misses([], [self.ev("g", 1)])[0], [])

    def test_small_drift_is_not_worth_a_commit(self):
        w, changed = gate.plan_watch([self.ev("g", 5)], {}, {}, self.NOW)
        self.assertTrue(changed)
        self.assertFalse(gate.plan_watch([self.ev("g", 5.2)], {}, w, self.NOW)[1])
        w2, changed = gate.plan_watch([self.ev("g", 5.25)], {}, w, self.NOW)
        self.assertTrue(changed)
        self.assertEqual(w2["g"]["commence_time"], self.ev("g", 5.25)["commence_time"])

    def test_a_moved_game_is_forgotten_eventually_but_an_unsettled_one_never(self):
        with tempfile.TemporaryDirectory() as td:
            p, rec = Path(td) / "s.json", {"commence_time": "2026-10-01T00:00:00Z",
                                           "saved_at": "2026-10-01T00:00:00Z"}
            gate.save_state(p, now=self.NOW,
                            watch={"a": rec, "b": {**rec, "moved_to": "c"}})
            self.assertEqual(set(gate.load_doc(p)["watch"]), {"a"})


class TestReplayKeepsEverything(EndToEnd):

    def test_ids_replay_keeps_the_other_maps(self):
        from scripts.replay_outputs import replay_ids
        ids, dest = self.w.td / "ids.json", self.w.td / "sniped.json"
        World.write(ids, {"n": {"sniped_at": "t"}})
        World.write(dest, {"sniped": {}, "missed": {"m": {}}, "opener": {"o": {}},
                           "watch": {"w": {}}, "tries": {"t": {}}})
        replay_ids(ids, dest)
        got = json.loads(dest.read_text())
        self.assertEqual({k: list(got[k]) for k in gate.STATE_MAPS},
                         {"sniped": ["n"], "missed": ["m"], "opener": ["o"], "watch": ["w"],
                          "tries": ["t"]})

    def test_merge_rules(self):
        a = {"sniped": {"s": {"sniped_at": "2"}}, "opener": {"w": {"computed_at": "9"}},
             "watch": {"g": {"saved_at": "1", "commence_time": "old"}, "s2": {}}}
        b = {"sniped": {"s": {"sniped_at": "1"}, "s2": {"sniped_at": "1"}},
             "opener": {"w": {"computed_at": "1", "triggered_at": "5"}},
             "watch": {"g": {"saved_at": "2", "commence_time": "new"}},
             "missed": {"m": {"reported_at": "1"}}}
        for got in (gate.merge_docs(a, b), gate.merge_docs(b, a)):
            self.assertEqual(got["sniped"]["s"]["sniped_at"], "1")
            self.assertIn("triggered_at", got["opener"]["w"], "a fired opener refired")
            self.assertEqual(got["watch"], {"g": {"saved_at": "2", "commence_time": "new"}})
            self.assertIn("m", got["missed"])

    def test_snipe_through_a_rejected_push(self):
        self.w.game("g", 0.5)
        self.w.game("later", 100, home="X", away="Y")
        job = self.w.checkout()
        self.w.on_main(lambda d: self.w.write(d / "data/sniped.json", {
            "sniped": {}, "missed": {"m": {"commence_time": iso(self.w.now()),
                                           "reported_at": iso(self.w.now())}}}))
        self.assertEqual(self.w.snipe(job=job), 0, self.w.log[-1500:])
        self.assertIn("[replay]", self.w.log)
        st = self.w.state()
        self.assertEqual((set(st["sniped"]), set(st["missed"]), set(st["watch"])),
                         ({"g"}, {"m"}, {"later"}))


class TestRehearsal(EndToEnd):

    def test_a_rejected_push_never_marks_a_real_close(self):
        """Its marks used to be replayed into the real file, and its own check passed."""
        self.w.game("g", 0.5)
        job = self.w.checkout()
        self.w.on_main(lambda d: (d / "unrelated").write_text("x"))
        self.w.snipe(job=job, TEST_MODE="true", PRACTICE="true", NO_POLL="true")
        self.assertIn("[replay]", self.w.log)
        self.assertIn("odds", self.w.hits)
        self.assertEqual(self.w.state()["sniped"], {})


OLD = "9b96b34"           # main just before this change


class TestOldLoopNewScripts(EndToEnd):
    """A job running when this merges keeps its old loop but resets onto the new
    scripts at its next rejected push. The loop is the one from before the change."""

    def old_loop(self):
        r = subprocess.run(["git", "show", OLD + ":.github/workflows/snipe-closes.yml"],
                           cwd=REPO, capture_output=True, text=True)
        if r.returncode:
            self.skipTest("the pre-change commit is not in this clone")
        return next(s["run"] for s in workflow_steps("", r.stdout) if s.get("id") == "snipe")

    def test_it_snipes_and_reports_a_miss_once(self):
        self.w.game("late", -0.5, home="X", away="Y")
        self.w.game("g", 0.5)
        self.assertEqual(self.w.snipe(script=self.old_loop()), 0, self.w.log[-2000:])
        self.assertIn("g", self.w.state()["sniped"])
        self.w.close_by_hand(MISSED)
        self.w.snipe(script=self.old_loop())
        self.assertEqual(self.w.pages(MISSED, "`late`"), 1)

    def transition(self, missed):
        """All old at first: loop, scripts, push script. Main gains the new ones while
        it works, so its first push is rejected and it carries on with new scripts."""
        script = self.old_loop()
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        w = World(td.name, rev=OLD)
        self.addCleanup(w.server.server_close)
        self.addCleanup(w.server.shutdown)
        if missed:
            w.game("late", -0.5, home="X", away="Y")
        fired = {"last_sunday_kickoff": iso(w.now()), "fire_at": iso(w.now()), "games": 1}
        w.on_main(lambda d: w.write(d / "data/sniped.json", {
            "sniped": {"old": {"commence_time": iso(w.now()), "sniped_at": iso(w.now())}},
            "opener": {"2026-W01": fired}}))
        job = w.checkout()
        w.on_main(w.install)
        self.assertFalse((job / "scripts/odds_api.py").exists())
        self.assertEqual(w.snipe(job=job, script=script), 0, w.log[-2500:])
        self.assertTrue((job / "scripts/odds_api.py").exists(), "never reset")
        for _ in range(2):
            w.snipe(script=script)
        self.assertEqual(w.hits.count("odds"), 1, "the opener fired twice: 3 credits")
        self.assertIn("triggered_at", w.state()["opener"]["2026-W01"])
        self.assertIn("old", w.state()["sniped"])
        return w

    def test_this_merge_rejects_its_opener_push(self):
        self.transition(missed=False)

    def test_this_merge_rejects_its_missed_close_push(self):
        self.assertEqual(self.transition(missed=True).pages(MISSED, "`late`"), 1)

    def test_a_dead_key_or_outage_ends_it_cleanly(self):
        for mode in ("invalid", "500"):
            self.w.mode = mode
            self.assertEqual(self.w.snipe(script=self.old_loop()), 0)


class TestCreditCounterRollover(unittest.TestCase):

    def test_last_months_zero_does_not_block_this_month_for_good(self):
        import fetch_lines
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "usage.json"
            World.write(p, {"_counters": {"month": "2020-01", "month_credits": 500,
                                          "api_remaining": 0, "day": "2020-01-31",
                                          "day_credits": 0}})
            fetch_lines.Usage(str(p)).check(3, 15, force=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
