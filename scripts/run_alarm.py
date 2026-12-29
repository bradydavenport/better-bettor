"""
run_alarm.py — the alarm for a run that failed for a reason nothing else covers.

    python3 scripts/run_alarm.py --workflow snipe-closes --status "$STATUS" \
        --reason "$LABEL" --routed routed.json --url "$RUN_URL" --out run-alarm.json

The last step of pull-lines and snipe-closes, so a failed install, commit or push
opens an issue and not just a red run nobody is watching. Standard library only,
because `pip install` may be what failed. Always exits 0.

--reason is the label of the specific alarm that explains the failure, if there is
one (`alarm:db-write`, say). If that alarm reached an issue (--routed), this one says
nothing: two issues for one fault is noise. If it did NOT, this is its second chance,
even on a run that ended green.
"""

import argparse
import json
import sys
from pathlib import Path

CONSEQUENCE = {
    "snipe-closes": "Closing lines are at risk until a run succeeds. The doorbell "
                    "starts another within 10 minutes.",
    "pull-lines": "Today's lines may be missing. The backup run later today tries "
                  "again; to retry now: `gh workflow run pull-lines.yml`",
}


def decide(workflow, status, reason, routed, url, practice=False):
    told = bool(reason) and reason in routed
    # A rehearsal or dry run proves nothing about the real thing, either way.
    if status == "cancelled" or told or practice:
        return []
    rec = {"label": f"alarm:run-failed-{workflow}",
           "title": f"[alarm] {workflow} runs are failing",
           "throttle_hours": 24, "auto_close": True}
    if status == "success" and not reason:
        return [{**rec, "state": "clear", "body": f"A run finished cleanly: {url}"}]
    why = (f"`{reason}` was raised, but its own issue could not be posted.\n\n"
           if reason else "")
    return [{**rec, "state": "firing",
             "body": f"Failed run: {url}\n\n{why}{CONSEQUENCE.get(workflow, '')}\n\n"
                     f"The failing step is marked red in that run. This issue closes "
                     f"itself on the next run that finishes cleanly."}]


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workflow", required=True)
    ap.add_argument("--status", required=True, help="job.status")
    ap.add_argument("--reason", default="", help="label that explains the failure")
    ap.add_argument("--routed", default=None,
                    help="alarm.py's --routed-out file, or several appended")
    ap.add_argument("--practice", default="", help="'true' for a rehearsal or dry run")
    ap.add_argument("--url", default="")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    try:
        text = Path(a.routed).read_text()
    except (OSError, TypeError):
        text = ""
    routed = [a.reason] if a.reason and json.dumps(a.reason) in text else []
    recs = decide(a.workflow, a.status, a.reason, routed, a.url, a.practice == "true")
    Path(a.out).write_text(json.dumps(recs, indent=2) + "\n")
    print(f"[ok] status={a.status} reason={a.reason or 'none'} -> "
          f"{recs[0]['state'] if recs else 'nothing to say'}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
