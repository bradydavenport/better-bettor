"""
plan_pull.py — decide what a pull-lines run should request, and whether to run.

    python3 scripts/plan_pull.py --schedule "$SCHEDULE" --override "$MARKETS"

Writes `markets=` and `skip=` to $GITHUB_OUTPUT and prints its reasoning.

TWO TRIGGERS, ONE PULL A DAY
----------------------------
The cron-job.org doorbell dispatches the daily pull at 13:07 UTC. The workflow's
own cron is a backup for the day it doesn't, and GitHub has run it up to 22.6
hours late: often the next morning, before that day's doorbell.

So the two are not equals. **A dispatched run is never skipped.** Only the backup
can skip, and only when every market it was due to pull has been pulled by
pull-lines since the moment it was due.

The rule used to be "skip anything within 12 hours of the last pull-lines pull".
That let yesterday's late backup make today's real pull skip (nine times in
December 2026), and would have let a manual totals-only pull do the same, on a
green run.

Unknown always means pull. A needless pull costs 2 or 3 credits; a needless skip
loses lines that cannot be recovered.

MARKETS GO BY THE DAY THE RUN WAS DUE
-------------------------------------
Monday takes all three markets, every other UTC day moneyline and spread. For the
backup that is the day it was DUE, so Monday's backup still gets totals when it
lands on Tuesday. An empty input means `auto`, so the absence of a choice can never
masquerade as one; an explicit choice always wins.
"""

import argparse
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.last_pull import MARKETS, OriginError, key, read_origin  # noqa: E402

WRITER = "pull-lines"
OPENER_ISO_DOW = 1          # Monday, per date -u +%u / isoweekday()
OPENER_MARKETS = "all"      # the opener takes totals too
DRIFT_MARKETS = "ml,spread"
# the same choices under the API's names, which is how last_pull records them
NEEDS = {OPENER_MARKETS: MARKETS, DRIFT_MARKETS: ("h2h", "spreads")}
AUTO = "auto"


def _parse(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def due_at(schedule, now):
    """When the daily cron that started this run was due: its latest slot, or None.

    `schedule` is github.event.schedule, the cron string itself, so moving the cron
    cannot leave a second copy of the time behind here.
    """
    m = re.fullmatch(r"\s*(\d{1,2}) (\d{1,2}) \* \* \*\s*", schedule or "")
    if not m or int(m[1]) > 59 or int(m[2]) > 23:
        return None
    due = now.replace(hour=int(m[2]), minute=int(m[1]), second=0, microsecond=0)
    return due if due <= now else due - timedelta(days=1)


def choose_markets(override, day):
    """(markets, reason). An explicit override always wins."""
    ov = (override or "").strip()
    if ov and ov.lower() != AUTO:
        return ov, "explicit override"
    if day.isoweekday() == OPENER_ISO_DOW:
        return OPENER_MARKETS, f"{day:%A} (UTC) — the opener, all 3 markets"
    return DRIFT_MARKETS, f"{day:%A} (UTC) — drift pull"


def should_skip(last_pull, due, markets):
    """(skip, reason) for the BACKUP run that was due at `due`."""
    for m in NEEDS[markets]:
        at = _parse(last_pull.get(key(WRITER, m)))
        if at is None:
            return False, f"no recorded {WRITER} pull of {m}"
        if at < due:
            return False, (f"{m} not pulled since this run was due; "
                           f"last {at:%Y-%m-%dT%H:%M:%SZ}")
    return True, (f"backup not needed: {', '.join(NEEDS[markets])} pulled since it "
                  f"was due at {due:%Y-%m-%dT%H:%M:%SZ}")


def plan(override, schedule, now, read=read_origin):
    """(markets, why, skip, skip_why)."""
    due = due_at(schedule, now)
    markets, why = choose_markets(override, due or now)
    if not schedule:
        return markets, why, False, "dispatched — never skipped"
    if due is None:
        return markets, why, False, f"cannot tell when cron {schedule!r} was due"
    try:
        last = read("data/nfl.json")["_meta"]["last_pull"]
        skip, skip_why = should_skip(last, due, markets)
    except (OriginError, AttributeError, KeyError, TypeError) as e:
        return markets, why, False, (f"cannot tell what was pulled "
                                     f"({type(e).__name__}: {e})")
    return markets, why, skip, skip_why


def set_output(name, value):
    path = os.getenv("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a") as f:
        f.write(f"{name}={value}\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--override", default="",
                    help="the workflow_dispatch markets input; 'auto' or empty "
                         "means decide by day")
    ap.add_argument("--schedule", default="",
                    help="github.event.schedule: the cron that started this run, "
                         "empty when it was dispatched")
    ap.add_argument("--now", default=None, help="override the clock — for tests")
    args = ap.parse_args()

    now = _parse(args.now) or datetime.now(timezone.utc)
    markets, why, skip, skip_why = plan(args.override, args.schedule, now)

    print(f"now:     {now:%Y-%m-%dT%H:%M:%SZ} ({now:%A} UTC)")
    print(f"trigger: {f'backup cron {args.schedule!r}' if args.schedule else 'dispatch'}")
    print(f"markets: {markets}   ({why})")
    print(f"skip:    {str(skip).lower()}   ({skip_why})")
    set_output("markets", markets)
    set_output("skip", str(skip).lower())
    if skip:
        print(f"::notice::pull-lines skipped — {skip_why}")
    elif "cannot tell" in skip_why:
        print(f"::warning::pull-lines is pulling anyway — {skip_why}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
