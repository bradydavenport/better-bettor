"""
db_ingest.py — load ledger rows from JSONL into Postgres, and prove they landed.

    python3 scripts/db_ingest.py unwritten/*.jsonl
    python3 scripts/db_ingest.py --verify-only data/history.jsonl data/history_backfill.jsonl

Two uses. When a pull cannot reach Postgres, fetch_lines.py saves its rows as
JSONL and the workflow uploads them as an artifact: this is how they get in. And
it checks (or, into an empty database with --apply-schema, reloads) the frozen
archive.

Safe to repeat. A pull's identity is db.pull_key(writer, fetched_at), the same key
the live writer derives, so a pull already in Postgres is skipped. Do not give
this path a key of its own: an earlier version prefixed "migrated:" and stored
960 observations twice.

Verification compares whole rows as multisets, not counts. Rows in Postgres that
are not in the files are expected; rows in the files that are not in Postgres
fail the run.
"""

import argparse
import collections
import json
import sys
from datetime import timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import db  # noqa: E402


def load_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines()
            if line.strip()]


def _iso(v):
    """Normalize a timestamp to a comparable string from either side."""
    if v is None:
        return None
    if hasattr(v, "strftime"):
        return v.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    s = str(v).strip()
    return s.replace("+00:00", "Z") if s else None


def identity(r):
    """The tuple both sides must agree on, exactly."""
    pt = r.get("point")
    return (
        r.get("game_id"), r.get("book"), r.get("market"), r.get("outcome"),
        _iso(r.get("fetched_at")),
        r.get("price"),
        None if pt is None else round(float(pt), 1),
        _iso(r.get("last_update")),
        db.resolve_writer(r),
    )


def group_into_pulls(rows):
    """{(writer, fetched_at): [rows]} — one transaction per group."""
    out = collections.defaultdict(list)
    for r in rows:
        out[(db.resolve_writer(r), r.get("fetched_at"))].append(r)
    return out


def ingest(conn, rows):
    """Write every pull in `rows`. Returns (pulls, observations newly inserted)."""
    w = db.Writer(conn)
    groups = group_into_pulls(rows)
    inserted = 0
    for (writer, fetched_at), batch in sorted(groups.items(),
                                              key=lambda kv: kv[0][1] or ""):
        _, n = w.write_pull(batch, pull_key=db.pull_key(writer, fetched_at))
        inserted += n
    return len(groups), inserted


def missing_rows(conn, rows):
    """Multiset of identities in `rows` that Postgres does not have."""
    return (collections.Counter(identity(r) for r in rows)
            - collections.Counter(identity(r) for r in db.reconstruct_rows(conn)))


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+", help="JSONL files of ledger rows")
    ap.add_argument("--database-url", default=None,
                    help="default: DATABASE_URL from the environment or .env")
    ap.add_argument("--verify-only", action="store_true",
                    help="load nothing; just check the rows are already there")
    ap.add_argument("--apply-schema", action="store_true",
                    help="run db/schema.sql first (idempotent)")
    args = ap.parse_args()

    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    rows = [r for f in args.files for r in load_jsonl(f)]
    if not rows:
        sys.exit("[fatal] no rows in the given file(s)")
    conn = db.connect(args.database_url)
    if conn is None:
        sys.exit("[fatal] no DATABASE_URL")

    if args.apply_schema:
        db.apply_schema(conn)
    if not args.verify_only:
        pulls, n = ingest(conn, rows)
        print(f"[ok] {pulls} pull(s) in the file(s), {n:,} observations inserted")

    missing = missing_rows(conn, rows)
    if missing:
        print(f"[FAIL] {sum(missing.values()):,} of {len(rows):,} row(s) are not "
              f"in Postgres, e.g.")
        for ident in list(missing)[:5]:
            print(f"    {ident}")
        return 1
    print(f"[ok] all {len(rows):,} rows are in Postgres, field for field")
    return 0


if __name__ == "__main__":
    sys.exit(main())
