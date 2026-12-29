# better-bettor — project rules

Brady's global rules (git workflow, root-cause fixes) also apply. Where the two
differ, this file wins. How the system works: `README.md` and `data/README.md`.
Read `data/README.md` before touching the ledger, the snipe gate or an alarm.

## How we work

- **Plan first** on anything beyond a trivial change, and wait for Brady's OK.
- **Save approved plans.** When Brady approves a plan, save it to
  `plans/<branch>.md` and commit it before building. Delete it when the work is
  finished.
- **Verify it yourself.** Run the tests, the `gh` commands and the workflow runs,
  and show the actual output. Don't hand Brady a list of checks unless it needs
  his credentials or the GitHub UI. (This replaces the global hands-on-testing
  rule in this repo.)
- **Falsify.** Prove a guard fires when it should, not just that it stays quiet. A
  green run is not proof; grep the log for the line that says it worked.
- **Get it reviewed.** Commit, run the `reviewer` agent on the change, and include
  its findings in the report, including any you disagree with and why.

## Pushing and dispatching

**Exception to the global "never push" rule, for this repo only:** you may push
`feat/` and `fix/` branches yourself, without asking, to test workflow changes.

- **Never push `main`.** Merging still waits for Brady to say "merge", and he pushes
  `main` himself. Dispatch test runs with `--ref <branch>`: `pull-rosters` commits
  to whatever branch it runs on.
- **Ask before dispatching any workflow that spends Odds API credits, writes to
  Postgres, or publishes or replaces a release**, from any branch. Re-running one
  counts, and so does pushing a branch whose triggers would start one. Today that is
  `pull-lines` and `snipe-closes` (credits and Postgres) and `db-backup` (release).
  Check what a workflow does before starting it; this list can go stale.

## Standards

- **No silent failures.** Anything that can fail without noise gets an alarm
  (`scripts/alarm.py`). Missing config must never look like "turned off".
- **Never touch cron-job.org, secrets or credentials.** Say what to change and
  Brady will do it.
- **Time:** key off events, not fixed UTC times, and think about DST.
- **Data:** Postgres is the source of truth. `data/history.jsonl` and
  `data/history_backfill.jsonl` are frozen; nothing writes to them.
- **This repo is public**, and so are its logs, artifacts and database dumps. Odds
  data only: never bets, stakes, bankroll or anything personal.
- **Real pulls spend Odds API credits** (500 a month) and write real rows. Stub the
  API when testing.

## Tests

`python3 -m unittest` from the repo root runs everything.

## Compact Instructions

When this conversation is compacted, always keep:

- the current branch
- the approved plan's file path
- what's done
- what's left
- any decision waiting on Brady
