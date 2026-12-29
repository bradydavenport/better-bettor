"""
test_empty_odds.py — a pull that brings back nothing, or not enough.

    python3 -m unittest test_empty_odds

Same harness as test_muted_alarms.py: the real workflow steps, a fake odds API, `gh`
and clock. No credits, database or network.
"""

import json
import subprocess
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import fetch_lines
from scripts import close_gate as gate
from scripts import odds_api
from test_muted_alarms import (LINES_FAILED, MISSED, REPO, SNIPE_FAILED, EndToEnd, iso,
                               step, workflow_steps)

EMPTY, PARTIAL, OPENER = odds_api.ALARM_EMPTY, gate.ALARM_PARTIAL, gate.ALARM_OPENER
NO_PIN = "alarm:book-missing-pinnacle"


def drop(gid=None, book=None, market=None):
    """An /odds rewrite: leave out a game, a book, or a book's market.

    `gid`, `book` and `market` narrow it; what they don't name is dropped whole."""
    def change(games):
        out = []
        for g in games:
            if gid in (None, g["id"]):
                if not book:
                    continue
                g["bookmakers"] = [
                    {**b, "markets": [m for m in b["markets"]
                                      if market and m["key"] != market]}
                    if b["key"] == book else b for b in g["bookmakers"]]
                g["bookmakers"] = [b for b in g["bookmakers"] if b["markets"]]
            out.append(g)
        return out
    return change


class Odds(EndToEnd):

    def pulls(self):
        return self.w.hits.count("odds")

    def nfl(self):
        return json.loads(self.w.git(self.w.td / "origin.git", "show", "main:data/nfl.json"))

    def times(self):
        """When each /odds call happened, in minutes from now on."""
        start, at = self.w.now(), []
        inner = self.w.odds

        def record(games):
            at.append(round((self.w.now() - start) / timedelta(minutes=1)))
            return inner(games)
        self.w.odds = record
        return at


class TestCloses(Odds):

    def test_a_complete_close_takes_one_pull(self):
        self.w.game("g", 0.7)
        self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
        self.assertEqual((self.pulls(), self.w.credits), (1, 3))
        self.assertNotIn("partial", self.w.state()["sniped"]["g"])
        self.assertEqual(self.w.issues(open_only=False), [])

    def test_empty_then_back_is_retried_every_minute_for_free(self):
        self.w.game("g", 0.7)
        self.w.script = lambda kind: ("empty" if kind == "odds" and self.pulls() <= 3
                                      else None)
        start = self.w.now()
        self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
        self.assertLess(self.w.now() - start, timedelta(minutes=6))
        self.assertEqual((self.pulls(), self.w.credits), (4, 3))
        self.assertIn("g", self.w.state()["sniped"])
        self.assertEqual(self.w.issues(open_only=False), [], "3 minutes must not page")

    def test_empty_pages_after_5_minutes_then_closes_itself(self):
        self.w.game("g", 0.7)
        self.w.script = lambda kind: ("empty" if kind == "odds" and self.pulls() <= 12
                                      else None)
        start = self.w.now()
        self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
        got = self.w.issues(EMPTY, open_only=False)
        self.assertEqual([(len(got), got[0]["open"])], [(1, False)])
        after = gate._parse(got[0]["createdAt"]) - start
        self.assertTrue(timedelta(minutes=5) <= after <= timedelta(minutes=7), after)
        self.assertEqual(self.w.credits, 3)
        self.assertIn("g", self.w.state()["sniped"])

    def test_two_short_empty_spells_do_not_add_up(self):
        self.w.game("g", 0.7)
        self.w.game("g2", 1.5, home="X", away="Y")
        full = drop("g2")               # g2's own pulls come later
        self.w.odds = lambda games: full(games) if len(self.w.state()["sniped"]) < 1 else games
        self.w.script = lambda kind: ("empty" if kind == "odds" and self.pulls() in
                                      (1, 2, 3, 5, 6, 7) else None)
        self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
        self.assertEqual((self.pulls(), self.w.credits), (8, 6))
        self.assertEqual(self.w.issues(EMPTY, open_only=False), [])

    def test_empty_until_kickoff_is_a_missed_close(self):
        """It used to be marked sniped: green, no line and no issue."""
        self.w.game("g", 0.7)
        self.w.odds_mode = "empty"
        before = self.nfl()
        commits = len(self.w.git(self.w.td / "origin.git", "rev-list", "main").split())
        self.w.snipe()
        self.assertGreater(self.pulls(), 30)
        self.assertEqual(self.w.credits, 0)
        self.assertNotIn("g", self.w.state()["sniped"])
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1, self.w.log[-1500:])
        self.assertEqual(self.w.open_labels(), {MISSED, EMPTY})
        self.assertEqual(self.nfl(), before)
        after = len(self.w.git(self.w.td / "origin.git", "rev-list", "main").split())
        self.assertLessEqual(after - commits, 2, "a commit for every empty reply")

    def test_only_this_game_missing(self):
        """Paid three times, 10 minutes apart, then reported missed. Its slate mate is
        captured by the first."""
        self.w.game("g", 0.7)
        self.w.game("mate", 0.7, home="X", away="Y")
        self.w.odds = drop("g")
        at = self.times()
        self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
        self.assertEqual((len(at), self.w.credits), (3, 9), at)
        for a, b in zip(at, at[1:]):
            self.assertTrue(10 <= b - a <= 12, at)
        self.assertEqual(set(self.w.state()["sniped"]), {"mate"})
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)
        self.assertEqual(self.w.pages(MISSED, "`mate`"), 0)
        self.assertEqual(self.w.pages(MISSED, "No other book's close was saved"), 1)

    def test_a_game_pinnacle_never_lists_names_the_books_that_were_saved(self):
        self.w.game("g", 0.7)
        self.w.game("mate", 0.7, home="X", away="Y")
        self.w.odds = drop("g", "pinnacle")
        self.w.snipe()
        self.assertEqual((self.pulls(), self.w.credits), (3, 9))
        self.assertEqual(self.w.open_labels(), {MISSED}, self.w.log[-1500:])
        body = self.w.issues(MISSED)[0]["body"]
        self.assertIn("pinnacle had no lines", body)
        self.assertIn("from 9 other book(s): ballybet, betmgm", body)

    def test_one_market_missing_ends_as_partial_reported_once(self):
        self.w.game("g", 0.7)
        self.w.odds = drop("g", "pinnacle", "totals")
        self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
        self.assertEqual((self.pulls(), self.w.credits), (3, 9))
        self.assertEqual(self.w.state()["sniped"]["g"]["partial"], ["totals"])
        self.assertEqual(self.w.state()["tries"], {})
        self.w.advance(hours=2)
        self.w.snipe()
        self.assertEqual(self.w.pages(PARTIAL, "missing totals"), 1)
        self.assertEqual(self.w.open_labels(), {PARTIAL}, "it is not a missed close too")

    def test_one_market_missing_then_back(self):
        self.w.game("g", 0.7)
        less = drop("g", "pinnacle", "totals")
        self.w.odds = lambda games: less(games) if self.pulls() == 1 else games
        self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
        self.assertEqual((self.pulls(), self.w.credits), (2, 6))
        self.assertNotIn("partial", self.w.state()["sniped"]["g"])
        self.assertEqual(self.w.issues(open_only=False), [])

    def test_an_unposted_partial_alarm_is_posted_later(self):
        """It is raised once, so if GitHub refuses it nothing else would repeat it."""
        self.w.game("g", 0.15)                      # so the first pull is the last
        self.w.game("later", 1, home="X", away="Y")     # keeps the run alive
        self.w.odds = drop("g", "pinnacle", "totals")
        flag = Path(f"{self.w.issues_file}.nocreate")
        flag.touch()
        self.w.script = lambda kind: (flag.unlink(missing_ok=True) if self.w.hits[-3:]
                                      == ["odds", "events", "events"] else None)
        self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
        self.assertIn("alarm:partial-close failed", self.w.log)
        self.assertEqual(self.w.pages(PARTIAL, "`g`"), 1)

    def test_the_limit_holds_across_runs(self):
        """The count is in the state file, so neither a new run nor one queued on an
        old commit can start it again."""
        self.w.game("g", 0.7)
        self.w.odds = drop("g", "pinnacle")
        queued = self.w.checkout()
        for i in range(12):
            self.w.snipe(NO_POLL="true", job=queued if i == 3 else None)
            self.w.advance(minutes=3)
        self.assertEqual((self.pulls(), self.w.credits), (3, 9))
        self.assertEqual(self.w.state()["tries"]["g"]["paid"], 3)

    def test_a_stale_checkout_adds_to_the_count_on_main(self):
        self.w.game("g", 0.7)
        self.w.odds = drop("g", "pinnacle")
        queued = self.w.checkout()
        self.w.snipe(NO_POLL="true")
        self.w.advance(minutes=11)
        self.w.snipe(NO_POLL="true", job=queued)
        self.assertEqual(self.w.state()["tries"]["g"]["paid"], 2, self.w.log[-1500:])

    def test_a_flexed_game_starts_over(self):
        g = self.w.game("g", 0.7)
        self.w.odds = drop("g", "pinnacle")
        for _ in range(3):
            self.w.snipe(NO_POLL="true")
            self.w.advance(minutes=11)
        g["commence_time"] = iso(self.w.now() + timedelta(hours=4))
        self.w.odds = lambda games: games
        self.w.snipe()
        self.assertEqual(self.pulls(), 4)
        self.assertNotIn("partial", self.w.state()["sniped"]["g"])

    def commits(self):
        return len(self.w.git(self.w.td / "origin.git", "rev-list", "main").split())

    def postponed(self, minutes, odds):
        """Missed and reported, then moved `minutes` past the old kickoff. Runs until
        well after the new one. Returns (credits, commits) spent on it."""
        g = self.w.game("g", 0.3)
        self.w.game("other", 200, home="X", away="Y")
        self.w.odds = drop("g", "pinnacle")
        self.w.snipe()
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)
        g["commence_time"] = iso(self.w.now() + timedelta(minutes=minutes))
        self.w.odds, self.w.credits, commits = odds, 0, self.commits()
        for _ in range(12):
            self.w.script = lambda kind: "500" if self.w.credits > 30 else None
            self.w.snipe()
            self.w.advance(minutes=max(3, minutes / 8))
        return self.w.credits, self.commits() - commits

    def test_postponed_after_a_reported_miss_and_missed_again(self):
        """The report used to wipe the count on every pass: a paid pull every few
        seconds until the new kickoff."""
        credits, commits = self.postponed(90, drop("g", "pinnacle"))
        self.assertEqual(credits, 9)
        self.assertLess(commits, 9, "a commit on every pass")
        self.assertEqual(self.w.pages(MISSED, "`g` (postponed to "), 1)
        self.assertEqual(self.w.pages(MISSED, "`g`"), 2)

    def test_postponed_after_a_reported_miss_then_captured(self):
        self.assertEqual(self.postponed(90, lambda games: games)[0], 3)
        self.assertIn("g", self.w.state()["sniped"])
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)

    def test_a_small_delay_after_a_reported_miss(self):
        """Still worth a pull, but it is the same miss."""
        credits, commits = self.postponed(9, drop("g", "pinnacle"))
        self.assertLessEqual(credits, 3)
        self.assertLess(commits, 6)
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)

    def test_a_kickoff_that_drifts_earlier_is_reported_once(self):
        g = self.w.game("g", 0.3)
        self.w.odds = drop("g", "pinnacle")
        self.w.snipe(NO_POLL="true")
        g["commence_time"] = iso(gate._parse(g["commence_time"]) - timedelta(minutes=8))
        self.w.advance(minutes=20)
        for _ in range(4):
            self.w.snipe(NO_POLL="true")
            self.w.advance(minutes=10)
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)

    def test_a_kickoff_that_drifts_back_does_not_restart_the_count(self):
        """Saved 12 minutes later than listed, reported missed, then ahead again."""
        g = self.w.game("g", 0.4)
        self.w.snipe(DRY_RUN="true")
        late = gate._parse(g["commence_time"])
        g["commence_time"] = iso(late - timedelta(minutes=12))
        self.w.odds = drop("g", "pinnacle")
        self.w.snipe()
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)
        g["commence_time"] = iso(late)
        self.assertGreater(late, self.w.now() + timedelta(minutes=9))
        self.w.script = lambda kind: "500" if self.w.credits > 30 else None
        self.w.snipe()
        self.assertLessEqual(self.w.credits, 9)
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)

    def test_a_push_that_fails_keeps_the_count_and_lands_later(self):
        """The run used to die there, forget what it had paid, and pay again."""
        self.w.game("g", 0.7)
        self.w.game("other", 200, home="X", away="Y")
        self.w.odds = drop("g", "pinnacle")
        self.w.snipe(DRY_RUN="true")            # saves the kickoffs first
        hook = self.w.td / "origin.git/hooks/pre-receive"

        def script(kind):
            if kind == "odds" and self.pulls() == 1:
                self.w.reject_pushes()
            elif kind == "events" and self.w.hits[-3:] == ["odds", "events", "events"]:
                hook.unlink(missing_ok=True)
        self.w.script = script
        self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
        self.assertIn("could not push this pull", self.w.log)
        self.assertEqual((self.pulls(), self.w.credits), (3, 9))
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)

    def test_a_partial_close_whose_push_never_lands_is_not_reported_twice(self):
        self.w.game("g", 0.15)
        self.w.odds = drop("g", "pinnacle", "totals")
        self.w.snipe(DRY_RUN="true")
        self.w.reject_pushes()
        for _ in range(2):
            self.assertEqual(self.w.snipe(NO_POLL="true"), 1)
        self.assertEqual(self.w.pages(PARTIAL, "`g`"), 1)

    def test_too_close_to_kickoff_for_another_try(self):
        self.w.game("g", 0.15)
        self.w.odds = drop("g", "pinnacle", "totals")
        self.w.snipe()
        self.assertEqual(self.pulls(), 1)
        self.assertEqual(self.w.open_labels(), {PARTIAL})

    def test_a_retry_does_not_unmark_or_recount_the_games_already_captured(self):
        self.w.game("g", 0.36)              # so the retry is each game's last chance
        self.w.game("mate", 0.36, home="X", away="Y")
        first, then = drop("g"), drop("mate", "pinnacle", "totals")
        self.w.odds = lambda games: first(games) if self.pulls() == 1 else then(games)
        self.w.snipe()
        self.assertEqual(self.pulls(), 2)
        self.assertEqual({k: r.get("partial") for k, r in self.w.state()["sniped"].items()},
                         {"g": None, "mate": None})
        self.assertEqual(self.w.issues(open_only=False), [])

    def test_a_charged_empty_reply_counts_as_paid(self):
        """The docs promise it is free. If that is ever wrong, it must not be asked for
        again every minute."""
        now = datetime(2026, 12, 27, 17, 20, tzinfo=timezone.utc)
        e = {"id": "g", "commence_time": "2026-12-27T18:00:00Z", "home_team": "H",
             "away_team": "A"}
        state, cap, rep = (self.w.td / n for n in ("s.json", "c.json", "r.json"))
        self.w.write(cap, [e])
        for cost, paid in ((0, None), (3, 1)):
            gate.save_state(state, {}, now, missed={}, opener={}, watch={}, tries={})
            self.w.write(rep, {"at": iso(now), "cost": cost, "games": {}})
            subprocess.run(["python3", "scripts/close_gate.py", "--mark", "--state", state,
                            "--captured", cap, "--reply", rep, "--horizon", iso(now),
                            "--now", iso(now)], cwd=REPO, check=True, capture_output=True)
            got = gate.load_doc(state)["tries"].get("g")
            self.assertEqual(got and got["paid"], paid)

    def test_a_single_shot_run_fails_rather_than_passing_quietly(self):
        self.w.game("g", 0.7)
        self.w.odds_mode = "empty"
        self.assertEqual(self.w.snipe(NO_POLL="true"), 6)
        self.assertEqual(self.w.open_labels(), {SNIPE_FAILED})


class TestNeverMoreThanThree(Odds):
    """One game is paid for at most 3 times per kickoff, whatever goes wrong."""

    def rounds(self, n=12, minutes=4):
        for _ in range(n):
            self.w.snipe()
            self.w.advance(minutes=minutes)

    def test_a_kickoff_that_flips_back_and_forth(self):
        g = self.w.game("g", 2.5)               # a long window, so many flips
        base = gate._parse(g["commence_time"])
        self.w.odds = drop("g", "pinnacle")
        flip = {"n": 0}

        def script(kind):
            if kind == "events":
                flip["n"] += 1
                g["commence_time"] = iso(base + timedelta(minutes=16 * (flip["n"] % 2)))
            return "500" if self.w.credits > 40 else None
        self.w.script = script
        at = self.times()
        self.w.snipe(WINDOW="150")
        self.assertLessEqual(len(at), 6, "two kickoffs, three each")
        self.assertTrue(all(b - a >= 10 for a, b in zip(at, at[1:])), at)

    def test_a_reply_that_never_arrives_is_counted(self):
        """It may have been charged. It used to be forgotten, and paid for every run."""
        self.w.game("g", 0.74)
        self.w.odds_mode = "drop"
        self.rounds()
        self.assertEqual(self.pulls(), 3)
        self.assertEqual(self.w.state()["tries"]["g"]["paid"], 3)
        self.assertTrue(self.w.issues(SNIPE_FAILED, open_only=False))
        self.assertEqual(self.w.open_labels(), {MISSED}, "a later clean run closed it")
        body = self.w.issues(MISSED)[0]["body"]
        self.assertIn("Pulled 3 time(s), 3 of them no use", body)
        self.assertIn("Other books' closes may be in Postgres", body)
        self.assertNotIn("had no lines", body, "nobody knows what it had")

    def test_a_refusal_is_free_and_not_counted(self):
        self.w.game("g", 0.7)
        for mode in ("credits", "500"):
            self.w.odds_mode = mode
            self.w.snipe(NO_POLL="true")
            self.assertEqual(self.w.state()["tries"], {}, mode)

    def test_a_crash_after_paying_is_counted(self):
        def crash(d):
            p, line = d / "fetch_lines.py", "    # Ledger first: straight off"
            self.assertEqual(p.read_text().count(line), 1)
            p.write_text(p.read_text().replace(line, "    raise KeyError\n" + line))
        self.w.on_main(crash)
        self.w.game("g", 0.74)
        self.rounds()
        self.assertEqual((self.pulls(), self.w.credits), (3, 9))
        self.assertNotIn("g", self.w.state()["sniped"], "its rows never reached Postgres")

    def test_a_pull_that_lands_after_kickoff_is_counted(self):
        g = self.w.game("g", 0.1)
        self.w.odds = drop("g", "pinnacle")
        self.w.script = lambda kind: self.w.advance(minutes=7) if kind == "odds" else None
        self.w.snipe(NO_POLL="true")
        g["commence_time"] = iso(self.w.now() + timedelta(minutes=5))
        self.w.snipe(NO_POLL="true")
        self.assertEqual(self.pulls(), 1, "still inside the 10-minute wait")

    def test_staggered_games_cost_no_more_than_their_own_pulls(self):
        """The later game's pulls cover the earlier one again, at no extra charge."""
        self.w.game("g", 0.74)
        self.w.game("h", 1.07, home="X", away="Y")
        g, h = drop("g", "pinnacle"), drop("h", "pinnacle")
        self.w.odds = lambda games: h(g(games))
        self.w.snipe()
        self.assertLessEqual(self.w.credits, 18)
        self.assertEqual({self.w.pages(MISSED, f"`{x}`") for x in "gh"}, {1})


class TestPullLines(Odds):

    def seed(self):
        """A good pull, so there is data to lose, and saved kickoffs."""
        self.w.game("g", 100)
        self.w.snipe(NO_POLL="true")
        job = self.w.checkout()
        self.w.bash(step("pull-lines", id="pull")["run"], job, self.w.tmp(), MARKETS="all")
        self.w.git(job, "add", "data")
        self.w.git(job, "commit", "-qm", "lines")
        self.w.git(job, "push", "-q")
        self.assertEqual(self.nfl()["_meta"]["game_count"], 1)
        self.w.hits.clear()
        self.w.credits = 0

    def pull(self, **env):
        """One pull; returns (exit code, nfl.json as the run left it)."""
        job, tmp = self.w.checkout(), self.w.tmp()
        rc, self.out = self.w.bash(step("pull-lines", id="pull")["run"], job, tmp, **env)
        return rc, json.loads((job / "data/nfl.json").read_text())

    def test_empty_three_times_keeps_the_file_and_fails_the_run(self):
        """It used to leave 0 games and a fresh last-pull time, so nothing noticed."""
        self.seed()
        self.w.odds_mode = "empty"
        rc, doc = self.pull()
        self.assertEqual((rc, self.pulls(), self.w.credits), (6, 3, 0))
        self.assertEqual(doc, self.nfl(), "good lines or the last-pull time overwritten")
        self.assertEqual(self.out["pulled"], "false")
        start = self.w.now()
        self.assertEqual(self.w.pull_lines(), 6)
        self.assertTrue(timedelta(minutes=2) <= self.w.now() - start < timedelta(minutes=3))
        self.assertEqual(self.w.open_labels(), {EMPTY}, "one fault, one issue")
        self.w.odds_mode = None
        self.assertEqual(self.w.pull_lines(), 0, self.w.log[-1500:])
        self.assertEqual(self.w.issues(), [])

    def test_back_on_the_second_try(self):
        self.seed()
        self.w.script = lambda kind: ("empty" if kind == "odds" and self.pulls() == 1
                                      else None)
        self.assertEqual(self.w.pull_lines(), 0, self.w.log[-1500:])
        self.assertEqual((self.pulls(), self.w.credits), (2, 3))
        self.assertEqual(self.w.issues(open_only=False), [])

    def test_the_offseason_is_quiet(self):
        for hours in (None, 24 * 100):       # nothing listed, then only next season
            if hours:
                self.w.game("week1", hours)
            self.w.snipe(NO_POLL="true")
            self.w.hits.clear()
            self.assertEqual(self.w.pull_lines(), 0, self.w.log[-1500:])
            self.assertEqual(self.pulls(), 1)
            self.assertEqual(self.w.issues(open_only=False), [])

    def test_unreadable_kickoffs_are_not_an_offseason(self):
        for body in ("{", "{}", None):
            def change(d, body=body):
                p = d / "data/sniped.json"
                p.unlink(missing_ok=True) if body is None else p.write_text(body)
            self.w.on_main(change)
            self.assertEqual(self.w.pull_lines(), 6)
            self.assertEqual(self.w.open_labels(), {EMPTY})

    def test_missing_pinnacle_games_are_normal(self):
        self.seed()
        self.w.game("h", 100, home="X", away="Y")
        self.w.odds = drop("h", "pinnacle")
        self.assertEqual(self.w.pull_lines(), 0)
        self.assertEqual((self.pulls(), self.w.issues(open_only=False)), (1, []))

    def test_no_pinnacle_at_all_keeps_the_lines_we_have(self):
        """2026-10-19 and 2026-12-14: 11 and 12 games became 0."""
        self.seed()
        old = self.nfl()
        self.w.odds = drop(book="pinnacle")
        self.w.advance(hours=1)
        rc, doc = self.pull()
        self.assertEqual((rc, self.pulls()), (0, 1))
        self.assertEqual(doc["games"], old["games"], "values and their *_at stamps")
        self.assertGreater(doc["_meta"]["last_pull"]["pull-lines"],
                           old["_meta"]["last_pull"]["pull-lines"])
        self.assertEqual(self.w.pull_lines(), 0)
        self.assertEqual(self.w.issues(open_only=False), [])

    def test_a_close_still_alarms_when_pinnacle_is_gone(self):
        self.w.game("g", 0.7)
        self.w.odds = drop(book="pinnacle")
        self.w.snipe()
        self.assertIn(NO_PIN, self.w.open_labels())

    def test_another_book_gone_still_alarms(self):
        self.seed()
        self.w.odds = drop(book="fanduel")
        self.w.pull_lines()
        self.assertEqual(self.w.open_labels(), {"alarm:book-missing-fanduel"})


class TestLookAhead(unittest.TestCase):
    NOW = datetime(2027, 2, 1, 5, 31, tzinfo=timezone.utc)    # after the title games

    def look(self, *hours, days=12):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "s.json"
            p.write_text(json.dumps({"watch": {str(h): {
                "commence_time": iso(self.NOW + timedelta(hours=h))} for h in hours}}))
            return fetch_lines.look_ahead(p, days, self.NOW)

    def test_windows(self):
        self.assertEqual(self.look(100, 200, 24 * 20), (12, 2))
        self.assertEqual(self.look(24 * 13.75), (14, 1), "the Super Bowl")
        self.assertEqual(self.look(24 * 13, 24 * 14.9, 24 * 30), (15, 2))
        self.assertEqual(self.look(24 * 16), (12, 0))
        self.assertEqual(self.look(), (12, 0))
        self.assertEqual(self.look(-5), (12, 0))
        self.assertEqual(self.look(24 * 50, days=0), (0, 1))
        self.assertEqual(self.look(-0.2), (12, 1), "may have drifted 12 minutes")
        self.assertEqual(self.look(-0.3), (12, 0))


class TestPricedMarkets(unittest.TestCase):

    def priced(self, key, *outcomes):
        ev = {"home_team": "H", "away_team": "A"}
        return fetch_lines.priced_markets(ev, {"markets": [{"key": key, "outcomes": [
            dict(zip(("name", "price", "point"), o)) for o in outcomes]}]})

    def test_both_sides_need_a_price_and_a_number(self):
        self.assertEqual(self.priced("h2h", ("H", 1), ("A", 2)), ["h2h"])
        self.assertEqual(self.priced("h2h", ("H", 1)), [])
        self.assertEqual(self.priced("spreads", ("H", 1, -3), ("A", 2, 3)), ["spreads"])
        self.assertEqual(self.priced("spreads", ("H", 1, -3), ("A", 2, None)), [])
        self.assertEqual(self.priced("totals", ("Over", 1, 44), ("Under", 2, 44)), ["totals"])
        self.assertEqual(self.priced("totals", ("Over", None, 44), ("Under", 2, 44)), [])


class TestOpener(Odds):
    """The opener needs one book with half of next week, and never Pinnacle."""

    # Kickoffs in UTC. SUN is the last game of a Sunday; the opener is due 4h later.
    SUN = datetime(2026, 12, 21, 1, 20, tzinfo=timezone.utc)

    def at(self, when):
        self.w.advance(seconds=(when - self.w.now()).total_seconds())

    def kick(self, gid, when):
        g = self.w.game(gid, 0, home=f"H{gid}", away=f"A{gid}")
        g["commence_time"] = iso(when)
        return g

    def sunday(self, last, *later, monday=True):
        """Sunday's last game played and captured, with `later` games on the schedule;
        stops as the opener falls due."""
        self.at(last - timedelta(hours=6))
        self.w.on_main(lambda d: self.w.write(d / "data/nfl.json", {"_meta": {
            "last_pull": {f"pull-lines:{m}": iso(last) for m in gate.MARKETS}},
            "games": []}))
        self.kick("snf", last)
        if monday:
            self.kick("mnf", last + timedelta(hours=23.9))
        for i, when in enumerate(later):
            self.kick(f"n{i}", when)
        self.w.snipe(NO_POLL="true")
        self.w.on_main(lambda d: self.mark(d, "snf"))
        self.w.hits.clear()
        self.w.credits = 0
        self.at(last + timedelta(hours=4, minutes=1))
        self.week = gate.iso_week_key(last.astimezone(gate._et()).date())

    def mark(self, d, gid):
        doc = json.loads((d / "data/sniped.json").read_text())
        doc["sniped"][gid] = {"commence_time": doc["watch"].pop(gid)["commence_time"],
                              "sniped_at": iso(self.w.now())}
        self.w.write(d / "data/sniped.json", doc)

    def week_of(self, last, n):
        """n games from the Thursday after `last` to the Monday after that."""
        first = last + timedelta(days=4)
        return [first + timedelta(hours=6 * i) for i in range(n)]

    def rec(self):
        return self.w.state()["opener"][self.week]

    def quiet_and_done(self, credits=3):
        self.assertEqual(self.w.snipe(), 0, self.w.log[-2000:])
        self.first = self.w.log
        self.assertIn("triggered_at", self.rec(), self.w.log[-2000:])
        self.assertNotIn("incomplete", self.rec())
        self.assertEqual(self.w.credits, credits)
        self.assertEqual(self.w.issues(open_only=False), [])
        self.w.snipe()
        self.assertEqual(self.w.credits, credits, "it fired twice")

    def test_pinnacle_missing_from_every_game_is_fine(self):
        self.sunday(self.SUN, *self.week_of(self.SUN, 14))
        self.w.odds = drop(book="pinnacle")
        self.quiet_and_done()

    def only(self, book, n):
        """One book has n of next week's games; nobody else has any."""
        def change(games):
            for g in games:
                if g["id"].startswith("n"):
                    has = int(g["id"][1:]) < n
                    g["bookmakers"] = [b for b in g["bookmakers"]
                                       if has and b["key"] == book]
            return games
        return change

    def test_half_is_enough_from_any_one_book(self):
        self.sunday(self.SUN, *self.week_of(self.SUN, 14))
        self.w.odds = self.only("betmgm", 7)
        # Pinnacle and co. having only Monday's game is not a missing book.
        self.quiet_and_done()

    def test_less_than_half_is_retried_reported_once_and_stopped(self):
        self.sunday(self.SUN, *self.week_of(self.SUN, 14))
        self.w.odds = self.only("betmgm", 6)
        at = self.times()
        for _ in range(9):
            self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
            self.w.advance(minutes=5)
        self.assertEqual((self.pulls(), self.w.credits), (3, 9))
        self.assertTrue(all(b - a >= 10 for a, b in zip(at, at[1:])), at)
        self.assertIn("betmgm has 6 of next week's 14", self.rec()["incomplete"])
        self.assertEqual(self.w.pages(OPENER, "betmgm has 6"), 1)
        self.assertEqual(self.w.open_labels(), {OPENER})
        self.assertEqual(self.w.state()["tries"], {})

    def test_two_books_with_a_third_each_do_not_add_up(self):
        self.sunday(self.SUN, *self.week_of(self.SUN, 12))

        def split(games):
            for g in games:
                if g["id"].startswith("n"):
                    i = int(g["id"][1:])
                    want = "betmgm" if i < 4 else "fanduel" if i < 8 else None
                    g["bookmakers"] = [b for b in g["bookmakers"] if b["key"] == want]
            return games
        self.w.odds = split
        self.w.snipe()
        self.assertNotIn("triggered_at", self.rec())

    def test_only_mondays_game_back_is_not_an_opener(self):
        self.sunday(self.SUN, *self.week_of(self.SUN, 14))
        self.w.odds = lambda games: [g for g in games if g["id"] == "mnf"]
        self.w.snipe()
        self.assertNotIn("triggered_at", self.rec())
        self.w.odds = lambda games: games
        self.w.advance(minutes=11)
        self.quiet_and_done(credits=6)

    def test_empty_then_back(self):
        self.sunday(self.SUN, *self.week_of(self.SUN, 14))
        self.w.script = lambda kind: ("empty" if kind == "odds" and self.pulls() <= 3
                                      else None)
        self.quiet_and_done()

    def test_empty_for_good_stops_after_45_minutes(self):
        self.sunday(self.SUN, *self.week_of(self.SUN, 14))
        self.w.odds_mode = "empty"
        start = self.w.now()
        self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
        took = self.w.now() - start
        self.assertTrue(timedelta(minutes=45) <= took <= timedelta(minutes=50), took)
        self.assertEqual(self.w.credits, 0)
        self.assertEqual(self.w.open_labels(), {EMPTY, OPENER})
        self.assertIn("incomplete", self.rec())

    def rounds(self, n, minutes=10):
        for _ in range(n):
            self.w.snipe()
            self.w.advance(minutes=minutes)

    def test_replies_that_never_arrive_stop_at_three(self):
        """Every run used to pay again, with nothing to end it: 18 credits an hour."""
        self.sunday(self.SUN, *self.week_of(self.SUN, 14))
        self.w.odds_mode = "drop"
        self.rounds(8)
        self.assertEqual(self.pulls(), 3)
        self.assertIn("incomplete", self.rec())
        self.assertTrue(self.w.issues(SNIPE_FAILED, open_only=False))
        self.assertIn(OPENER, self.w.open_labels())

    def test_no_opener_is_paid_for_while_nothing_can_be_saved(self):
        self.sunday(self.SUN, *self.week_of(self.SUN, 14))
        self.w.reject_pushes()
        self.rounds(3)
        self.assertEqual(self.pulls(), 0)
        self.assertEqual(self.w.open_labels(), {SNIPE_FAILED})
        (self.w.td / "origin.git/hooks/pre-receive").unlink()
        self.assertEqual(self.w.snipe(), 0, self.w.log[-1500:])
        self.assertIn("triggered_at", self.rec())
        self.assertEqual(self.w.credits, 3)

    def test_pushes_that_break_after_the_first_save_cost_one_pull(self):
        """That pull's count is lost, so the next one must not be paid for either."""
        self.sunday(self.SUN, *self.week_of(self.SUN, 14))
        less = self.only("betmgm", 2)

        def break_pushes(games):                # after asked_at was saved
            self.w.reject_pushes()
            return less(games)
        self.w.odds = break_pushes
        self.rounds(8, minutes=4)
        self.assertEqual(self.pulls(), 1)
        self.assertEqual(self.w.open_labels(), {SNIPE_FAILED})
        self.assertIn("no opener pull while", self.w.log)

    def test_an_outage_costs_nothing_and_the_opener_still_lands(self):
        self.sunday(self.SUN, *self.week_of(self.SUN, 14))
        self.w.odds_mode = "500"
        self.rounds(16)                         # over two and a half hours
        self.assertNotIn("triggered_at", self.rec())
        self.assertEqual(self.w.credits, 0)
        self.w.odds_mode = None
        self.w.snipe()
        self.assertIn("triggered_at", self.rec())
        self.assertNotIn("incomplete", self.rec())
        self.assertEqual(self.w.credits, 3)

    def test_an_outage_then_empty_still_gets_45_minutes(self):
        """Time spent unable to ask must not use up the time for empty replies."""
        self.sunday(self.SUN, *self.week_of(self.SUN, 14))
        self.w.odds_mode = "500"
        self.rounds(6)
        self.w.odds_mode, asked = None, self.pulls()
        self.w.script = lambda kind: ("empty" if kind == "odds"
                                      and self.pulls() <= asked + 5 else None)
        self.w.snipe()
        self.assertIn("triggered_at", self.rec())
        self.assertNotIn("incomplete", self.rec())
        self.assertEqual(self.w.credits, 3)

    def test_a_lost_reply_with_no_listed_games_is_not_an_opener(self):
        self.sunday(self.CHAMP_SUN, monday=False)
        self.w.odds_mode = "drop"
        self.assertEqual(self.w.snipe(), 1)
        self.assertNotIn("triggered_at", self.rec())
        self.assertEqual(self.w.state()["tries"][f"opener:{self.week}"]["paid"], 1)

    # ---- playoffs: the 2026 season's own calendar ---- #

    WILD_CARD = [datetime(2027, 1, 16, 21, 30, tzinfo=timezone.utc) + timedelta(hours=h)
                 for h in (0, 3.75, 20.5, 24, 27.75, 51.75)]          # Sat to Monday
    CHAMP_SUN = datetime(2027, 1, 31, 23, 30, tzinfo=timezone.utc)
    SUPER_BOWL = datetime(2027, 2, 14, 23, 30, tzinfo=timezone.utc)

    def test_wild_card_slate_with_half_posted(self):
        last = datetime(2027, 1, 11, 1, 20, tzinfo=timezone.utc)
        self.sunday(last, *self.WILD_CARD, monday=False)
        self.w.odds = self.only("draftkings", 3)
        self.quiet_and_done()

    def test_conference_championships_two_games(self):
        last = datetime(2027, 1, 24, 23, 30, tzinfo=timezone.utc)
        self.sunday(last, self.CHAMP_SUN - timedelta(hours=3.5), self.CHAMP_SUN,
                    monday=False)
        self.w.odds = self.only("draftkings", 1)
        self.quiet_and_done()

    def test_one_listed_game_with_no_lines_is_incomplete(self):
        last = datetime(2027, 1, 24, 23, 30, tzinfo=timezone.utc)
        self.sunday(last, self.CHAMP_SUN, monday=False)
        self.w.odds = self.only("draftkings", 0)
        self.w.snipe()
        self.assertNotIn("triggered_at", self.rec())

    def test_the_super_bowl_two_weeks_out(self):
        """13.8 days ahead: a 12-day pull would come back empty and page."""
        self.sunday(self.CHAMP_SUN, self.SUPER_BOWL, monday=False)
        self.quiet_and_done()
        self.assertIn("1 of next week's 1 listed games", self.first)
        self.assertEqual(self.nfl()["_meta"]["game_count"], 1)
        for day in range(1, 14):          # and the daily pulls through the gap
            self.at(self.CHAMP_SUN + timedelta(days=day, hours=-10))
            self.assertEqual(self.w.pull_lines(), 0, (day, self.w.log[-1500:]))
            self.assertEqual(self.w.issues(open_only=False), [])

    def test_the_super_bowl_not_listed_yet(self):
        self.sunday(self.CHAMP_SUN, monday=False)
        self.quiet_and_done(credits=0)

    def test_after_the_super_bowl(self):
        """Nothing left but, perhaps, next season."""
        self.sunday(self.SUPER_BOWL, self.SUPER_BOWL + timedelta(days=207), monday=False)
        self.quiet_and_done(credits=0)
        self.assertIn("opener check skipped", self.first)


class TestNextSlate(unittest.TestCase):

    def slate(self, sunday, *kicks):
        ev = [{"id": k, "commence_time": k} for k in kicks]
        return [e["id"] for e in gate.next_slate(
            ev, sunday, datetime.combine(sunday, datetime.max.time(), timezone.utc))]

    def test_weeks_are_tuesday_to_monday_eastern(self):
        s = date(2026, 12, 20)
        mon, tue = "2026-12-22T01:15:00Z", "2026-12-22T22:00:00Z"
        next_mon, thu = "2026-12-29T01:15:00Z", "2027-01-01T01:15:00Z"
        self.assertEqual(self.slate(s, mon, tue, next_mon, thu), [tue, next_mon])
        self.assertEqual(self.slate(s, mon, thu), [thu], "an empty week is stepped over")
        self.assertEqual(self.slate(s, mon), [])
        self.assertEqual(self.slate(s, "2027-01-08T01:15:00Z"), [])

    def test_the_autumn_clock_change(self):
        s = date(2026, 11, 1)
        self.assertEqual(self.slate(s, "2026-11-03T04:59:00Z", "2026-11-03T05:01:00Z"),
                         ["2026-11-03T05:01:00Z"])


class TestMergeTries(unittest.TestCase):

    def test_the_higher_count_wins_and_settled_ones_go(self):
        a = {"tries": {"g": {"paid": 2, "last_at": "1"}, "s": {"paid": 1},
                       "opener:W1": {"paid": 1}, "opener:W2": {"paid": 1}}}
        b = {"tries": {"g": {"paid": 1, "last_at": "9"}}, "sniped": {"s": {}},
             "opener": {"W1": {"triggered_at": "x"}, "W2": {}}}
        for got in (gate.merge_docs(a, b), gate.merge_docs(b, a)):
            self.assertEqual({k: r["paid"] for k, r in got["tries"].items()},
                             {"g": 2, "opener:W2": 1})

    def test_a_moved_kickoffs_newer_count_wins(self):
        old = {"tries": {"g": {"paid": 3, "last_at": "1",
                               "commence_time": "2026-12-27T18:00:00Z"}}}
        new = {"tries": {"g": {"paid": 1, "last_at": "2",
                               "commence_time": "2026-12-27T21:00:00Z"}}}
        for got in (gate.merge_docs(old, new), gate.merge_docs(new, old)):
            self.assertEqual(got["tries"]["g"]["paid"], 1)

    def test_a_kickoff_that_moved_earlier_keeps_the_later_ones_count(self):
        a = {"tries": {"g": {"paid": 1, "last_at": "2027-01-10T17:30:00Z",
                             "commence_time": "2027-01-10T18:16:00Z"}}}
        b = {"tries": {"g": {"paid": 3, "last_at": "2027-01-10T17:40:00Z",
                             "commence_time": "2027-01-10T18:00:00Z"}}}
        for got in (gate.merge_docs(a, b), gate.merge_docs(b, a)):
            self.assertEqual(got["tries"]["g"], a["tries"]["g"])

    def test_a_reported_miss_settles_only_its_own_kickoff(self):
        early, late = ({"commence_time": f"2026-12-27T{h}:00:00Z", "reported_at": r}
                       for h, r in (("18", "1"), ("21", "2")))
        doc = {"tries": {"g": {**late, "paid": 2}}, "watch": {"g": late}}
        got = gate.merge_docs(doc, {"missed": {"g": early}})
        self.assertEqual((list(got["tries"]), list(got["watch"])), (["g"], ["g"]))
        for a, b in ((early, late), (late, early)):
            got = gate.merge_docs({**doc, "missed": {"g": a}}, {"missed": {"g": b}})
            self.assertEqual(got["watch"], {})
            self.assertEqual(got["tries"]["g"]["paid"], 2, "a miss never erases a count")

    def test_a_whole_close_beats_a_partial_one(self):
        a = {"sniped": {"g": {"sniped_at": "1", "partial": ["totals"]}}}
        b = {"sniped": {"g": {"sniped_at": "2"}}}
        for got in (gate.merge_docs(a, b), gate.merge_docs(b, a)):
            self.assertNotIn("partial", got["sniped"]["g"])


class TestRehearsalCheck(Odds):
    """The step that proves a rehearsal left the real snipe state alone."""

    def check(self, job):
        return self.w.bash(step("snipe-closes", name="Prove the rehearsal left the real "
                                "snipe state alone")["run"], job, self.w.tmp())[0]

    def rehearse(self, job):
        self.w.game("g", 0.7)
        self.w.snipe(job=job, TEST_MODE="true", PRACTICE="true", NO_POLL="true")
        self.assertGreater(self.pulls(), 0)

    def leak(self, job):
        self.w.write(job / "data/sniped.json", {"sniped": {"LEAK": {}}})

    def test_clean_after_a_pull_was_committed_and_pushed(self):
        job = self.w.checkout()
        self.rehearse(job)
        self.assertEqual(self.check(job), 0, self.w.log[-800:])
        self.assertIn("in all 1 commit(s)", self.w.log)

    def test_clean_on_a_branch_with_no_origin_main(self):
        job = self.w.checkout()
        self.w.git(job, "switch", "-qc", "fix/x")
        self.w.git(job, "update-ref", "-d", "refs/remotes/origin/main")
        self.assertEqual(self.check(job), 0, self.w.log[-800:])

    def test_a_real_snipe_arriving_through_a_reset_is_not_a_leak(self):
        job = self.w.checkout()
        self.w.on_main(self.leak)
        self.rehearse(job)
        self.assertIn("[replay]", self.w.log)
        self.assertEqual(self.check(job), 0, self.w.log[-800:])

    def test_a_replay_leaves_mains_state_exactly_as_it_was(self):
        """An older checkout can know of things main has since pruned."""
        self.w.on_main(lambda d: self.w.write(d / "data/sniped.json", {
            "sniped": {"old": {"sniped_at": "1"}}, "watch": {}}))
        job = self.w.checkout()
        self.w.on_main(lambda d: self.w.write(d / "data/sniped.json",
                                              {"sniped": {}, "watch": {}}))
        self.rehearse(job)
        self.assertIn("[replay]", self.w.log)
        self.assertEqual(self.check(job), 0, self.w.log[-800:])
        self.assertEqual(self.w.state()["sniped"], {})

    def test_every_kind_of_leak_is_caught(self):
        for how in ("edited", "staged", "committed", "pushed", "pushed then reset"):
            with self.subTest(how):
                job = self.w.checkout()
                self.leak(job)
                doc = json.loads((job / "data/sniped.json").read_text())
                doc["sniped"][how] = {}
                self.w.write(job / "data/sniped.json", doc)
                if how != "edited":
                    self.w.git(job, "add", "-A")
                if how not in ("edited", "staged"):
                    self.w.git(job, "commit", "-qm", "leak")
                if how.startswith("pushed"):
                    self.w.git(job, "push", "-q")
                if how.endswith("reset"):
                    self.w.git(job, "reset", "-q", "--hard", "HEAD~1")
                self.assertEqual(self.check(job), 1, how)

    def test_it_runs_after_a_failure_too(self):
        self.assertIn("always()", step("snipe-closes", name="Prove the rehearsal left the "
                                       "real snipe state alone")["if"])

    def test_a_rehearsal_does_not_page_about_scratch_closes(self):
        self.w.game("g", 0.15)
        self.w.odds = drop("g", "pinnacle", "totals")
        self.w.snipe(TEST_MODE="true", PRACTICE="true")
        self.assertIn("partial close: Kansas City Chiefs", self.w.log)
        self.assertEqual(self.w.issues(PARTIAL, open_only=False), [])


BEFORE = "ddbb237"        # main just before this change


class TestOldLoop(Odds):
    """A sniper running when this merges keeps its loop and may get these scripts."""

    def old_loop(self):
        r = subprocess.run(["git", "show", BEFORE + ":.github/workflows/snipe-closes.yml"],
                           cwd=REPO, capture_output=True, text=True)
        if r.returncode:
            self.skipTest("the pre-change commit is not in this clone")
        return next(s["run"] for s in workflow_steps("", r.stdout) if s.get("id") == "snipe")

    def test_it_works_as_it_did_before(self):
        self.w.game("g", 0.7)
        for odds_mode in (None, "empty"):
            self.w.odds_mode = odds_mode
            self.assertEqual(self.w.snipe(script=self.old_loop()), 0, self.w.log[-1500:])
            self.assertIn("g", self.w.state()["sniped"])
            self.w.game("g2", 2, home="X", away="Y")

    def test_its_late_pull_is_a_miss_not_a_close(self):
        self.w.game("g", 0.1)
        self.w.script = lambda kind: self.w.advance(minutes=10) if kind == "odds" else None
        self.w.snipe(script=self.old_loop())
        self.assertNotIn("g", self.w.state()["sniped"])
        self.assertEqual(self.w.pages(MISSED, "`g`"), 1)

    def test_it_respects_a_count_already_saved(self):
        self.w.game("g", 0.7)
        self.w.odds = drop("g", "pinnacle")
        self.w.snipe(NO_POLL="true")
        self.w.snipe(script=self.old_loop(), NO_POLL="true")
        self.assertEqual(self.pulls(), 1)
        self.assertEqual(self.w.state()["tries"]["g"]["paid"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
