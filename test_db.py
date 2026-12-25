"""
test_db.py — the pure logic around the Postgres ledger.

    python -m unittest test_db -v

These cover the parts that can go wrong without a live server: writer resolution,
the identity projection that makes verification meaningful, what happens to a
pull's rows when Postgres does not take them, and the workflow wiring.
"""

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from scripts.db import (
    EXCHANGE_BOOKS,
    TABLES,
    UNKNOWN_WRITER,
    database_url,
    pull_key,
    resolve_writer,
)
from scripts.db_ingest import _iso, group_into_pulls, identity


def row(**kw):
    base = {"fetched_at": "2026-10-13T19:50:15Z", "game_id": "g1", "book": "pinnacle",
            "market": "h2h", "outcome": "Chicago Bears", "price": -110, "point": None,
            "last_update": "2026-10-13T19:49:00Z", "source": "live",
            "writer": "pull-lines"}
    base.update(kw)
    return base


class TestWriterResolution(unittest.TestCase):
    """The one transformation ingestion performs, so it gets its own tests."""

    def test_a_tagged_row_keeps_its_writer(self):
        self.assertEqual(resolve_writer(row(writer="snipe-closes")), "snipe-closes")

    def test_backfill_recovers_its_writer_from_source(self):
        """1,056 committed backfill rows predate the field but say what they are."""
        r = row(source="git_backfill")
        del r["writer"]
        self.assertEqual(resolve_writer(r), "git_backfill")

    def test_legacy_live_rows_are_unknown_not_invented(self):
        """596 live rows carry no writer information at all. Calling them
        'manual' would be fabrication."""
        r = row(source="live")
        del r["writer"]
        self.assertEqual(resolve_writer(r), UNKNOWN_WRITER)

    def test_a_null_writer_is_treated_as_absent(self):
        self.assertEqual(resolve_writer(row(writer=None, source="live")),
                         UNKNOWN_WRITER)

    def test_snipe_test_is_preserved_so_it_stays_out_of_clv(self):
        self.assertEqual(resolve_writer(row(writer="snipe-test")), "snipe-test")


class TestIdentity(unittest.TestCase):
    """What verification compares. A field missing here is a field that could
    drift unnoticed."""

    def test_identity_includes_last_update(self):
        a = identity(row(last_update="2026-10-13T19:49:00Z"))
        b = identity(row(last_update="2026-10-13T19:49:30Z"))
        self.assertNotEqual(a, b, "last_update must be compared — it is the field "
                                  "change-only storage could never reproduce")

    def test_identity_distinguishes_price(self):
        self.assertNotEqual(identity(row(price=-110)), identity(row(price=-111)))

    def test_identity_distinguishes_point(self):
        self.assertNotEqual(identity(row(point=-3.5)), identity(row(point=3.5)))

    def test_point_compares_equal_across_float_and_string(self):
        """Postgres returns numeric; the JSONL holds a float."""
        self.assertEqual(identity(row(point=-3.5)), identity(row(point="-3.5")))

    def test_datetime_and_string_stamps_compare_equal(self):
        dt = datetime(2026, 10, 13, 19, 50, 15, tzinfo=timezone.utc)
        self.assertEqual(identity(row(fetched_at=dt)),
                         identity(row(fetched_at="2026-10-13T19:50:15Z")))

    def test_a_non_utc_datetime_normalizes_before_formatting(self):
        """The bug that made the parity check unable to fail: a Postgres
        datetime in the server's local zone formatted as-is never matched."""
        from datetime import timedelta
        local = datetime(2026, 10, 13, 13, 50, 15,
                         tzinfo=timezone(timedelta(hours=-6)))
        self.assertEqual(_iso(local), "2026-10-13T19:50:15Z")

    def test_identity_includes_writer(self):
        self.assertNotEqual(identity(row(writer="pull-lines")),
                            identity(row(writer="snipe-closes")))


class TestGrouping(unittest.TestCase):

    def test_rows_group_into_one_pull_per_writer_and_stamp(self):
        rows = [row(), row(outcome="Green Bay Packers"),
                row(fetched_at="2026-10-13T20:00:00Z"),
                row(writer="snipe-closes")]
        g = group_into_pulls(rows)
        self.assertEqual(len(g), 3)
        self.assertEqual(len(g[("pull-lines", "2026-10-13T19:50:15Z")]), 2)

    def test_untagged_rows_group_under_their_resolved_writer(self):
        r = row(source="git_backfill")
        del r["writer"]
        g = group_into_pulls([r])
        self.assertEqual(list(g)[0][0], "git_backfill")


class TestPullKey(unittest.TestCase):
    """The key must be the pull's identity, not the run that wrote it.

    An earlier version prefixed migration keys with "migrated:", so a dual-write
    landing before the migration got stored twice under different names — 960
    duplicated observations, caught only by the next day's parity check.
    """

    TS = "2026-10-13T19:50:15Z"

    def test_the_key_is_writer_and_stamp(self):
        self.assertEqual(pull_key("pull-lines", self.TS),
                         "pull-lines:2026-10-13T19:50:15Z")

    def test_a_datetime_and_its_string_form_agree(self):
        dt = datetime(2026, 10, 13, 19, 50, 15, tzinfo=timezone.utc)
        self.assertEqual(pull_key("pull-lines", dt), pull_key("pull-lines", self.TS))

    def test_a_non_utc_datetime_normalizes_first(self):
        from datetime import timedelta
        local = datetime(2026, 10, 13, 13, 50, 15,
                         tzinfo=timezone(timedelta(hours=-6)))
        self.assertEqual(pull_key("pull-lines", local), pull_key("pull-lines", self.TS))

    def test_different_writers_at_the_same_instant_are_different_pulls(self):
        self.assertNotEqual(pull_key("pull-lines", self.TS),
                            pull_key("snipe-closes", self.TS))

    def test_the_key_carries_no_run_scoped_component(self):
        """A run id in here would reintroduce the duplication bug."""
        k = pull_key("pull-lines", self.TS)
        self.assertEqual(k.count(":"), 3, "writer + an ISO stamp, nothing else")
        self.assertTrue(k.startswith("pull-lines:"))


class TestLedgerWriteFailure(unittest.TestCase):
    """There is no second copy, so a failed write must save the rows and be loud."""

    DEAD = "postgresql://nobody@127.0.0.1:1/nope"
    KEY = "snipe-closes:2026-12-25T17:15:11Z"

    def write(self, url, rows=None, **kw):
        import fetch_lines as F
        env = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
        if url:
            env["DATABASE_URL"] = url
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(F, "DB_RETRY_DELAYS", (0, 0)):
            return F.write_ledger([row()] if rows is None else rows,
                                  pull_key=self.KEY, spill_dir=self.dir, **kw)

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = td.name

    def saved(self):
        return [json.loads(l) for f in Path(self.dir).glob("*.jsonl")
                for l in f.read_text().splitlines()]

    def test_an_unreachable_database_fails_and_saves_the_rows(self):
        ok, alarm = self.write(self.DEAD, require=True)
        self.assertFalse(ok)
        self.assertEqual(self.saved(), [row()])
        self.assertIn("db_ingest.py", alarm["body"], "show how to recover")

    def test_the_alarm_never_closes_itself(self):
        """The next good write does not bring these rows back."""
        _, alarm = self.write(self.DEAD)
        self.assertEqual(alarm["state"], "firing")
        self.assertFalse(alarm["auto_close"])
        self.assertEqual(alarm["throttle_hours"], 0, "each failure is its own loss")

    def test_a_missing_url_fails_when_required(self):
        """Issue #7: nothing was attempted, so nothing failed, so nobody knew."""
        ok, alarm = self.write(None, require=True)
        self.assertFalse(ok)
        self.assertEqual(self.saved(), [row()])
        self.assertIn("DATABASE_URL", alarm["body"])

    def test_a_local_run_without_a_database_is_not_a_failure(self):
        self.assertEqual(self.write(None), (True, None))
        self.assertEqual(self.saved(), [])

    def test_a_missing_driver_still_saves_the_rows(self):
        """db.connect() calls sys.exit() when psycopg is not installed."""
        with mock.patch("scripts.db.connect", side_effect=SystemExit("no psycopg")):
            ok, _ = self.write(self.DEAD)
        self.assertFalse(ok)
        self.assertEqual(self.saved(), [row()])

    def test_a_transient_failure_is_retried(self):
        conn = mock.MagicMock()
        with mock.patch("scripts.db.connect", side_effect=[OSError("waking"), conn]), \
                mock.patch("scripts.db.Writer") as w:
            w.return_value.write_pull.return_value = (1, 1)
            self.assertEqual(self.write(self.DEAD), (True, None))
        self.assertEqual(self.saved(), [])

    def test_empty_rows_are_not_a_failure(self):
        self.assertEqual(self.write(self.DEAD, rows=[]), (True, None))


class TestCoverageBaselines(unittest.TestCase):

    RAW = [{"id": "g1", "bookmakers": [{"key": "pinnacle"}]}]

    def test_median_of_each_books_share_of_the_pulls_games(self):
        import fetch_lines as F
        pulls = {1: {"a": {1, 2}, "b": {1}}, 2: {"a": {1, 2}, "b": {1, 2}},
                 3: {"a": {3, 4}, "b": {3}}}
        with mock.patch("scripts.db.connect"), \
                mock.patch("scripts.db.recent_coverage", return_value=pulls):
            self.assertEqual(F.coverage_baselines(), ({"a": 1.0, "b": 0.5}, 3))

    def test_a_missing_book_still_pages_without_baselines(self):
        import fetch_lines as F
        def broken():
            raise OSError("database down")
        recs = {r["label"]: r["state"] for r in
                F.coverage_alarm(self.RAW, ["pinnacle", "fanduel"], broken)}
        self.assertEqual(recs, {"alarm:book-missing-fanduel": "firing",
                                "alarm:book-missing-pinnacle": "clear"})


class TestRestoreCheck(unittest.TestCase):

    def test_differences_are_reported(self):
        from scripts.db_restore_check import compare
        self.assertEqual(compare({"observations": 5}, {"observations": 5}), [])
        self.assertEqual(len(compare({"observations": 5}, {"observations": 4})), 1)
        self.assertEqual(len(compare({"observations": 5, "pulls": 1},
                                     {"observations": 5})), 1)

    def test_an_empty_dump_cannot_pass(self):
        from scripts.db_restore_check import compare
        self.assertTrue(compare({"observations": 0}, {"observations": 0}))


class TestWorkflowWiring(unittest.TestCase):
    """The invariant issue #7 violated.

    DATABASE_URL was wired into the db-* workflows but not the ones that pull, so
    every pull skipped the database silently. Nothing failed, because nothing
    was attempted. A unit test of fetch_lines.py could never have caught that —
    the bug lived entirely in YAML — so this asserts the wiring itself.
    """

    def _fetch_lines_steps(self):
        import yaml
        from pathlib import Path as P
        for f in sorted(P(".github/workflows").glob("*.yml")):
            d = yaml.safe_load(f.read_text())
            for job in (d.get("jobs") or {}).values():
                for st in job.get("steps") or []:
                    run = st.get("run") or ""
                    if "fetch_lines.py" not in run:
                        continue
                    if "--self-test-limiter" in run:
                        continue          # the limiter self-test makes no call
                    env = {**(d.get("env") or {}), **(job.get("env") or {}),
                           **(st.get("env") or {})}
                    yield f.name, (st.get("name") or st.get("id")), run, env

    def test_every_pulling_step_passes_DATABASE_URL(self):
        found = list(self._fetch_lines_steps())
        self.assertTrue(found, "no fetch_lines.py steps found — did the "
                               "workflows move?")
        for fname, step, _run, env in found:
            self.assertIn("DATABASE_URL", env,
                          f"{fname} / {step!r} pulls odds but has no "
                          f"DATABASE_URL in its env — this is issue #7")

    def test_every_pulling_step_passes_require_db(self):
        for fname, step, run, _env in self._fetch_lines_steps():
            self.assertIn("--require-db", run,
                          f"{fname} / {step!r} would skip the ledger "
                          f"silently if the secret went missing")

    def test_unwritten_rows_go_where_the_artifact_upload_looks(self):
        for fname, step, run, _env in self._fetch_lines_steps():
            self.assertIn('--spill-dir "$RUNNER_TEMP/out/unwritten"', run,
                          f"{fname} / {step!r}")
            self.assertIn("path: ${{ runner.temp }}/out\n",
                          (Path(".github/workflows") / fname).read_text())

    def test_nothing_in_ci_touches_the_frozen_archive(self):
        for f in sorted(Path(".github/workflows").glob("*.yml")) + [
                Path("scripts/push_with_replay.sh"), Path("fetch_lines.py")]:
            self.assertNotIn("history.jsonl", f.read_text(), f.name)
            self.assertNotIn("history_backfill", f.read_text(), f.name)

    def test_rosters_deliberately_has_no_database_url(self):
        """fetch_rosters.py writes only data/rosters.json and the schema has no
        personnel tables, so handing that workflow the secret would widen its
        exposure for nothing."""
        import yaml
        from pathlib import Path as P
        d = yaml.safe_load((P(".github/workflows") / "pull-rosters.yml").read_text())
        blob = str(d)
        self.assertNotIn("DATABASE_URL", blob)
        src = (P(".") / "fetch_rosters.py").read_text()
        for token in ("DATABASE_URL", "psycopg", "scripts.db"):
            self.assertNotIn(token, src,
                             f"fetch_rosters.py now references {token} — if it "
                             f"writes to the database, this test and the "
                             f"workflow both need revisiting")


class TestGuards(unittest.TestCase):

    def test_exchange_books(self):
        self.assertEqual(EXCHANGE_BOOKS, frozenset({"kalshi", "novig"}))

    def test_the_backup_allowlist_matches_the_schema(self):
        """db.TABLES is what the public-release guard checks against, so it must
        not drift from db/schema.sql."""
        import re
        from pathlib import Path
        sql = (Path(__file__).parent / "db" / "schema.sql").read_text()
        declared = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", sql))
        self.assertEqual(declared, set(TABLES))

    def test_no_database_url_returns_none_rather_than_raising(self):
        import os
        saved = os.environ.pop("DATABASE_URL", None)
        try:
            self.assertIsNone(database_url())
        finally:
            if saved:
                os.environ["DATABASE_URL"] = saved


if __name__ == "__main__":
    unittest.main(verbosity=2)
