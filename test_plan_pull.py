"""
test_plan_pull.py — market selection, the backup guard, and what they read.

    python -m unittest test_plan_pull -v

Two green-run failures this pins down: the daily pull skipping because something
else had pulled recently, and a run quietly taking the wrong day's markets.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import yaml

from scripts.last_pull import MARKETS, OriginError, by_market, read_origin, record
from scripts.plan_pull import (
    DRIFT_MARKETS,
    NEEDS,
    OPENER_MARKETS,
    choose_markets,
    due_at,
    plan,
)

REPO = Path(__file__).resolve().parent
WORKFLOW = yaml.safe_load((REPO / ".github/workflows/pull-lines.yml").read_text())
CRON = WORKFLOW[True]["schedule"][0]["cron"]     # YAML reads the key `on` as True


def at(day, hhmm):
    """December 2026. The 21st is a Monday."""
    h, m = hhmm.split(":")
    return datetime(2026, 12, day, int(h), int(m), 25, tzinfo=timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


MON, TUE, WED = at(21, "13:07"), at(22, "13:07"), at(23, "13:07")


class TestMarketSelection(unittest.TestCase):

    def test_monday_takes_all_three(self):
        for override in ("", "auto", "AUTO"):
            self.assertEqual(choose_markets(override, MON)[0], OPENER_MARKETS)

    def test_tuesday_is_a_drift_pull(self):
        self.assertEqual(choose_markets("", TUE)[0], DRIFT_MARKETS)

    def test_exactly_one_day_a_week_is_the_opener(self):
        got = [choose_markets("auto", MON + timedelta(days=d))[0] for d in range(7)]
        self.assertEqual(got, [OPENER_MARKETS] + [DRIFT_MARKETS] * 6)

    def test_explicit_override_wins_on_any_day(self):
        for day in (MON, TUE):
            self.assertEqual(choose_markets("total", day)[0], "total")
            self.assertEqual(choose_markets("  ml,spread ", day)[0], "ml,spread")

    def test_needs_match_what_fetch_lines_will_record(self):
        from fetch_lines import parse_markets
        for choice, needs in NEEDS.items():
            self.assertEqual(parse_markets(choice).split(","), list(needs))


class TestDueAt(unittest.TestCase):

    def test_same_day_and_after_midnight(self):
        self.assertEqual(iso(due_at("7 13 * * *", at(22, "18:00"))), "2026-12-22T13:07:00Z")
        self.assertEqual(iso(due_at("7 13 * * *", at(23, "11:42"))), "2026-12-22T13:07:00Z")
        self.assertEqual(iso(due_at("7 13 * * *", at(22, "13:07"))), "2026-12-22T13:07:00Z")

    def test_anything_but_a_daily_cron_is_unknown(self):
        for bad in ("", None, "7 13 * * 2", "*/15 * * * *", "99 13 * * *", "junk"):
            self.assertIsNone(due_at(bad, WED), bad)

    def test_the_real_cron_is_understood(self):
        self.assertIsNotNone(due_at(CRON, WED), CRON)


class TestPlan(unittest.TestCase):

    def plan(self, now, *pulls, schedule=CRON, override=""):
        """(markets, skip) after pull-lines made `pulls` [(when, markets)]."""
        last = {"snipe-closes": iso(now)}
        for when, markets in pulls:
            last = record(last, "pull-lines", markets, iso(when))
        markets, _, skip, _ = plan(override, schedule, now,
                                   read=lambda _: {"_meta": {"last_pull": last}})
        return markets, skip

    def test_the_doorbell_is_never_skipped(self):
        for minutes in (0, 1, 90, 600):
            self.assertEqual(
                self.plan(WED, (WED - timedelta(minutes=minutes), MARKETS), schedule=""),
                (DRIFT_MARKETS, False))

    def test_the_doorbell_does_not_even_look(self):
        def boom(_):
            raise AssertionError("a dispatched run must not depend on this read")
        self.assertFalse(plan("", "", WED, read=boom)[2])

    def test_backup_skips_once_the_doorbell_pulled(self):
        self.assertTrue(self.plan(at(22, "19:52"), (TUE, NEEDS[DRIFT_MARKETS]))[1])

    def test_backup_after_midnight_still_belongs_to_yesterday(self):
        """2026-12-01 03:44: it pulled, and that day's real pull then skipped."""
        self.assertTrue(self.plan(at(23, "03:44"), (TUE, NEEDS[DRIFT_MARKETS]))[1])

    def test_backup_pulls_when_the_doorbell_never_came(self):
        yesterday = (MON, MARKETS)
        self.assertFalse(self.plan(at(22, "17:00"), yesterday)[1])
        self.assertFalse(self.plan(at(23, "04:00"), yesterday)[1])

    def test_backup_pulls_after_only_a_totals_pull(self):
        self.assertFalse(self.plan(at(22, "17:00"), (MON, MARKETS),
                                   (at(22, "14:00"), ["totals"]))[1])

    def test_two_partial_pulls_can_cover_it_together(self):
        self.assertTrue(self.plan(at(22, "17:00"), (at(22, "14:00"), ["h2h"]),
                                  (at(22, "15:00"), ["spreads"]))[1])

    def test_mondays_backup_gets_totals_even_on_tuesday(self):
        self.assertEqual(self.plan(at(22, "04:00"), (at(20, "13:07"), MARKETS)),
                         (OPENER_MARKETS, False))
        self.assertEqual(self.plan(at(22, "04:00"), (MON, NEEDS[DRIFT_MARKETS])),
                         (OPENER_MARKETS, False), "the opener's totals are missing")

    def test_tuesdays_backup_is_a_drift_pull_even_on_wednesday(self):
        self.assertEqual(self.plan(at(23, "04:00"), (MON, MARKETS)),
                         (DRIFT_MARKETS, False))

    def test_another_writer_does_not_count(self):
        last = record({}, "snipe-closes", MARKETS, iso(TUE))
        self.assertFalse(plan("", CRON, at(22, "19:00"),
                              read=lambda _: {"_meta": {"last_pull": last}})[2])

    def test_not_knowing_means_pull(self):
        def unreadable(_):
            raise OriginError("no network")
        old_map = {"_meta": {"last_pull": {"pull-lines": iso(TUE)}}}
        for name, read in (("unreadable", unreadable), ("old map", lambda _: old_map),
                           ("list", lambda _: []), ("no meta", lambda _: {}),
                           ("null", lambda _: {"_meta": {"last_pull": None}})):
            self.assertFalse(plan("", CRON, at(22, "19:00"), read=read)[2], name)
        covered = {"_meta": {"last_pull": record({}, "pull-lines", MARKETS, iso(TUE))}}
        self.assertFalse(plan("", "0 */6 * * *", at(22, "19:00"),
                              read=lambda _: covered)[2], "unknown cron")


class TestRecord(unittest.TestCase):

    def test_a_partial_pull_moves_only_its_own_market(self):
        a = record({"snipe-closes": "s"}, "pull-lines", MARKETS, "t1")
        b = record(a, "pull-lines", ["totals"], "t2")
        self.assertEqual(by_market(b, "pull-lines"),
                         {"h2h": "t1", "spreads": "t1", "totals": "t2"})
        self.assertEqual((b["pull-lines"], b["snipe-closes"]), ("t2", "s"))

    def test_first_write_after_the_upgrade_keeps_the_old_stamp(self):
        """Otherwise the switch would page for totals until the next Monday."""
        b = record({"pull-lines": "t0"}, "pull-lines", ["h2h", "spreads"], "t1")
        self.assertEqual(by_market(b, "pull-lines"),
                         {"h2h": "t1", "spreads": "t1", "totals": "t0"})

    def test_fetch_lines_writes_the_keys(self):
        import fetch_lines as F
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "nfl.json"
            out.write_text(json.dumps({"_meta": {"last_pull": {
                "pull-lines:h2h": "old", "pull-lines": "old"}}, "games": []}))
            usage = F.Usage(path=f"{td}/usage-ledger.json")
            with mock.patch.object(F, "Usage", lambda: usage), \
                    mock.patch.object(F, "USAGE_FILE", f"{td}/usage-ledger.json"), \
                    mock.patch.object(F.TheOddsAPIAdapter, "fetch_raw",
                                      lambda *a, **k: []), \
                    mock.patch.dict(os.environ, {"ODDS_API_KEY": "x"}), \
                    mock.patch.object(sys, "argv", [
                        "fetch_lines.py", "--markets", "total", "--merge", "--no-db",
                        "--no-render", "--force", "--writer", "pull-lines",
                        "--out", str(out)]):
                F.main()
            last = json.loads(out.read_text())["_meta"]["last_pull"]
            self.assertEqual(last["pull-lines:h2h"], "old")
            self.assertNotEqual(last["pull-lines:totals"], "old")
            self.assertEqual(last["pull-lines:totals"], last["pull-lines"])


class TestReadOrigin(unittest.TestCase):
    """A queued run's checkout predates the pull it queued behind."""

    def test_sees_a_commit_made_after_the_checkout_and_fails_loudly(self):
        def git(*a, cwd):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],
                           cwd=cwd, check=True, capture_output=True)
        with tempfile.TemporaryDirectory() as td:
            up, work = Path(td) / "up", Path(td) / "work"
            up.mkdir()
            git("init", "-q", "-b", "main", cwd=up)
            (up / "f.json").write_text('"before"')
            git("add", ".", cwd=up)
            git("commit", "-qm", "a", cwd=up)
            git("clone", "-q", "--depth=1", f"file://{up}", str(work), cwd=td)
            (up / "f.json").write_text('"after"')
            git("commit", "-qam", "b", cwd=up)
            def ref():
                return subprocess.run(["git", "rev-parse", "origin/main"], cwd=work,
                                      capture_output=True, text=True).stdout
            before = ref()
            self.assertEqual(read_origin("f.json", cwd=work), "after")
            self.assertEqual(ref(), before, "a rehearsal diffs against origin/main")
            with self.assertRaises(OriginError):
                read_origin("nope.json", delay=0, cwd=work)
            up.rename(Path(td) / "gone")
            with self.assertRaises(OriginError, msg="must not serve the old copy"):
                read_origin("f.json", delay=0, cwd=work)


class TestWorkflowWiring(unittest.TestCase):
    """Without SCHEDULE every backup looks dispatched, and would always pull."""

    def test_the_plan_step_is_told_what_started_it(self):
        step = next(s for s in WORKFLOW["jobs"]["pull"]["steps"] if s.get("id") == "plan")
        self.assertEqual(step["env"]["SCHEDULE"], "${{ github.event.schedule }}")
        self.assertIn('--schedule "$SCHEDULE"', step["run"])
        self.assertEqual(step["env"]["MARKETS_OVERRIDE"],
                         "${{ github.event.inputs.markets }}")
        self.assertIn('--override "$MARKETS_OVERRIDE"', step["run"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
