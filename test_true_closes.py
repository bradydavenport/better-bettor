"""
test_true_closes.py — the true_closes view, on a throwaway local Postgres.

    python3 -m unittest test_true_closes

Starts its own server in a temp folder and deletes it afterwards. It never reads
DATABASE_URL. Skipped where Postgres 18 isn't installed (PG_BIN says where it is).
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts import db

KICK = datetime(2026, 12, 27, 18, tzinfo=timezone.utc)
MARKETS = {"h2h": None, "spreads": -3.0, "totals": 44.5}


def pg_bin():
    for d in (os.getenv("PG_BIN"), "/opt/homebrew/opt/postgresql@18/bin",
              "/usr/lib/postgresql/18/bin", os.path.dirname(shutil.which("initdb") or "")):
        if d and (Path(d) / "initdb").exists():
            return Path(d)
    return None


@unittest.skipUnless(pg_bin(), "Postgres isn't installed here")
class TestTrueCloses(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        # /tmp: a socket path has to stay under about 100 characters.
        cls.td = tempfile.mkdtemp(prefix="tc", dir="/tmp")
        cls.addClassCleanup(shutil.rmtree, cls.td, ignore_errors=True)
        run = dict(check=True, capture_output=True,
                   env={**os.environ, "LC_ALL": "C"})
        subprocess.run([pg_bin() / "initdb", "-D", f"{cls.td}/d", "-U", "t", "-A",
                        "trust", "-N", "-E", "UTF8"], **run)
        subprocess.run([pg_bin() / "pg_ctl", "-D", f"{cls.td}/d", "-w", "-l",
                        f"{cls.td}/log", "-o", f"-k {cls.td} -c listen_addresses=''",
                        "start"], **run)
        cls.addClassCleanup(subprocess.run, [pg_bin() / "pg_ctl", "-D", f"{cls.td}/d",
                                             "-m", "immediate", "stop"], **run)
        cls.url = f"postgresql://t@/postgres?host={cls.td}"

    def setUp(self):
        self.conn = db.connect(self.url)
        self.addCleanup(self.conn.close)
        with self.conn.cursor() as cur:
            cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        self.conn.commit()
        db.apply_schema(self.conn)

    def pull(self, minutes_before, writer="snipe-closes", price=-110, game="g",
             kick=KICK, book="pinnacle", markets=MARKETS):
        """One pull `minutes_before` kickoff (negative: during the game)."""
        at = (KICK - timedelta(minutes=minutes_before)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = [{"fetched_at": at, "last_update": at, "game_id": game,
                 "commence_time": kick.strftime("%Y-%m-%dT%H:%M:%SZ"), "home": "H",
                 "away": "A", "book": book, "market": m, "outcome": o, "price": price,
                 "point": pt, "source": "live", "writer": writer}
                for m, pt in markets.items()
                for o in (("Over", "Under") if m == "totals" else ("H", "A"))]
        db.Writer(self.conn).write_pull(rows, pull_key=db.pull_key(writer, at))

    def closes(self, cols="price, lead_minutes", **where):
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT DISTINCT {cols} FROM true_closes"
                        + (" WHERE " + " AND ".join(f"{k} = %s" for k in where)
                           if where else "") + " ORDER BY 1", list(where.values()))
            got = [tuple(float(x) if hasattr(x, "as_tuple") else x for x in r)
                   for r in cur.fetchall()]
        self.conn.rollback()
        return got

    def test_a_pull_during_the_game_never_shows_up(self):
        self.pull(45, price=-110)
        for late in (0, -1, -30, -150, -210):
            self.pull(late, price=500)
        self.assertEqual(self.closes(), [(-110, 45.0)])
        with self.conn.cursor() as cur:         # and they really were stored
            cur.execute("SELECT count(*) FROM observations WHERE price = 500")
            self.assertEqual(cur.fetchone()[0], 30)

    def test_only_in_play_pulls_means_no_close(self):
        self.pull(-30)
        self.assertEqual(self.closes(), [])

    def test_the_latest_pull_before_kickoff_wins(self):
        for m, price in ((45, -110), (25, -130), (35, -120)):
            self.pull(m, price=price)
        self.assertEqual(self.closes(), [(-130, 25.0)])

    def test_a_retry_missing_a_market_leaves_the_earlier_close(self):
        self.pull(45, price=-110)
        self.pull(35, price=-120, markets={"h2h": None})
        self.assertEqual(self.closes(market="h2h"), [(-120, 35.0)])
        self.assertEqual(self.closes(market="totals"), [(-110, 45.0)])

    def test_only_closing_pulls_count(self):
        for w in ("pull-lines", "opener", "snipe-test", "manual", "unknown"):
            self.pull(20, writer=w, price=500)
        self.assertEqual(self.closes(), [])

    def test_an_old_line_is_not_a_close(self):
        """Thursday's closing pull returns Sunday's games too."""
        self.pull(60 * 65)
        self.pull(90.5)
        self.assertEqual(self.closes(), [])
        self.pull(90, price=-105)
        self.assertEqual(self.closes(), [(-105, 90.0)])

    def test_a_game_that_has_not_kicked_off_has_no_close_yet(self):
        soon = datetime.now(timezone.utc) + timedelta(minutes=30)
        self.pull((KICK - datetime.now(timezone.utc)).total_seconds() / 60, kick=soon)
        self.assertEqual(self.closes(), [])

    def test_one_row_per_game_book_market_and_outcome(self):
        for m, book in ((45, "pinnacle"), (44, "kalshi"), (35, "pinnacle"), (34, "kalshi")):
            self.pull(m, book=book)
        with self.conn.cursor() as cur:
            cur.execute("SELECT count(*), count(DISTINCT (game_id, book, market, outcome)),"
                        " array_agg(DISTINCT is_exchange) FROM true_closes")
            self.assertEqual(cur.fetchone(), (12, 12, [False, True]))

    def test_the_schema_can_be_applied_again(self):
        self.pull(45)
        db.apply_schema(self.conn)
        self.assertEqual(self.closes(), [(-110, 45.0)])

    def test_the_backup_is_unaffected_and_the_view_comes_back_from_the_schema(self):
        self.pull(45)
        env = {**os.environ, "DATABASE_URL": self.url, "PG_BIN": str(pg_bin())}
        out = Path(self.td) / "b"
        r = subprocess.run(["python3", "scripts/db_backup.py", "--out", out, "--tag", "x"],
                           env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("true_closes", r.stdout + r.stderr)
        subprocess.run(["gunzip", out / "x.dump.gz"], check=True)
        with self.conn.cursor() as cur:
            cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        self.conn.commit()
        subprocess.run([pg_bin() / "pg_restore", "-d", self.url, "--no-owner",
                        out / "x.dump"], check=True, capture_output=True)
        db.apply_schema(self.conn)
        self.assertEqual(self.closes(), [(-110, 45.0)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
