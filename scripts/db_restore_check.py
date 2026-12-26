"""
db_restore_check.py — restore a backup for real and count what came back.

    python3 scripts/db_restore_check.py --dump db-2026-W52.dump.gz \
        --manifest db-2026-W52.manifest.json --target postgresql://localhost/scratch

Postgres holds the only live copy of the ledger, so a dump nobody has restored
is a hope rather than a backup. db-backup.yml runs this before publishing.

--target must be an EMPTY scratch database. It is refused if it already holds
any table, which is also what stops this from ever writing to the real one.
"""

import argparse
import gzip
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import db  # noqa: E402
from scripts.db_backup import pg_tool  # noqa: E402


def compare(expected, got):
    """Human-readable differences between two {table: rows} maps."""
    if not expected.get("observations"):
        return ["the manifest records no observations — nothing was verified"]
    return [f"{t}: dumped {expected.get(t)}, restored {got.get(t)}"
            for t in sorted(set(expected) | set(got))
            if expected.get(t) != got.get(t)]


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dump", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--target", required=True, help="an EMPTY scratch database")
    args = ap.parse_args()

    expected = json.loads(Path(args.manifest).read_text())["rows"]
    tables_sql = ("SELECT n.nspname || '.' || c.relname FROM pg_class c "
                  "JOIN pg_namespace n ON n.oid = c.relnamespace "
                  "WHERE c.relkind IN ('r', 'p') AND n.nspname !~ '^pg_' "
                  "AND n.nspname <> 'information_schema'")
    with db.connect(args.target) as conn:
        existing = [r[0] for r in conn.execute(tables_sql)]
    if existing:
        print(f"::error::REFUSING to restore: the target already holds "
              f"{len(existing)} table(s). Use an empty scratch database.")
        return 1

    with tempfile.TemporaryDirectory() as td:
        raw = Path(td) / "restore.dump"
        with gzip.open(args.dump, "rb") as fi, open(raw, "wb") as fo:
            shutil.copyfileobj(fi, fo)
        r = subprocess.run([pg_tool("pg_restore"), "--exit-on-error", "--no-owner",
                            "-d", args.target, str(raw)],
                           capture_output=True, text=True)
    if r.returncode != 0:
        print(f"::error::pg_restore failed: {r.stderr.strip()[:400]}")
        return 1

    with db.connect(args.target) as conn:
        got = {t.split(".", 1)[1]: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
               for (t,) in conn.execute(tables_sql).fetchall()}
    problems = compare(expected, got)
    if problems:
        print(f"::error::the backup does NOT restore faithfully: {'; '.join(problems)}")
        return 1
    print(f"[ok] restored and matched: "
          f"{', '.join(f'{t} {n:,}' for t, n in sorted(got.items()))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
